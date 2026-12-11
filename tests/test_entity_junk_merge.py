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
import gc
import json
import pytest
import subprocess
import sys
import importlib.util
import shutil
import sqlite3
import tempfile
import yaml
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
from app.kg_store import KGStore, parse_fact_file  # noqa: E402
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


# ── #5101 clause 4: a clipped FILENAME is an artifact, never a pairing ────────

#: The live dir #5101 found: a backlog filename whose middle an earlier run's prose
#: elided, with the extension re-joined behind the ellipsis WITHOUT its dot. So
#: `name.endswith(".md")` is False for it and the artifact arm that catches
#: `2026...-ai-rising-in-the-global-south.md` walks straight past.
CLIPPED_FILENAME = "5098-vault-commit-sh-prints-no-pre-command-head-so-the-loa…md"
#: `clipped_stem(CLIPPED_FILENAME)` — exactly what the STEM arm below searches for
#: once `is_ellipsis_truncated_name` starts refusing the name.
CLIPPED_STEM = "5098-vault-commit-sh-prints-no-pre-command-head-so-the-loa"


def test_a_clipped_filename_is_a_filename_artifact_and_is_never_paired(tmpdir):
    """#5101 clause 4, with the trap planted in the fixture on purpose.

    Widening `is_ellipsis_truncated_name` to the `…<extension>` shape makes this
    name a truncation as far as this route is concerned, so a filename arm in front
    of the pairing arms is not optional: handed the stem dir, the STEM arm returns it
    and `--apply` merges one fact file of a backlog filename into whatever directory
    happens to carry the first 51 characters of its name — the same class of wrong
    answer the fan-out test above refused for `Ne...` -> a 44-character paper title.
    The verdict must be #879's artifact, and no pairing may come back from either
    arm.
    """
    # The STEM arm: a dir named exactly the stem is present.
    survivor, rule = ejm.survivor_for(CLIPPED_FILENAME, [CLIPPED_STEM, CLEAN])
    assert survivor is None, (
        f"a clipped filename was paired into {survivor!r} by the {rule!r} arm")
    assert "filename minted as a directory" in rule, rule

    # The COMPLETION arm: one accepted dir merely starting with the stem.
    survivor2, rule2 = ejm.survivor_for(
        CLIPPED_FILENAME, [CLIPPED_STEM + "d-more-notes", CLEAN])
    assert survivor2 is None, (
        f"a clipped filename was paired into {survivor2!r} by the {rule2!r} arm")
    assert "unique completion" not in rule2, rule2

    # Positive control that the artifact arm did not swallow ordinary clips: the
    # stem pairing for `Eyal Bl...` still fires.
    assert ejm.survivor_for("Eyal Bl...", [CLIPPED_STEM, "Eyal Bl"]) == (
        "Eyal Bl", "stem dir")


def test_a_clipped_filename_dir_is_refused_by_the_plan_not_left_accepted(tmpdir):
    """The consequence #5101's triage measured: `plan()` buckets a tree by
    `looks_like_junk_entity`, so the live `…loa…md` dir sat in ACCEPTED and was
    invisible to the attended `--apply` dry run #5050 is waiting on. After the
    widening it reaches the plan as a refused dir and reports itself as the
    unpaired filename artifact — the operator is told what it is, and nothing moves
    (disposing of its fact and its entity row stays #5050's attended call).
    """
    root = tree(tmpdir / "facts", junk=[CLIPPED_FILENAME],
                accepted=[CLIPPED_STEM, CLEAN])
    pairs, unpaired, accepted = ejm.plan(root)

    assert pairs == [], f"a clipped filename was paired into a survivor: {pairs}"
    assert [u["junk"] for u in unpaired] == [CLIPPED_FILENAME], unpaired
    assert "filename minted as a directory" in unpaired[0]["reason"], unpaired
    assert CLIPPED_FILENAME not in accepted, (
        "the dir is still bucketed as a real entity, so no dry run will ever name it")
    assert facts_of(root, CLIPPED_FILENAME) == 4, "a dry run moved facts"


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

#: The three answers a surface can give. SCHEDULE_NO_DATA is never SCHEDULE_CLEAN: an
#: unreadable store answers a different question from an empty one, and #4780's shape is
#: a green that cannot fire. A pass-by-absence here would be worse than no check at all,
#: because a later reader would take it as evidence that somebody looked.
#:
#: All three carry the `SCHEDULE_` prefix because this module already owns the word
#: `CLEAN`: `:57` binds `CLEAN = "Nightly Reflection"`, the never-touched control entity
#: of the older tests. Naming a scan verdict `CLEAN` re-bound that global for the whole
#: module at import, so those fixture trees were built around an entity literally called
#: `clean` while reading as though they named the verdict (#4877 defect 1). The prefix is
#: what keeps the two meanings apart, and `test_the_scan_verdicts_never_rebind_the_control_entity`
#: is what keeps them apart from now on.
SCHEDULE_HIT = "hit"
SCHEDULE_CLEAN = "clean"
SCHEDULE_NO_DATA = "no_data"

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

    `notes` carries what a SCHEDULE_CLEAN had to be believed on — how many files or rows were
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

    Non-recursive `*.md`, mirroring `app/autonomy.py:108`, so a SCHEDULE_HIT is in a file the
    pool could dispatch rather than in a note lying beside it.
    `~/obsidian/autonomy/_archived/` holds 15 retired files that the same glob can
    never reach, so a name there is not a dispatchable schedule: it is REPORTED in
    `notes` and deliberately not a SCHEDULE_HIT. Whether it should be is an owed ruling on
    #4873; what is not owed is a check that goes red over a file nothing reads.
    """
    directory = Path(directory)
    if not directory.is_dir():
        return SurfaceVerdict(TASK_SURFACE, str(directory), SCHEDULE_NO_DATA, reason=(
            f"no autonomy task directory at {directory}, so nothing here can say the "
            f"scheduler has no merge task to dispatch"))
    hits, unreadable, read = _hit_bearing_paths(directory, route, "*.md")
    if unreadable:
        return SurfaceVerdict(TASK_SURFACE, str(directory), SCHEDULE_NO_DATA, reason=(
            f"cannot read task file(s): {'; '.join(unreadable)}"))
    archived_hits, _archived_unreadable, archived_read = _hit_bearing_paths(
        directory / "_archived", route, "*.md")
    return SurfaceVerdict(
        TASK_SURFACE, str(directory), SCHEDULE_HIT if hits else SCHEDULE_CLEAN, tuple(hits),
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
        return SurfaceVerdict(surface, store, SCHEDULE_NO_DATA, reason=(
            f"no workers database at {db_path}: a read-only open creates nothing, so "
            f"this says the queue was not read, not that it was clean"))
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return SurfaceVerdict(surface, store, SCHEDULE_NO_DATA,
                              reason=f"cannot open {db_path} read-only: {exc}")
    try:
        text_cols = [str(row[1]) for row in conn.execute('PRAGMA table_info("queue")')
                     if str(row[2]).upper().startswith("TEXT")]
        if not text_cols:
            return SurfaceVerdict(surface, store, SCHEDULE_NO_DATA, reason=(
                f"`queue` in {db_path} names no TEXT column, so the table is absent or "
                f"unreadable and the route's absence from it is unknown"))
        columns = ", ".join(f'"{name}"' for name in text_cols)
        rows = conn.execute(f'SELECT "id", {columns} FROM "queue"').fetchall()
    except sqlite3.Error as exc:
        return SurfaceVerdict(surface, store, SCHEDULE_NO_DATA,
                              reason=f"`queue` unreadable in {db_path}: {exc}")
    finally:
        conn.close()
    hits = [f"queue row {row[0]} column {name}"
            for row in rows
            for name, value in zip(text_cols, row[1:])
            if value is not None and route in str(value)]
    return SurfaceVerdict(surface, store, SCHEDULE_HIT if hits else SCHEDULE_CLEAN, tuple(hits),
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
        return SurfaceVerdict(surface, str(directory), SCHEDULE_NO_DATA, reason=(
            f"no directory at {directory}, so nothing here can say no unit or program "
            f"is installed"))
    hits, unreadable, read = _hit_bearing_paths(directory, route, recursive=True)
    if unreadable:
        return SurfaceVerdict(surface, str(directory), SCHEDULE_NO_DATA, reason=(
            f"cannot read file(s): {'; '.join(unreadable)}"))
    return SurfaceVerdict(surface, str(directory),
                          SCHEDULE_HIT if hits else SCHEDULE_CLEAN, tuple(hits),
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
    are the ones `workers/queue.py` defines and `WorkQueue.enqueue` puts `payload` where a real
    job's arguments go. The id it returns is the id the assertions name.
    """
    from workers.queue import WorkQueue
    row_id = WorkQueue(db_path).enqueue("autonomy_task", "kg_maintenance", payload)
    assert row_id is not None, "fixture: the queue coalesced the row it was handed"
    # Drain the writer's own connection here rather than let the collector decide when.
    # `WorkQueue._connect` hands back a fresh connection and `WorkQueue.enqueue` takes it as
    # `with self._lock, self._connect() as conn`, which commits WITHOUT closing — the sqlite3
    # context manager ends a transaction, it is not a closer — so the enqueue leaves a
    # live WAL writer behind (measured: `workers.db-wal`/`-shm` exist and the store is 4096
    # bytes straight after the call). Whenever the collector next gets round to that object
    # it closes it, and closing the last connection of a WAL store checkpoints the log INTO
    # the main file and deletes both siblings: the store's bytes change and two names leave
    # its parent directory, at an instant that depends on how much the run has allocated.
    # That is what made the store's byte state irreproducible over a tree nothing wrote to.
    # One collection at the plant moves the mutation to a point the caller controls.
    gc.collect()
    return row_id


@pytest.fixture
def schedule_tree(tmp_path):
    """A scratch machine: one schedule on each of the four surfaces, none of them the route.

    Everything is under `tmp_path`, so no planted variant below can reach a real task
    file, the live queue, a real unit or a real program conf.

    The queue store is left with one connection HELD OPEN for the length of the test, the
    way the live `workers.db` always is — a running scheduler owns it. Two reasons, both
    about the byte comparison in
    `test_the_scan_writes_no_bytes_and_opens_only_the_queue_read_only`:

    * A WAL-mode store has no `-wal`/`-shm` to compare while nobody holds it (closing the
      last connection checkpoints and deletes them), so an unheld fixture could not
      exercise the sibling half of clause 3 at all. One `SELECT` through this connection
      materialises both, and they stand for the whole test.
    * While a connection is held, the enqueue connections that `plant_queue_row` drains can
      close without checkpointing — closing is only a checkpoint when it is the LAST close —
      so nothing left over from planting can rewrite the store's bytes underneath a node
      that is comparing them. Measured: with this holder open, a second planted row plus a
      collection leaves `workers.db` byte-identical and the name set unchanged; with no
      holder, the same sequence moved the store from 4 096 to 90 112 bytes and deleted both
      siblings.

    The holder is read-only in effect — one `SELECT`, no DML, no open transaction — and is
    closed on teardown.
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
    holder = _hold_queue_store(roots["workers_db"])
    try:
        yield roots
    finally:
        holder.close()


def _hold_queue_store(db_path):
    """Open the queue store and keep it open, so its WAL state is the live one.

    The one `SELECT` is what asks SQLite to build the WAL index: it creates
    `workers.db-wal` and `workers.db-shm` beside the store and leaves them standing for as
    long as this connection lives. No DML, and no transaction left open.

    The close on teardown needs no guard. The arms that damage the store on purpose — the
    one that unlinks it and the one that overwrites it with prose after deleting its
    `-wal` — both pass with this connection opened over them and closed afterwards, which
    is the state they are in when the file run is green; a POSIX unlink leaves the open
    file writable, and there is nothing left in the log for a close to checkpoint.
    """
    conn = sqlite3.connect(str(db_path))
    conn.execute("SELECT count(*) FROM queue").fetchone()
    return conn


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
    """Every path and every byte the four roots can answer with, as one comparable dict.

    A directory root is walked and each file under it is carried by content. A FILE root
    — the queue store — has to be read directly, because `Path(file).rglob("*")` yields
    nothing: walking it silently dropped `workers.db` out of the before/after comparison,
    so clause 5 covered three surfaces while claiming four and a byte the scan wrote into
    the store, or a `-wal` it left behind, passed the check (#4877 defect 2). The store
    therefore goes in under `"<name>:<filename>"` by its own bytes, and its siblings under
    their names with a `None` value.

    Names and not bytes for the siblings, deliberately: a legitimate `mode=ro` open of
    this store leaves `workers.db` and `workers.db-wal` byte-identical but rewrites
    `workers.db-shm` at the same length (measured 2026-12-04), so byte-comparing the
    parent directory would turn a reader that did nothing wrong into a red. A created or
    removed sibling still shows up, which is the only claim the tree can support.
    """
    state = {}
    for name, root in roots.items():
        root = Path(root)
        if root.is_file():
            state[f"{name}:{root.name}"] = root.read_bytes()
            for sibling in sorted(root.parent.iterdir()):
                if sibling != root:
                    state[f"{name}:{sibling.name}"] = None
        elif root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    state[f"{name}:{path.relative_to(root).as_posix()}"] = path.read_bytes()
    return state


def test_the_scan_says_clean_for_every_surface_when_nothing_is_planted(schedule_tree):
    """The green half of clause 2, and the anti-vacuity half of clause 1.

    SCHEDULE_CLEAN has to mean "the files were read and none named the route", so the read-count
    notes are asserted alongside the states: verdicts over 0 files would satisfy a
    states-only assertion while saying nothing, which is #4780's green-that-cannot-fire
    arriving through the fixture instead of through the store.
    """
    scan = unattended_schedule_scan(**schedule_tree)
    assert [v.state for v in scan.values()] == [SCHEDULE_CLEAN] * 4, _verdicts(scan)
    task, queue = scan[TASK_SURFACE], scan[QUEUE_SURFACE]
    assert "1 task file(s) read" in task.notes, _verdicts(scan)
    # The whole string, number and all: a prefix-and-suffix pin accepted
    # "1 row(s) x 1 TEXT column(s) read", which is a reader that picked up 1 of the 14
    # TEXT columns `WorkQueue` creates and still claimed it had read the queue (#4877
    # defect 3). 14 is `PRAGMA table_info('queue')` for a store WorkQueue made, and the
    # live store reports the same 14, so this literal is the schema, not a snapshot.
    queue_notes = " ".join(queue.notes)
    assert queue_notes == "1 row(s) x 14 TEXT column(s) read", (
        "the queue verdict does not say exactly how much it read — one planted row over "
        f"the 14 TEXT columns of a WorkQueue schema: {queue.notes}")


def test_the_archived_task_files_are_reported_rather_than_counted_as_a_schedule(schedule_tree):
    """The shipped answer to #4873's owed ruling, pinned rather than left as a gap.

    `app/autonomy.py:108` globs the task dir NON-recursively, so one of the 15 files
    under `_archived/` can never be dispatched. Going red there would be a check that
    fires on a file nothing reads; saying nothing would be #4780's shape. So the count
    travels in the verdict, visible to whoever reads it, and the state stays SCHEDULE_CLEAN.
    """
    archived = schedule_tree["task_dir"] / "_archived" / "12-a-retired-job.md"
    archived.write_text(ROUTE_TASK_BODY, encoding="utf-8")
    scan = unattended_schedule_scan(**schedule_tree)
    task = scan[TASK_SURFACE]
    assert task.state == SCHEDULE_CLEAN, _verdicts(scan)
    assert "_archived: 1 read, 1 naming the route, not dispatchable" in " ".join(task.notes), (
        f"the archived hit was not reported separately: {task.notes}")


def test_a_task_file_naming_the_route_turns_that_surface_red_and_names_the_file(schedule_tree):
    """Clause 2's first half, through the shape a real schedule takes.

    The planted text is `BENIGN_TASK` plus one fenced block, so the only difference
    from the green fixture is the route's own command line.
    """
    task = plant_task_file(schedule_tree["task_dir"], ROUTE_TASK_BODY)
    scan = unattended_schedule_scan(**schedule_tree)
    assert scan[TASK_SURFACE].state == SCHEDULE_HIT, _verdicts(scan)
    assert scan[TASK_SURFACE].hits == (task.name,), _verdicts(scan)
    assert [scan[s].state for s in (QUEUE_SURFACE, UNIT_SURFACE, SUPERVISOR_SURFACE)] \
        == [SCHEDULE_CLEAN] * 3, _verdicts(scan)


def test_a_queue_row_carrying_the_route_turns_that_surface_red_and_names_the_row(schedule_tree):
    """Clause 2's second half: the row is named by id and by column, not just counted."""
    row_id = plant_queue_row(schedule_tree["workers_db"],
                             {"cmd": "scripts/memory/entity_junk_merge.py --apply"})
    scan = unattended_schedule_scan(**schedule_tree)
    assert scan[QUEUE_SURFACE].state == SCHEDULE_HIT, _verdicts(scan)
    assert scan[QUEUE_SURFACE].hits == (f"queue row {row_id} column payload_json",), (
        _verdicts(scan))
    assert [scan[s].state for s in (TASK_SURFACE, UNIT_SURFACE, SUPERVISOR_SURFACE)] \
        == [SCHEDULE_CLEAN] * 3, _verdicts(scan)


def test_a_hit_on_each_of_the_four_surfaces_names_its_own_file_or_row(schedule_tree):
    """Clause 1 in full: four surfaces, four independent verdicts, four locators.

    Clause 2 only asks for fixtures on the task-file and queue arms, so this is the
    node that pins the other two, including the two paths that a `git grep` over the
    repository cannot reach at all.
    """
    task, row_id, unit, conf = plant_route_everywhere(schedule_tree)
    scan = unattended_schedule_scan(**schedule_tree)
    assert [v.state for v in scan.values()] == [SCHEDULE_HIT] * 4, _verdicts(scan)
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
    verdict for THAT surface is SCHEDULE_NO_DATA with a reason naming the missing path, and that
    the other three still report SCHEDULE_CLEAN, which is what makes this four checks rather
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
    assert verdict.state == SCHEDULE_NO_DATA, _verdicts(scan)
    assert str(path) in verdict.reason, _verdicts(scan)
    others = [scan[surface].state for root, surface in SURFACE_OF_ROOT.items()
              if root != removed]
    assert others == [SCHEDULE_CLEAN] * 3, _verdicts(scan)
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
    assert verdict.state == SCHEDULE_NO_DATA, _verdicts(scan)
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
    # Collected here, before the scan, so this node's green is construction and not luck.
    # Now that `_surface_state` carries the store's bytes, a checkpoint landing inside the
    # window below would read as a write by the scan — and before `plant_queue_row` drained
    # the enqueue's connection and `schedule_tree` held one open, exactly that landing was
    # owed to the collector (`WorkQueue.enqueue`'s `with conn` commits, never closes),
    # which is the reason this node passed on a bare file run and went red under the review
    # rung's. Forcing the moment the window has to survive makes the dependency visible.
    gc.collect()
    opens = []
    real_connect = sqlite3.connect

    def spy(*args, **kwargs):
        opens.append(str(args[0] if args else kwargs.get("database")))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    scan = unattended_schedule_scan(**schedule_tree)
    assert [v.state for v in scan.values()] == [SCHEDULE_HIT] * 4, (
        "a scan that found nothing proves nothing about writes")
    assert opens == [f"file:{Path(schedule_tree['workers_db']).as_posix()}?mode=ro"], (
        f"the queue was not the only store opened, read-only, by full path: {opens}")
    assert not [o for o in opens if "kg.sqlite" in o], (
        f"the scan opened the fact store, which clause 5 forbids: {opens}")
    assert _surface_state(schedule_tree) == before, (
        "the scan changed bytes on a surface it was only reading")


def test_the_scan_verdicts_never_rebind_the_control_entity():
    """#4877 defect 1, pinned: the two `clean`s in this module stay two.

    `:57` binds `CLEAN = "Nightly Reflection"`, the never-touched control entity the
    older tests build their fixture trees around (`:189`, `:263`, `:357`, `:369-374`).
    The #4873 section bound a scan verdict to the same global, and a module global
    resolves at call time, so that re-bind reached every test function in the file:
    `import tests.test_entity_junk_merge as m; m.CLEAN` answered `'clean'`. Nothing went
    red, because a scan assertion only ever compares a verdict against the same constant
    — the control entity had quietly stopped existing, and an assertion written the
    obvious way later, `verdict.state != CLEAN` or `facts_of(root, CLEAN)`, would compare
    the wrong string. The `SCHEDULE_` prefix is the fix; this is the pin that keeps it.
    """
    assert CLEAN == "Nightly Reflection", (
        "the never-touched control entity has been re-bound by a scan verdict again — a "
        "verdict constant in this module must carry the SCHEDULE_ prefix")
    assert (SCHEDULE_HIT, SCHEDULE_CLEAN, SCHEDULE_NO_DATA) == ("hit", "clean", "no_data")
    assert CLEAN not in (SCHEDULE_HIT, SCHEDULE_CLEAN, SCHEDULE_NO_DATA), (
        "a scan verdict's value collides with the control entity's name, so a scan "
        "answer and a directory on the live facts tree are the same string again")


def test_the_queue_store_is_a_surface_of_its_own_bytes(schedule_tree):
    """#4877 defect 2: one changed byte in `workers.db` flips the surface state.

    `_surface_state` used to reach every root through `rglob`, which yields nothing for a
    file, and the queue store is the only file root of the four — so it contributed no
    key at all and clause 5 compared three surfaces while naming four. These are the
    three things that coverage has to guarantee: the store is present as its own bytes,
    two reads across a collection agree — the store has to be QUIESCED and not merely
    unread, or the WAL checkpoint a leaked enqueue connection owes is what moves its bytes
    and the before/after comparison can never distinguish a write from the collector — and
    a byte moved in the store at unchanged length shows up as exactly one changed key,
    named.
    """
    plant_route_everywhere(schedule_tree)
    db = Path(schedule_tree["workers_db"])
    before = _surface_state(schedule_tree)
    assert before.get("workers_db:workers.db") == db.read_bytes(), (
        f"the queue store is not carried as its own bytes: {sorted(before)}")
    # The collection is the point, not a hygiene step. `WorkQueue.enqueue`'s `with conn`
    # commits but does not close, so until `plant_queue_row` drains that connection and
    # `schedule_tree` holds one open, the WAL checkpoint that rewrites this file and deletes
    # its `-wal`/`-shm` siblings is owed to the collector, and lands whenever the run's
    # allocation pressure says — which is how this equality first went red under the review
    # rung while passing on a bare file run. Read across a collection and the node pins the
    # quiescence; drop the fixture's drain and this is the node that says so.
    gc.collect()
    assert _surface_state(schedule_tree) == before, (
        "the store's state is not reproducible over an untouched tree, so clause 5's "
        "before/after comparison cannot tell a write from the collector tidying a WAL")
    data = bytearray(db.read_bytes())
    data[len(data) // 2] ^= 0xFF
    db.write_bytes(bytes(data))
    after = _surface_state(schedule_tree)
    moved = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert moved == ["workers_db:workers.db"], (
        f"one byte of the store moved and these keys answered: {moved}")


def test_the_store_siblings_are_covered_by_name_so_the_read_only_scan_stays_green(schedule_tree):
    """#4877's constraint on that fix: siblings by NAME, and why bytes would be wrong.

    Half of this is the write the check must still see: a scan that leaves a
    `workers.db-journal` beside the store was not reading it, and a name appearing in the
    store's parent directory is what says so.

    The other half is the false red the naive fix would have shipped. This store is in WAL
    mode in the fixture and live, and its `-wal`/`-shm` already stand before any scan
    runs, so "no siblings exist" is not a claim this tree can make — and a legitimate
    `mode=ro` open leaves `workers.db` and `workers.db-wal` byte-identical while it
    rewrites `workers.db-shm` at its same 32768 bytes (measured 2026-12-04). Byte-covering
    the parent directory would therefore have turned the shipped green node above red over
    a reader that did nothing wrong. Carrying siblings by name and re-running the shipped
    queue reader here is what makes that impossible to get wrong quietly.
    """
    plant_route_everywhere(schedule_tree)
    db = Path(schedule_tree["workers_db"])
    wal, shm = db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")
    assert wal.exists() and shm.exists() and shm.stat().st_size > 0, (
        "fixture: a WAL store's siblings have to stand before the scan, or this node is "
        "asserting a name set no such store has")
    before = _surface_state(schedule_tree)
    assert before["workers_db:workers.db-shm"] is None, (
        "a pre-existing sibling must be carried by name (None), not by bytes, or a "
        "legitimate read-only open of the store reads as a write")

    verdict = _scan_queue(db, ROUTE_NAME)
    assert verdict.state == SCHEDULE_HIT, str(verdict)
    assert _surface_state(schedule_tree) == before, (
        "the shipped read-only queue reader moved the surface state, so clause 5's node "
        "would go red over a scan that only read — the -shm shift is why")

    stray = db.with_name(db.name + "-journal")
    stray.write_bytes(b"")
    gained = sorted(set(_surface_state(schedule_tree)) - set(before))
    assert gained == ["workers_db:workers.db-journal"], (
        f"a file created next to the store was not detected by name: {gained}")


def test_the_write_check_goes_red_if_the_scan_writes_one_byte_into_the_store(schedule_tree,
                                                                            monkeypatch):
    """The node above can fail, proved on that node itself (#4877 acceptance, claim 2).

    `_surface_state` now covers the store, but the only evidence that clause 5 would
    notice a write to it was an assertion nobody had falsified. So: wrap `_scan_queue` so
    that after its real read-only open it puts one byte back into the store at unchanged
    length — the smallest write a scan claiming `mode=ro` can make, and exactly what the
    rglob-only version could not see — and then run the shipped node itself over the same
    fixture. It must raise on its byte comparison. Unwrap it and the node is green again,
    which is the pair that makes the check real.
    """
    db = Path(schedule_tree["workers_db"])
    real_scan_queue = _scan_queue

    def tampering_scan_queue(db_path, route):
        verdict = real_scan_queue(db_path, route)
        data = bytearray(db.read_bytes())
        data[len(data) // 2] ^= 0xFF
        db.write_bytes(bytes(data))
        return verdict

    monkeypatch.setattr(sys.modules[__name__], "_scan_queue", tampering_scan_queue)
    with pytest.raises(AssertionError, match="changed bytes"):
        test_the_scan_writes_no_bytes_and_opens_only_the_queue_read_only(
            schedule_tree, monkeypatch)


@pytest.mark.live_vault
def test_nothing_on_the_live_machine_schedules_this_route_unattended():
    """The same scan over the four real roots, marked so the gate cannot run it.

    `scripts/automod/gate.py::TESTS_MARK_EXPR` is `not live_vault and not
    fault_injection`, so the fixture arms above are the only gate-visible ones, and
    this node's reading is owed after landing: at the gate the queue would be the
    round's own store and the vault and unit halves resolve through the round's HOME
    farm to live content no round owns (`scripts/automod/worktree.py::HOME_LINK_SKIP`
    skips `lloyd` and `lloyd-data` alone).

    It asserts SCHEDULE_CLEAN, not merely "not SCHEDULE_HIT", on all four: each store
    is present on this
    machine (60 task files, 10 569 queue rows, 25 entries under
    `~/.config/systemd/user/`, 15 files under `agent-services/supervisor/`, measured
    2026-12-04), so a SCHEDULE_NO_DATA here is a defect in the check rather than a fact about
    the box. What a SCHEDULE_HIT would mean is a surface whose text names the route at all —
    this is a substring scan, not a parser — and that strictness is deliberate: the
    check cannot tell a schedule from a note about one, a false red costs one look, and
    a false green is #4780.
    """
    scan = unattended_schedule_scan(**_live_schedule_roots())
    assert [v.state for v in scan.values()] == [SCHEDULE_CLEAN] * 4, _verdicts(scan)


# ══════════════════════════════════════════════════════════════════════════════
# #5018: the repair must read the field the way the WRITER wrote it, and reach the
#        files no pair can reach
# ══════════════════════════════════════════════════════════════════════════════
#
# Clauses 3-5 above build every tree with `fact_body`, which hand-writes `entity: NAME`
# bare. That is the shape PyYAML emits for a pure-ASCII name, so it is the only shape
# those nodes can exercise — and it is not the shape the live writer ships.
# `scripts/memory/next-gen-memory/fact_extractor.py:784` dumps front matter with
# `yaml.dump(frontmatter, default_flow_style=False, sort_keys=False)` and no
# `allow_unicode=True`, so every non-ASCII entity name leaves the emitter double-quoted
# and unicode-escaped. `rewrite_entity` compared the raw bytes that follow the colon, so
# it skipped exactly those scalars. The 2026-12-08 attended `--apply` demonstrated the
# defect on production rather than on a fixture: both files under
# `~/lloyd-data/_pipeline/vault-derived/facts/Patricija Žemaitytė/` had their PLAIN body
# lines rewritten to the survivor while their two front-matter `entity:` fields — top
# level and per-fact — still carried the clipped name escaped (read on 2026-12-08).
# Through `app.kg_store.store()` those same two rows are still served under a name with
# no row in `entities` — the one indexed entity the registry has lost — so the route as
# shipped leaves the clipped entity in the store it exists to clear.
#
# The second half is a class the pair walk cannot reach at all. `apply_pairs` iterates
# `pairs` and nothing else, and a fact file that already SITS in the survivor's directory
# while its own front matter names a dirless clipped name belongs to no pair. The live
# residue is exactly that shape, and the live dry run reports `0 pairs ready`, so a repair
# hung inside `apply_pairs` would never fire on it; `orphan_field_files` is therefore
# driven from `run()`. It keys on the front matter because the index keys on the front
# matter (`kg_store.py::_rows_for_file`: `fm.get("entity") or path.parent.name`).

#: The live pair, verbatim off the tree: the escape the byte compare refused to match is
#: specific to these bytes.
LIVE_JUNK = "Patricija Žemait..."
LIVE_SURVIVOR = "Patricija Žemaitytė"

#: The refused name's field exactly as the writer's emitter puts it on disk, and exactly
#: what `key[len(prefix):].strip() == junk` saw and would not match. Raw literal: the
#: backslash is one of the bytes being asserted.
LIVE_JUNK_FIELD = r'entity: "Patricija \u017Demait..."'

#: Two further pairs, chosen for the WIDTH of the escape rather than for the name:
#: PyYAML emits U+00FC as `\xFC`, the Latin-1 byte, and U+0126 as `\u0126`, which Latin-1
#: has no byte for. A decoder that unescaped one width only would repair part of the
#: tree's 108 non-ASCII directories and silently fail the rest, so both are pinned.
LATIN1_JUNK, LATIN1_SURVIVOR = "Münster Roboti...", "Münster Robotics"
NONLATIN_JUNK, NONLATIN_SURVIVOR = "Ħal Far Raci...", "Ħal Far Racing"


def writer_fact_body(entity: str, n: int, category: str = "event") -> str:
    r"""One fact file in the byte shape the SHIPPED WRITER produces, escape included.

    `fact_body` above spells `entity: NAME` bare, which is what PyYAML emits for an
    ASCII name and nothing else: a node built only on it stays green against an
    implementation that decodes nothing, because its fixture holds no escape to fail on.
    This builder makes the front matter with the call
    `scripts/memory/next-gen-memory/fact_extractor.py:784` makes —
    `yaml.dump(frontmatter, default_flow_style=False, sort_keys=False)`, no
    `allow_unicode` — so the fixture's bytes are the writer's bytes rather than an
    approximation of them, and the clipped name arrives double-quoted and escaped exactly
    as the two live files carry it.

    The body under the second `---` is deliberately NOT escaped, because the writer does
    not escape it: it f-strings `# {entity} - Event` and `**Entity:** {entity}` as
    markdown. That asymmetry is the whole defect, and it is why the December apply
    rewrote those two lines and left the two above them alone.
    """
    frontmatter = {
        "type": "facts",
        "entity": entity,
        "category": category,
        "facts": [{
            "entity": entity,
            "fact": f"Fact {n} about {entity}.",
            "confidence": 0.9,
            "category": category,
            "provenance": "EXTRACTED",
            "source_doc": f"projects/lloyd/test-{n}.md",
            "id": f"fact-{n:03d}",
        }],
    }
    return ("---\n"
            + yaml.dump(frontmatter, default_flow_style=False, sort_keys=False)
            + "---\n\n"
            + f"# {entity} - Event\n\n**Entity:** {entity}\n**Category:** {category}\n\n"
            + f"## Facts\n\n### fact-{n:03d}\n\n**Fact:** Fact {n} about {entity}.\n")


def writer_tree(root, junk=(), accepted=()):
    """`tree()`'s arithmetic in the writer's byte shape: 4 fact files per refused dir.

    Filenames carry their directory's name as `tree()`'s do, so the `--apply` arithmetic
    stays readable and no two directories collide unless a node plants a collision.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for group, names in (("junk", junk), ("accepted", accepted)):
        for name in names:
            d = root / name
            d.mkdir(parents=True, exist_ok=True)
            for k in range(4 if group == "junk" else 2):
                (d / f"2026-11-17-{name}-fact-{k}.md").write_text(
                    writer_fact_body(name, k), encoding="utf-8")
    return root


def entity_fields_of(path) -> "tuple[str, list[str]]":
    """(front-matter entity, every per-fact entity) as the SHIPPED parser reads them.

    Read through `app.kg_store.parse_fact_file`, not by splitting the file's lines: the
    column this route exists to fix is derived by that parser, so a test that parsed the
    field its own way could agree with a repair that the index still reads wrong.
    """
    fm, facts = parse_fact_file(Path(path))
    return str(fm.get("entity")), [str(f.get("entity")) for f in facts]


# ── Clause 1: the merge retargets an escaped field, and touches nothing else ──

def test_an_applied_merge_retargets_the_escaped_entity_fields_of_a_writer_shaped_file(tmpdir, store):
    r"""Clause 1, on the bytes the live writer actually ships.

    The refused directory holds a `type: facts` file whose `entity:` is quoted and
    unicode-escaped at top level AND per-fact — the shape of the two files under
    `Patricija Žemaitytė/` — and the merge must retarget both fields while leaving the
    quoted fact prose byte-for-byte alone. The prose assertion is a line-by-line diff, not
    a substring search, because the failure it guards against is a repair that re-emits
    the whole front matter (decoding the escaped `fact:` line into raw UTF-8 on the way):
    that would leave the prose readable, would still contain the entity name, and would
    rewrite the quoted text this clause exists to protect.
    """
    root = writer_tree(tmpdir / "facts", junk=[LIVE_JUNK], accepted=[LIVE_SURVIVOR])
    src = root / LIVE_JUNK / f"2026-11-17-{LIVE_JUNK}-fact-0.md"
    before = src.read_text(encoding="utf-8")

    # The fixture is the live file's shape, asserted rather than assumed: the field the
    # repair must reach is quoted AND escaped on disk, and it is that escaped spelling
    # the shipped parser decodes back to the clipped name.
    assert LIVE_JUNK_FIELD in before, before
    assert entity_fields_of(src)[0] == LIVE_JUNK, (
        "fixture: the index keys on the escaped field, so this file is served under the "
        "clipped name until the repair decodes it")

    out = ejm.run(root, apply=True, get_store=store)
    assert out["moved"] == 4 and out["failures"] == []
    moved = root / LIVE_SURVIVOR / f"2026-11-17-{LIVE_JUNK}-fact-0.md"
    after = moved.read_text(encoding="utf-8")

    top, per_fact = entity_fields_of(moved)
    assert top == LIVE_SURVIVOR, f"the top-level entity field reads {top!r}"
    assert per_fact == [LIVE_SURVIVOR], f"the per-fact entity field reads {per_fact!r}"

    before_lines, after_lines = before.splitlines(), after.splitlines()
    assert len(before_lines) == len(after_lines), (
        "the repair re-emitted the file instead of retargeting the fields it names")
    changed = [i for i, (a, b) in enumerate(zip(before_lines, after_lines)) if a != b]
    assert len(changed) == 4, (
        f"a writer-shaped fact file names its entity on exactly four lines: the top-level "
        f"`entity:`, the per-fact `- entity:`, the `# <name> - Event` heading and the "
        f"`**Entity:**` line. The repair changed {len(changed)} of "
        f"{len(before_lines)}: {[before_lines[i] for i in changed]}")
    for i in changed:
        site = before_lines[i].strip()
        assert (site.startswith("entity:") or site.startswith("- entity:")
                or site.startswith("# ") or site.startswith("**Entity:**")), (
            f"line {i + 1} names no entity field and was changed anyway: "
            f"{before_lines[i]!r}")
    prose = [ln for ln in before_lines if ln.strip().startswith("fact:")]
    assert len(prose) == 1 and r"\u017D" in prose[0], (
        f"fixture: the fact prose must itself carry the escape, or the clause has "
        f"nothing to protect: {prose}")
    assert prose[0] in after_lines, (
        "the fact TEXT is quoted from the source note and is left byte-for-byte alone, "
        "escape and clipped name included")


def test_a_field_yaml_will_not_parse_still_retargets_on_bytes(tmpdir, store):
    r"""The byte arm of the new matcher is a superset guard, pinned rather than asserted.

    `entity: Eyal: Bl...` is not a YAML scalar: the value token cannot start there, the
    whole front matter raises `ScannerError`, and `parse_fact_file` — verified on this
    shape, not assumed — returns `({}, [])`, so `facts_idx` holds no row for the file at
    all. That puts it outside the orphan pass, which takes only files the index can serve.
    The pair path still reaches it, because `rewrite_entity` runs on whatever the merge is
    moving. The shipped matcher repaired that field on the bytes; a matcher that decoded
    first and ONLY decoded would stop repairing it. Repairing less than the version it
    replaced, silently, on a tree nobody is watching, is #4780's shape — so the fallback
    arm is asserted here rather than trusted.
    """
    # The survivor is `Eyal: Bl`, not `Eyal Bl`: pairing completes a clipped name by STEM,
    # so the accepted directory must be the clipped name minus the ellipsis exactly — and
    # the colon has to be in both halves or this fixture tests a pair that cannot form.
    junk, survivor = "Eyal: Bl...", "Eyal: Bl"
    root = tmpdir / "facts"
    (root / junk).mkdir(parents=True)
    (root / survivor).mkdir()
    src = root / junk / "2026-11-17-colon.md"
    src.write_text("---\n"
                   "type: facts\n"
                   f"entity: {junk}\n"
                   "category: event\n"
                   "facts:\n"
                   f"- entity: {junk}\n"
                   "  fact: A fact whose entity field cannot be a YAML scalar.\n"
                   "  id: fact-000\n"
                   "---\n\n"
                   f"# {junk} - Event\n\n**Entity:** {junk}\n\n"
                   "### fact-000\n\n**Fact:** A fact whose entity field cannot be a "
                   "YAML scalar.\n", encoding="utf-8")
    assert parse_fact_file(src) == ({}, []), (
        "fixture: this front matter must be the one YAML refuses, or the byte arm has "
        "nothing left to cover")

    pairs, unpaired, _ = ejm.plan(root)
    assert [p["junk"] for p in pairs] == [junk], (
        "the clipped directory must still pair, or nothing calls the rewrite at all")
    # And the residue this arm covers is ON DISK, not in the index: no parsed fact, so no
    # row — which is also why the orphan pass leaves this file to the pair walk.
    _index(store, root)
    assert store.facts_idx.for_entity(junk, include_expired=True) == []

    moved, failures = ejm.apply_pairs(root, pairs, apply=True)
    assert failures == [] and moved[0]["moved"] == 1
    assert moved[0]["rewritten"] == 4, (
        "two `entity:` fields, the heading and the `**Entity:**` line — the same four "
        "sites as every other fact file; fewer means the undecodable field was skipped")
    dst = root / survivor / "2026-11-17-colon.md"
    top, per_fact = entity_fields_of(dst)
    assert (top, per_fact) == (survivor, [survivor]), (
        f"the repaired file reads {top!r} / {per_fact!r}: the byte arm has to retarget the "
        f"field AND write it back in a spelling YAML accepts, because the whole point of "
        f"the field is that the index reads it back")
    after = dst.read_text(encoding="utf-8")
    assert junk not in after, after
    assert "**Fact:** A fact whose entity field cannot be a YAML scalar." in after, after


# ── Clause 2: what the store's own parser reads back, at either escape width ───

@pytest.mark.parametrize("junk,survivor,escape", [
    (LATIN1_JUNK, LATIN1_SURVIVOR, r"\xFC"),      # U+00FC: Latin-1 has this byte
    (NONLATIN_JUNK, NONLATIN_SURVIVOR, r"\u0126"),  # U+0126: Latin-1 has no byte for it
])
def test_a_rewritten_file_re_parses_to_the_survivor_whichever_width_of_escape_it_carried(
        tmpdir, store, junk, survivor, escape):
    r"""Clause 2: `parse_fact_file` must read the survivor back out of every rewrite.

    Both widths are pinned because the writer's emitter picks the shorter escape that
    fits, so a decoder written against the live `Patricija Žemaitytė` pair — whose name
    needs four hex digits — would never be asked about a two-digit one, and a decoder
    written against a two-digit one would leave every `\uXXXX` name in the tree's 108
    non-ASCII directories unrepairable. Which arm of the pair a run lands on is the
    writer's accident, not the route's business.
    """
    non_ascii = [c for c in junk if not c.isascii()]
    assert non_ascii, f"fixture: {junk!r} carries no non-ASCII character to escape"
    for ch in non_ascii:
        if escape == r"\xFC":
            assert ch.encode("latin-1") == bytes([int(escape[2:], 16)]), (
                f"{ch!r} must be the character whose escape fits in Latin-1")
        else:
            with pytest.raises(UnicodeEncodeError):
                ch.encode("latin-1")

    root = writer_tree(tmpdir / "facts", junk=[junk], accepted=[survivor])
    src = root / junk / f"2026-11-17-{junk}-fact-0.md"
    assert escape in src.read_text(encoding="utf-8"), (
        f"fixture: the emitter must escape the name with {escape!r}, or the two widths "
        f"this node parametrizes over are not two widths")

    out = ejm.run(root, apply=True, get_store=store)
    assert out["moved"] == 4 and out["failures"] == []
    moved = sorted((root / survivor).glob(f"2026-11-17-{junk}-fact-*.md"))
    assert len(moved) == 4, "the merge moved nothing into the survivor"
    for md in moved:
        top, per_fact = entity_fields_of(md)
        assert top == survivor, f"{md.name}: front-matter entity reads {top!r}"
        assert per_fact and set(per_fact) == {survivor}, (
            f"{md.name}: per-fact entity reads {per_fact!r}")
        assert escape in md.read_text(encoding="utf-8"), (
            f"{md.name}: the survivor was written back without the escape the writer "
            f"would have used for it, so the file left the writer's shape")


# ── Clause 3: the clause-5 index property, at the escaped fixture shape ────────

def test_an_applied_run_leaves_no_orphan_index_row_for_an_escaped_merged_name(tmpdir, store):
    r"""Clause 3: `test_an_applied_run_leaves_no_orphan_index_row_for_the_merged_name`
    has to hold for the shape the live tree has, not only for the tidy one.

    That node's `Eyal Bl...` fixture is pure ASCII, so its `entity:` lands plain and its
    `rewritten` count is 16 whether or not anything decodes. The same run over a
    writer-shaped tree reports 8 under a byte compare — the escaped fields are skipped —
    and the two rows the December apply failed to retarget are exactly what those missing
    8 leave behind in `facts_idx`. The rewrite count is therefore asserted here before the
    index is read: the green at the end of this node is only worth what that number is.
    """
    root = writer_tree(tmpdir / "facts", junk=[LIVE_JUNK], accepted=[LIVE_SURVIVOR])
    _index(store, root)
    assert len(store.facts_idx.for_entity(LIVE_JUNK, include_expired=True)) == 4, (
        "fixture: the clipped name is indexed off its escaped field and served")
    assert len(store.facts_idx.for_entity(LIVE_SURVIVOR, include_expired=True)) == 2

    pairs, unpaired, _ = ejm.plan(root)
    assert [p["junk"] for p in pairs] == [LIVE_JUNK] and unpaired == []
    moved, failures = ejm.apply_pairs(root, pairs, apply=True)
    assert failures == []
    assert sum(m["rewritten"] for m in moved) == 16, (
        "4 files x 4 name-bearing lines each: two escaped entity fields, the heading and "
        "the `**Entity:**` line. 8 means the escaped pair was skipped, which is the "
        "defect — the index would then still serve the merged name")
    ejm.reindex(root, [m["junk"] for m in moved], get_store=lambda: store)
    assert store.facts_idx.for_entity(LIVE_JUNK, include_expired=True) == [], (
        "the store still serves a name the tree no longer holds")
    assert len(store.facts_idx.for_entity(LIVE_SURVIVOR, include_expired=True)) == 6, (
        "the survivor's rows must survive the reindex")


# ── Clause 4: the orphan-field pass, keyed on front matter, renaming nothing ───

def test_the_orphan_field_pass_retargets_by_front_matter_and_renames_nothing(tmpdir, store, capsys):
    r"""Clause 4, on the directory layout the live residue has.

    The refused name has no directory of its own: `apply_pairs` has nothing to move, and
    the file that names it is already sitting in the survivor's directory. Three controls
    are planted beside it, each answering a different way the pass could be wrong:

      * a file whose FILENAME carries the clipped stem but whose front matter is clean —
        the index keys on `fm["entity"]`, so the field is the only thing worth keying on,
        and a pass that matched names would "repair" this file and change nothing;
      * a `type: overview` file with the same orphan field — the pass's own words are "a
        `type: facts` file", `facts_idx` indexes facts files only, and the duplicate
        clipped overview in that live directory is owed a separate ruling;
      * a survivor-named file already present where a rename would have put the repaired
        one, which is the live `Patricija Žemaitytė-relationship.md` collision: the
        no-overwrite rule at `apply_pairs` :334-335 is why this repair renames nothing at
        all rather than renaming and choosing a copy.
    """
    root = tmpdir / "facts"
    surv = root / LIVE_SURVIVOR
    surv.mkdir(parents=True)
    orphan = surv / f"{LIVE_JUNK}-event.md"
    orphan.write_text(writer_fact_body(LIVE_JUNK, 0), encoding="utf-8")
    named_clean = surv / f"{LIVE_JUNK}-relationship.md"
    named_clean.write_text(writer_fact_body(LIVE_SURVIVOR, 1), encoding="utf-8")
    # A `type: overview` file carrying the same orphan field — and GIVEN a `facts:` list on
    # purpose. A real overview has no facts list, so `parse_fact_file` returns none and the
    # "indexable at all" arm would exclude it by itself, leaving the type filter pinned by
    # nothing; with a list present, only the type arm stands between this file and a
    # rewrite. It mirrors `kg_store._rows_for_file`, where an explicit `type` wins.
    overview = surv / f"{LIVE_JUNK}-overview.md"
    overview.write_text("---\n"
                        + yaml.dump({"type": "overview", "entity": LIVE_JUNK,
                                     "facts": [{"entity": LIVE_JUNK,
                                                "fact": "an overview that carries facts"}]},
                                    default_flow_style=False, sort_keys=False)
                        + "---\n\n# overview\n", encoding="utf-8")
    occupant = surv / "2026-11-17-occupant.md"
    occupant.write_text("the survivor's own record\n", encoding="utf-8")

    assert entity_fields_of(orphan)[0] == LIVE_JUNK
    assert not (root / LIVE_JUNK).is_dir(), (
        "fixture: the refused name must have no directory of its own, or the pair walk "
        "would own this file and the pass under test would be untested")

    before = {p.name: p.read_bytes() for p in surv.iterdir()}
    capsys.readouterr()
    out = ejm.run(root, apply=True, get_store=store)
    logged = capsys.readouterr().out

    assert out["pairs"] == 0 and out["moved"] == 0, (
        "a dirless refused name pairs with nothing, so this repair must not be reached "
        "through the pair walk")
    assert out["orphan_fields_repaired"] == 1, out
    assert "orphan-field fact files: 1" in logged, logged
    assert LIVE_SURVIVOR in logged and LIVE_JUNK in logged, (
        "the report must name both the field it found and where it is sending it")

    assert {p.name for p in surv.iterdir()} == set(before), (
        "the repair renamed a file; the index derives its entity from the front matter, "
        "so a rename buys nothing and collides where the live tree already collides")
    assert orphan.exists(), "the repaired file left the path it was repaired at"
    top, per_fact = entity_fields_of(orphan)
    assert top == LIVE_SURVIVOR, f"the orphan field reads {top!r} after the run"
    assert per_fact == [LIVE_SURVIVOR], f"the per-fact orphan field reads {per_fact!r}"
    assert orphan.read_bytes() != before[orphan.name], "nothing was rewritten"

    assert occupant.read_bytes() == before[occupant.name], (
        "the file standing where a rename would have landed was overwritten")
    assert named_clean.read_bytes() == before[named_clean.name], (
        "a clean file was rewritten because its FILENAME carried the clipped stem")
    assert entity_fields_of(overview)[0] == LIVE_JUNK, (
        "a type: overview file is not this pass's — facts_idx indexes facts files, and "
        "the duplicate overview is owed its own ruling")


def test_the_orphan_field_pass_repairs_a_run_that_has_no_pairs_at_all(tmpdir, store, capsys):
    r"""Clause 4's "whether or not that run has any pair", which is the live case.

    The residue the December 8 run left reports `0 pairs ready`: the clipped name has no
    directory, so `plan()` has nothing to pair and `apply_pairs` iterates an empty list.
    A pass hung inside `apply_pairs` therefore never runs, and the shipped `run()` prints
    both its branches with no early exit at zero pairs — so this node's tree has exactly
    one directory, exactly one fact file, no pair, and the pass must still fire.
    """
    root = tmpdir / "facts"
    surv = root / LIVE_SURVIVOR
    surv.mkdir(parents=True)
    orphan = surv / f"{LIVE_JUNK}-event.md"
    orphan.write_text(writer_fact_body(LIVE_JUNK, 0), encoding="utf-8")

    assert ejm.plan(root)[0] == [], "fixture: this tree has no pair to move"
    capsys.readouterr()
    out = ejm.run(root, apply=True, get_store=store)
    logged = capsys.readouterr().out
    assert out["pairs"] == 0
    assert out["orphan_fields_repaired"] == 1, out
    assert "0 pair" in logged, logged
    assert entity_fields_of(orphan)[0] == LIVE_SURVIVOR


def test_a_pair_move_cannot_leave_the_file_it_moved_naming_a_refused_name(tmpdir, store, capsys):
    r"""The post-condition is about the tree a run LEAVES, so this pins where the pass sits.

    One fact file, one refused directory that pairs, and a field naming a DIFFERENT clipped
    name that has no directory: `rewrite_entity` is called with that directory's own name, so
    it matches none of this file's four sites, and the merge would file it under `Eyal Bl/`
    still indexed as `Stray Kl...`. Only a scan that runs AFTER the walk can see it — the file
    is in a refused directory beforehand, which is the directory class this pass deliberately
    leaves to the pair. Zero such files exist on the live tree today, which is why the shape
    needs a fixture: it is the only way the ordering is pinned rather than assumed.
    """
    root = tmpdir / "facts"
    (root / "Eyal Bl...").mkdir(parents=True)
    (root / "Eyal Bl").mkdir()
    src = root / "Eyal Bl..." / "2026-11-17-stray.md"
    src.write_text(writer_fact_body("Stray Kl...", 0), encoding="utf-8")
    assert not (root / "Stray Kl...").is_dir()

    capsys.readouterr()
    out = ejm.run(root, apply=True, get_store=store)
    logged = capsys.readouterr().out
    assert out["pairs"] == 1 and out["moved"] == 1, out
    assert out["orphan_fields_repaired"] == 1, (
        f"the merge filed the file under its survivor and left the field alone: {out}")
    assert "orphan-field fact files: 1" in logged, logged

    dst = root / "Eyal Bl" / "2026-11-17-stray.md"
    assert dst.exists() and not src.exists(), "the pair move did not happen as described"
    top, per_fact = entity_fields_of(dst)
    assert (top, per_fact) == ("Eyal Bl", ["Eyal Bl"]), (
        f"the tree this run left has {top!r} / {per_fact!r}: the acceptance is that no merge "
        f"leaves a fact file naming a refused name, and an index row for `Stray Kl...` is "
        f"exactly such a file")
    assert store.facts_idx.for_entity("Stray Kl...", include_expired=True) == []


def test_the_orphan_pass_takes_a_name_the_run_just_retired_but_not_one_still_on_disk(tmpdir, store):
    r"""Clause 4's other edge, stated where the pass actually runs: after the pair walk.

    Two files sit in the survivor's directory `Eyal Bl/`, both naming a refused name, and the
    run retires one of those names and not the other:

      * `merged.md` names `Eyal Bl...`, which the pair walk merges and REMOVES. Before the
        walk that name still has a directory, so the pass must skip it; after the walk it has
        none, and leaving it would be the residue this clause forbids. This is the file that
        makes the pass's position load-bearing — a scan run before the walk skips it and the
        run then finishes with an orphan it promised not to leave.
      * `standing.md` names `Zzqq Xy...`, a refused name with no completion, which `plan()`
        reports unpaired and leaves on disk. That name still has its directory at the end of
        the run, so it is that directory's own residue, for a run that pairs it — and a pass
        that reached into it would be retargeting a name whose refused directory is still
        standing, which is how a merge ends up with two owners for one name.
    """
    root = writer_tree(tmpdir / "facts", junk=["Eyal Bl...", "Zzqq Xy..."],
                       accepted=["Eyal Bl"])
    merged = root / "Eyal Bl" / "2026-11-17-merged.md"
    merged.write_text(writer_fact_body("Eyal Bl...", 7), encoding="utf-8")
    standing = root / "Eyal Bl" / "2026-11-17-standing.md"
    standing.write_text(writer_fact_body("Zzqq Xy...", 8), encoding="utf-8")
    assert (root / "Eyal Bl...").is_dir() and (root / "Zzqq Xy...").is_dir(), (
        "fixture: both refused names must start with a directory of their own")

    out = ejm.run(root, apply=True, get_store=store)
    assert out["pairs"] == 1 and out["moved"] == 4, out
    assert not (root / "Eyal Bl...").exists(), "the pair retired the name as described"
    assert (root / "Zzqq Xy...").is_dir(), (
        "fixture: an unpaired refused dir must still be standing at the end of the run, or "
        "the standing half of this control tests nothing")

    assert entity_fields_of(merged)[0] == "Eyal Bl", (
        "the name this run retired is still named by a file inside its survivor")
    assert entity_fields_of(standing)[0] == "Zzqq Xy...", (
        "the pass retargeted a name whose refused directory is still on disk")
    assert out["orphan_fields_repaired"] == 1, out


# ── Clause 5: the dry pass reports the count and moves nothing ────────────────

def test_the_dry_pass_prints_the_orphan_field_count_and_moves_nothing(tmpdir, store, capsys):
    r"""Clause 5, read off stdout the way an attended operator reads it.

    The count is the number an operator is deciding on, so it is asserted as printed text
    and it is asserted at zero on a clean tree: a dry run that reported nothing on a clean
    root and something on a dirty one would be indistinguishable from a pass that never
    ran, which is #4780's shape — a green that cannot fire.
    """
    root = tmpdir / "facts"
    surv = root / LIVE_SURVIVOR
    surv.mkdir(parents=True)
    for name in ("event", "relationship"):
        (surv / f"{LIVE_JUNK}-{name}.md").write_text(
            writer_fact_body(LIVE_JUNK, 0), encoding="utf-8")
    (root / CLEAN).mkdir()
    (root / CLEAN / f"{CLEAN}-event.md").write_text(fact_body(CLEAN, 0), encoding="utf-8")

    before = {p: p.read_bytes() for p in root.rglob("*.md")}
    capsys.readouterr()
    out = ejm.run(root, get_store=store)
    logged = capsys.readouterr().out

    assert out["dry_run"] is True
    assert out["orphan_fields"] == 2, out
    assert "orphan-field fact files: 2" in logged, logged
    assert "would retarget" in logged, logged
    assert "DRY RUN" in logged and "--apply" in logged
    assert {p: p.read_bytes() for p in root.rglob("*.md")} == before, (
        "a dry run repaired something")
    assert (root / LIVE_SURVIVOR).is_dir() and entity_fields_of(
        surv / f"{LIVE_JUNK}-event.md")[0] == LIVE_JUNK

    clean = writer_tree(tmpdir / "clean", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    capsys.readouterr()
    clean_out = ejm.run(clean, get_store=store)
    clean_logged = capsys.readouterr().out
    assert clean_out["orphan_fields"] == 0, clean_out
    assert "orphan-field fact files: 0" in clean_logged, clean_logged
