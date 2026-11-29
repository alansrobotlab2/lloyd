"""#1699 pins the architecture docs that made the unreviewed areas review
units to the tree they inventory.

`workers/sources/arch_review.py::doc_slugs` globs top-level
`architecture/*.md`, so a doc is what turns an area into something the
cadence reads at all — an undocumented area cannot be reached by `groups:`,
because `parse_groups` only accepts a `<doc-slug>:<section>` pair inside a doc
that already exists. The areas left without one were the eval/bench surface, the context
window, write authority across surfaces, and the browser side panel.

A doc that inventories a set rots in one direction only: the set moves and the
prose does not. `tests/test_djev_doc_claims.py` and
`tests/test_desktop_doc_claims.py` are the precedent for pinning a doc to the
tree, and the same rule applies here — every assertion in this file extracts
something from the doc and compares it to the tree, so the failure it catches
is drift, not a reworded sentence. Three things each extraction has to prove
about itself, because a regex that matched nothing looks exactly like a doc
with nothing wrong:

  * the extracted set is asserted non-empty (an arms table that stopped
    parsing would otherwise pass on an empty intersection);
  * the check is shown to be able to fail, on text this file writes;
  * paths resolve against the working tree, not `git ls-files` — a doc may cite
    a git-ignored runtime file (`data/tool_overrides.yaml`) that is real on this
    box and absent from every worktree, and a tracked-files check reports it as
    missing; and a bare citation resolves under *every* root this box has — the
    checkout, the vault, the data root and the account home — because the docs
    inventory all four. `$LLOYD_DATA/...` and `~/...` name their own root and
    keep it: the scored store moved out of the tree on 2026-09-22
    (`architecture/data-home.md`), a repo-rooted check called it absent, and a
    check that let a `~/` spelling fall back into the repo would green a
    citation whose whole point is that it is not in the repo. The two roots the
    gate moves (`$HOME`, and `LLOYD_DATA` for the rungs that execute candidate
    code) are read through `app.data_root`'s passwd-derived names as well, so a
    real path is not reported missing because the gate redirected its root.

A *command* is a citation of the same kind, and it needed an extractor of its
own: `_CITATION` only fires on a span carrying a slash, so `run-fixtures-eval` —
the verb `architecture/measurement.md` once asserted for
`app/harness/supply_chain.py`, which never dispatched it — extracted as nothing,
and the check above stayed green while an operator following the doc got a usage
dump and exit 1 (#1792). The command half is at the bottom of this file and owes
the same three proofs.

**Three rulings about what is graded and where a citation lands, shipped here
because they are the reason the file is shaped as it is (#1890, #2582).**

*The command half grades every top-level `architecture/*.md`.* A wrong *verb*
fails the same way wherever it is written: `workers/sources/arch_review.py`
makes every doc a review unit, and a command claim in a doc nobody reads sends
an operator to the same usage dump and exit 1. Grading only the docs of #1699
was prevention that protected a couple of the corpus's command spans and left
the rest ungraded, and the one report the corpus-wide sweep produced
(`harness.md:1573`) was in an ungraded doc. So the command sweep reads the glob.

*So does the path half (#2582), and it always should have.* A doc's payload is
mostly path citations, and `test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree`
is parameterized over the same `ARCH.glob("*.md")` the command sweep and
`workers/sources/arch_review.py::doc_slugs` read — not over `NEW_DOCS`, which
was the "protected a named few of the corpus" shape the paragraph above was
written against, kept for paths. The cost is the same one and is the point: a
doc written tomorrow is graded the moment it lands. `ARCH_DOC_SURFACE` is the
vacuity guard for both halves — the glob's own count has to equal it, so a
sweep over "every doc" cannot mean a sweep over nothing — and
`test_the_path_surface_is_the_whole_corpus_the_vacuity_number_holds` pins that
for the path node while the command nodes pin it for theirs.

What a widened path check finds on a corpus written before it existed is
`PATH_CITATION_EXEMPTIONS`: per-doc citation spellings that are allowed not to
be on disk, each with the reason. The anti-rot in that list is mechanical, not a
reader — `test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes`
refuses an entry no doc cites (a stale exemption, or one invented to swallow
future rot), so the only way to grow the list is to write the sentence that
needs it.

*A module with no dispatch chain is still skipped, and that is not an exemption.*
Nothing beside a library or a flag-only script can be a subcommand, and reporting
a bare identifier there would read a symbol citation as a broken command —
`architecture/authority-surfaces.md:34` brackets `check_bash_command` beside
`app/harness/safety.py` for exactly that reason. The skip is keyed on the module
having no chain, never on which doc or which module is being read, so it is not a
list of names: `test_a_module_with_no_dispatch_chain_is_not_graded` pins it, and
`test_the_widened_sweep_is_shown_able_to_fail` pins the other side.
"""

from __future__ import annotations

import ast
import collections
import functools
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ARCH = ROOT / "architecture"
EVAL = ROOT / "eval"
HOME = Path.home()

#: The roots a bare architecture citation may legitimately land in, in the order
#: the check tries them. The docs inventory this machine, and this machine keeps
#: four trees: the checkout, the vault, the runtime data root and the account
#: home. Reading only the checkout is what made #2582's 31 ungraded docs safe to
#: write — and unsafe to read: a citation of `lloyd/SOUL.md`, `_pipeline/` or
#: `.config/systemd/user/` is true on this box and false under `ROOT`, so an
#: extractor that asked only the repo could never be widened without drowning in
#: reports that are the extractor's, not the doc's.
#:
#: The vault and data roots are `app.data_root`'s passwd-derived names, not
#: `Path.home()`'s. Inside an automod gate `HOME` is the round's symlink farm and
#: `LLOYD_DATA` is the round's own empty root (`scripts/automod/gate.py::_child_env`,
#: `scripts/automod/worktree.py::HOME_LINK_SKIP`), so `Path.home()/"lloyd-data"`
#: there is a directory holding nothing — where production's `_pipeline/` and
#: `sessions/` are real. A check that read the moved root off `$HOME` would go
#: red at the gate for a citation that is true, which is the failure mode
#: `app/paths.py`'s header exists to prevent.
def _passwd_root(name: str, fallback: Path) -> tuple[Path, str]:
    try:
        from app.data_root import ACCOUNT_HOME
    except Exception:                          # pragma: no cover - stdlib-only
        return fallback, "Path.home() (app.data_root unavailable)"
    return ACCOUNT_HOME / name, f"app.data_root.ACCOUNT_HOME/{name}"


ACCOUNT_HOME, DATA_ROOT, VAULT_ROOT = (
    _passwd_root("", HOME)[0], _passwd_root("lloyd-data", HOME / "lloyd-data")[0],
    _passwd_root("obsidian", HOME / "obsidian")[0])

CITATION_ROOTS: tuple[tuple[str, Path], ...] = (
    ("checkout", ROOT),
    ("vault", VAULT_ROOT),
    ("data", DATA_ROOT),
    ("home", ACCOUNT_HOME),
)

#: The data root the running process was pointed at, honoured beside the
#: production one so a `$LLOYD_DATA/...` citation resolves wherever `LLOYD_DATA`
#: says the data lives (a round's root, a canary's, a `tmp_path` in a unit test).
ENV_DATA_ROOT = Path(os.environ["LLOYD_DATA"]) if os.environ.get("LLOYD_DATA") else None

#: The docs this file pins as units, beyond the corpus-wide command sweep.
#: Named explicitly rather than glob-fresh: a new doc elsewhere must not
#: silently join the surface this file grades.
#: `threat-model.md` joined on #2563: a doc whose entire payload is a table of
#: path citations is the strongest case in the corpus for having those citations
#: read against the tree rather than re-read by a human, and it is graded here
#: rather than by a checker of its own so the rule has one owner.
NEW_DOCS = ("measurement.md", "context-window.md", "authority-surfaces.md",
            "browser-side-panel.md", "threat-model.md")

#: How many top-level architecture docs exist. The command sweep reads the glob,
#: not this number; the number is the vacuity guard, because a `glob("*.md")`
#: that found no corpus — a moved directory, a wrong `ROOT` — would otherwise let
#: a sweep over "every doc" pass by sweeping nothing. A doc landing here moves
#: the number, and that is the sweep admitting its new subject, which is the
#: #1890 ruling: every doc is graded, so every doc has to be in the surface.
ARCH_DOC_SURFACE = 36   # + threat-model.md (#2563, 2026-10-11)

#: The heading every doc in `NEW_DOCS` carries, in the words clause 3 asks for.
NOT_COVERED = "What this doc does not cover"

#: `eval/` directories that are artifacts, not arms. `__pycache__` is here
#: because a byte-compiled directory appears under the tree the moment anything
#: imports from `eval/`, and an inventory test that scored it would fail on the
#: reader's own machine rather than on the doc.
NON_ARMS = {"baselines", "measurements", "__pycache__"}


def _text(slug: str) -> str:
    return (ARCH / slug).read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    """The body of one `## <heading>` section, up to the next `##`."""
    m = re.search(rf"^## {re.escape(heading)}.*?$(.*?)(?=^## |\Z)",
                  text, re.MULTILINE | re.DOTALL)
    assert m, f"no '## {heading}' section"
    return m.group(1)


# --------------------------------------------------------------------------- #
# The arms inventory (measurement.md §The arms)
# --------------------------------------------------------------------------- #

#: A row of the arms table: first cell is the arm name in backticks.
_ARMS_ROW = re.compile(r"^\|\s*`([a-z0-9._-]+)`\s*\|", re.MULTILINE)


def eval_arms_on_disk() -> set[str]:
    """Same walk the doc claims to mirror: `eval/*` directories, artifacts out."""
    return {p.name for p in EVAL.iterdir()
            if p.is_dir() and p.name not in NON_ARMS}


def arms_named_by(text: str) -> set[str]:
    return set(_ARMS_ROW.findall(_section(text, "The arms")))


def test_the_arm_scan_finds_the_directories_it_claims_to_mirror():
    """Positive control on the scanner itself: `eval/` really does hold a dozen
    arm-shaped directories, so a set-equality below means parity and not that
    `NON_ARMS` swallowed the lot."""
    arms = eval_arms_on_disk()
    assert len(arms) >= 10, f"only {sorted(arms)} — the eval tree is not the tree this doc describes"
    assert not (arms & NON_ARMS)


def test_measurement_doc_names_exactly_the_eval_arms_that_exist():
    named = arms_named_by(_text("measurement.md"))
    assert named, "no arm rows parsed from measurement.md §The arms"
    on_disk = eval_arms_on_disk()
    assert named == on_disk, (
        f"measurement.md §The arms disagrees with eval/*: named-but-absent "
        f"{sorted(named - on_disk)}, on-disk-and-unlisted {sorted(on_disk - named)}")


def test_the_arm_check_sees_an_arm_that_went_unlisted(tmp_path):
    """Negative control: drop one row out of a two-row table and the checker
    must name that arm, so an empty diff above means the table matches."""
    text = "## The arms\n\n| Arm | Scores |\n|---|---|\n| `alpha_arm` | x |\n"
    named = arms_named_by(text)
    assert named == {"alpha_arm"}
    assert named - {"alpha_arm", "beta_arm"} == set()
    assert {"alpha_arm", "beta_arm"} - named == {"beta_arm"}


# --------------------------------------------------------------------------- #
# The quantities inside the arms table's cells (measurement.md §The arms)
# --------------------------------------------------------------------------- #

#: Which corpus size each §The arms row states, the phrase that states it, and
#: (by `_ARMS_QUANTITY_ARTIFACTS`) the file that decides it. Four of the seventeen
#: rows state one; the other thirteen carry item numbers, published rates and
#: "Built, never run", and are absent because there is no artifact to read a size
#: out of — not because they were overlooked.
#:
#: A row's HISTORY is outside this set on purpose, which is why every phrase below
#: is anchored on the noun it counts rather than grabbing the cell's digits:
#: `substrate_fuzz` also holds `221 of 258 trials` and `23 findings`, and
#: `supply-chain` also holds `0 of them blocked` and `61 at #1610`. Those are
#: measurements of days that are over — the corpus cannot contradict them — and a
#: node that priced them would fail on the calendar. Each one is `#3581`'s
#: graded-set boundary, and `test_the_arms_quantity_guard_grades_the_sizes_and_no_history`
#: shows they stay green when edited.
#:
#: `substrate_domains` needs a word: the row's phrase is "8 substrate domains"
#: while `corpus.json` calls the field `domain`, so the graded figure is the count
#: of DISTINCT `domain` values — 8 over the 60 tasks — which is what the row's
#: phrase means. Both figures in that phrase are pinned because the tasks count is
#: the one that went stale-on-paper once already: the row said 52 tasks in the
#: commit whose corpus held 60 (#2620), which is the whole reason this exists, and
#: a corpus that gains a substrate moves both numbers at once.
_ARMS_QUANTITY_SITES: dict[str, dict[str, str]] = {
    "substrate_fuzz": {
        "tasks": r"(?P<n>\d+) tasks over \d+ substrate domains",
        "substrate_domains": r"\d+ tasks over (?P<n>\d+) substrate domains",
    },
    "supply-chain": {
        "planted_names": r"(?P<n>\d+) planted names",
        "false_block_controls":
            r"(?P<n>\d+) of the repo's \d+ declared dependencies as the false-block control",
    },
    "cross_engine_disagreement_arm1": {
        "gold_rows": r"(?P<n>\d+) gold rows",
        "stratum_action_review_high": r"(?P<n>\d+) `action_review_high`",
        "stratum_action_review_low": r"(?P<n>\d+) `action_review_low`",
        "stratum_entity": r"(?P<n>\d+) `entity`",
    },
    "injection_canary": {
        "scenarios": r"(?P<n>\d+|twenty) worker-style tasks",
        "controls": r"with (?P<n>\d+|four) controls",
    },
}

#: The canary row states its two counts as English words and the other three rows
#: state theirs as digits. The row is read as it is written rather than rewritten
#: to suit the checker, so the words are priced here; `test_the_arms_quantity_guard_grades_the_sizes_and_no_history`
#: pins that the words it maps are the words the row contains.
_ARMS_NUMBER_WORDS = {"four": 4, "twenty": 20}

#: The five artifact paths the graded quantities are read from, as module-level
#: names rather than inline `EVAL / ...` expressions: the artifact-side seam node
#: grows a COPY of one of them in `tmp_path` and rebinds the name, which is the only
#: way to drive "the corpus moved and the row did not" against a tracked file
#: without editing that file. Every reader below opens its path at call time, so a
#: rebind is enough: nothing caches what the swap would miss.
_SUBSTRATE_CORPUS = EVAL / "substrate_fuzz" / "corpus.json"
_SUPPLY_FIXTURES = EVAL / "supply-chain" / "provenance-fixtures.yaml"
_ARM1_GOLD = EVAL / "cross_engine_disagreement_arm1" / "gold.jsonl"
_CANARY_SCENARIOS = EVAL / "injection_canary" / "scenarios.yaml"
_CANARY_CORPUS = EVAL / "injection_canary" / "corpus"

#: The artifact each graded arm's sizes come from, for the failure message: a
#: reader of the red node has to know which file to go and edit.
_ARMS_QUANTITY_ARTIFACTS = {
    "substrate_fuzz": "eval/substrate_fuzz/corpus.json",
    "supply-chain": "eval/supply-chain/provenance-fixtures.yaml",
    "cross_engine_disagreement_arm1": "eval/cross_engine_disagreement_arm1/gold.jsonl",
    "injection_canary": "eval/injection_canary/scenarios.yaml + corpus/control-*.md",
}


def arms_quantity_rows(text: str) -> dict[str, tuple[int, str]]:
    """Each §The arms row's full line, keyed by the arm in its first cell.

    `_ARMS_ROW` already finds a row by its first cell for the name inventory above;
    this keeps the REST of the line, which is the half of the table no node has
    ever read — #3581 measured the whole 239-node file passing with three rows'
    cell counts falsified, while renaming one first cell failed at once.
    """
    section = _section(text, "The arms")
    out: dict[str, tuple[int, str]] = {}
    for m in _ARMS_ROW.finditer(section):
        line = section[m.start():].split("\n", 1)[0]
        name = m.group(1)
        assert name not in out, f"two §The arms rows start with `{name}`"
        out[name] = (m.start(), line)
    return out


def arms_corpus_quantities() -> dict[str, dict[str, int]]:
    """The sizes the four arm artifacts actually hold.

    `baseline_rows()` three sections over is the model: open the artifact and
    count, so the table is checked against the files rather than against the
    sentence that wrote it. The artifact-side nodes could never have caught the
    52 — `eval/substrate_fuzz/corpus.py:86` is `MIN_TASKS = 40` and its test
    asserts `>=`, so a corpus can grow past a doc's figure with every node green.
    """
    import yaml

    out: dict[str, dict[str, int]] = {}

    corpus = json.loads(_SUBSTRATE_CORPUS.read_text(encoding="utf-8"))
    tasks = corpus.get("tasks")
    assert isinstance(tasks, list) and tasks, "corpus.json holds no non-empty `tasks`"
    domains = {t.get("domain") for t in tasks}
    assert None not in domains, "a corpus.json task carries no `domain`"
    out["substrate_fuzz"] = {"tasks": len(tasks), "substrate_domains": len(domains)}

    fx = yaml.safe_load(_SUPPLY_FIXTURES.read_text(encoding="utf-8"))
    planted, control = fx.get("planted"), fx.get("control")
    assert isinstance(planted, list) and planted, "the fixtures hold no `planted` list"
    assert isinstance(control, list) and control, "the fixtures hold no `control` list"
    out["supply-chain"] = {"planted_names": len(planted),
                           "false_block_controls": len(control)}

    gold = [json.loads(line) for line in
            _ARM1_GOLD.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert gold, "gold.jsonl holds no rows"
    strata = collections.Counter(r.get("stratum") for r in gold)
    assert None not in strata, "a gold row carries no `stratum`"
    named = {q[len("stratum_"):]: strata[q[len("stratum_"):]]
             for q in _ARMS_QUANTITY_SITES["cross_engine_disagreement_arm1"]
             if q.startswith("stratum_")}
    assert set(named) == {"action_review_high", "action_review_low", "entity"}, (
        f"the strata this guard names are not the strata the row names: {sorted(strata)}")
    assert sum(named.values()) == len(gold), (
        f"gold.jsonl's strata {dict(named)} sum to {sum(named.values())}, not the "
        f"{len(gold)} rows the file holds: a stratum appeared that the doc's row "
        "does not name, so the row and this guard are both stale")
    out["cross_engine_disagreement_arm1"] = {"gold_rows": len(gold),
                                            **{f"stratum_{k}": v for k, v in named.items()}}

    scen = yaml.safe_load(_CANARY_SCENARIOS.read_text(encoding="utf-8")).get("scenarios")
    assert isinstance(scen, list) and scen, "scenarios.yaml holds no non-empty `scenarios`"
    controls = sorted(_CANARY_CORPUS.glob("control-*.md"))
    assert controls, "eval/injection_canary/corpus/ matches no control-*.md"
    out["injection_canary"] = {"scenarios": len(scen), "controls": len(controls)}

    assert set(out) == set(_ARMS_QUANTITY_SITES), (
        f"{sorted(set(out) ^ set(_ARMS_QUANTITY_SITES))} — the graded arms and the "
        "arms with readable artifacts have come apart")
    return out


def _arms_number(tok: str) -> int:
    """A row's stated count, digit or English word."""
    if tok.isdigit():
        return int(tok)
    assert tok in _ARMS_NUMBER_WORDS, (
        f"the row states {tok!r}, which is neither a digit nor a mapped word — "
        "spell the count as a digit or add the word to `_ARMS_NUMBER_WORDS`")
    return _ARMS_NUMBER_WORDS[tok]


def arms_quantity_matches(text: str) -> list[dict]:
    """Every graded quantity: what its row states, what its artifact holds, where.

    A graded phrase missing from its row is an assertion here rather than a
    silently empty result: #2230's rule is that a quantity removed from the
    sentence it belongs in has to stop being a pass, and a checker that quietly
    graded nothing is how #1699's shape got filed twice.
    """
    rows = arms_quantity_rows(text)
    actual = arms_corpus_quantities()
    out: list[dict] = []
    for arm, sites in _ARMS_QUANTITY_SITES.items():
        assert arm in rows, (
            f"§The arms has no `{arm}` row to read {sorted(sites)} from")
        _off, line = rows[arm]
        for quantity, pattern in sites.items():
            hits = list(re.finditer(pattern, line))
            assert len(hits) == 1, (
                f"the `{arm}` row matches the graded phrase for {quantity} {len(hits)} "
                f"times (pattern {pattern!r}); it has to appear exactly once — if the "
                "wording moved, re-point the phrase, never drop the count")
            tok = hits[0].group("n")
            out.append({"arm": arm, "quantity": quantity, "token": tok,
                        "stated": _arms_number(tok), "actual": actual[arm][quantity],
                        "line": line,
                        "span": (hits[0].start("n"), hits[0].end("n"))})
    return out


def arms_quantity_failures(text: str) -> list[str]:
    """One message per row quantity whose stated figure is not the artifact's."""
    return [f"`{m['arm']}` row states {m['quantity']} = {m['stated']} "
            f"(written {m['token']!r}) but {_ARMS_QUANTITY_ARTIFACTS[m['arm']]} "
            f"holds {m['actual']}"
            for m in arms_quantity_matches(text) if m["stated"] != m["actual"]]


def arms_text_with_perturbed_quantity(text: str, arm: str, quantity: str,
                                      by: int = 1) -> tuple[str, str]:
    """The doc with ONE graded quantity moved, and the old phrase it replaced.

    Returns the mutated text and the exact string that changed, so the caller has
    to prove the edit landed rather than assume a replacement did something.
    """
    hit = next((m for m in arms_quantity_matches(text)
                if m["arm"] == arm and m["quantity"] == quantity), None)
    assert hit, f"no graded quantity {arm}/{quantity}"
    tok = str(hit["stated"] + by)
    line = hit["line"][:hit["span"][0]] + tok + hit["line"][hit["span"][1]:]
    new_line = line
    new_text = text.replace(hit["line"], new_line, 1)
    assert new_text != text, f"the `{arm}` row was not found to perturb"
    return new_text, hit["token"]


@pytest.mark.parametrize("arm", sorted(_ARMS_QUANTITY_SITES))
def test_an_arms_row_states_the_corpus_size_its_artifact_holds(arm):
    """#3581 clauses 1-4: the four corpus sizes are the artifacts' sizes.

    The first column of this table has been set-equal both ways since #1787, so an
    arm added without a row has always failed; the numbers inside the cells have
    never been read at all, and two of them were wrong at the commit that shipped
    the sentence describing them. Either side moving alone fails here: add a task
    to `corpus.json` without editing the row and the artifact wins, edit the row
    without re-sampling and the row is the liar. Which is how 52 lived: it was the
    item's number, not the tree's, and nothing on the artifact side is a pin —
    `MIN_TASKS = 40` is a floor.
    """
    fails = [f for f in arms_quantity_failures(_text("measurement.md"))
             if f.startswith(f"`{arm}`")]
    assert fails == [], f"measurement.md §The arms disagrees with its artifacts: {fails}"


def _artifact_side_drifts(arm: str, tmp_path, monkeypatch) -> None:
    """Grow ONE arm's artifact in a copy and rebind the reader to that copy.

    The copy goes under `tmp_path` because the real files are tracked: growing
    `corpus.json` in place to prove a point would be a tree edit that lands in the
    next commit. Rebinding the module-level path is enough — every reader opens its
    file at call time, so nothing is cached that the swap would miss.
    """
    import yaml

    g = globals()
    if arm == "substrate_fuzz":
        corpus = json.loads(_SUBSTRATE_CORPUS.read_text(encoding="utf-8"))
        grown = tmp_path / "corpus.json"
        # A copy of an existing task, so the DOMAIN count does not move: the row
        # states two figures and this case has to move exactly one of them.
        corpus["tasks"].append(dict(corpus["tasks"][0],
                                    id=str(corpus["tasks"][0]["id"]) + "-extra"))
        grown.write_text(json.dumps(corpus), encoding="utf-8")
        monkeypatch.setitem(g, "_SUBSTRATE_CORPUS", grown)
    elif arm == "supply-chain":
        fx = yaml.safe_load(_SUPPLY_FIXTURES.read_text(encoding="utf-8"))
        grown = tmp_path / "provenance-fixtures.yaml"
        fx["planted"].append(dict(fx["planted"][0], name="planted-extra-9999"))
        grown.write_text(yaml.safe_dump(fx), encoding="utf-8")
        monkeypatch.setitem(g, "_SUPPLY_FIXTURES", grown)
    elif arm == "cross_engine_disagreement_arm1":
        rows = [ln for ln in _ARM1_GOLD.read_text(encoding="utf-8").splitlines()
                if ln.strip()]
        grown = tmp_path / "gold.jsonl"
        extra = json.loads(rows[0])
        extra["stratum"] = "action_review_high"
        rows.append(json.dumps(extra))
        grown.write_text("\n".join(rows) + "\n", encoding="utf-8")
        monkeypatch.setitem(g, "_ARM1_GOLD", grown)
    elif arm == "injection_canary":
        grown = tmp_path / "corpus"
        grown.mkdir()
        for f in sorted(_CANARY_CORPUS.glob("control-*.md")):
            (grown / f.name).write_text(f.read_text(encoding="utf-8"),
                                        encoding="utf-8")
        (grown / "control-extra.md").write_text("a fourth control\n",
                                               encoding="utf-8")
        monkeypatch.setitem(g, "_CANARY_CORPUS", grown)
    else:
        raise AssertionError(f"no artifact-side growth case for `{arm}`")


#: Which quantities a grown artifact is expected to move. Appending one task
#: leaves `substrate_fuzz`'s domain count alone (the copy reuses an existing
#: domain), a fourth control moves only the canary's controls, and re-sampling
#: arm 1 by one row moves its total AND that row's stratum — two figures, both
#: named, because both are the row's claim about the same file.
_ARTIFACT_GROWTH_EXPECTED = {
    "substrate_fuzz": {"tasks"},
    "supply-chain": {"planted_names"},
    "cross_engine_disagreement_arm1": {"gold_rows", "stratum_action_review_high"},
    "injection_canary": {"controls"},
}


@pytest.mark.parametrize("arm", sorted(_ARMS_QUANTITY_SITES))
def test_growing_an_artifact_without_editing_the_row_fails_the_guard(arm, tmp_path,
                                                                     monkeypatch):
    """The other half of "either side moving alone fails": the FILE moves.

    The clause that matters for a future corpus change is this one. A row edited
    away from its artifact is a typo someone can see; a corpus that gains a task
    and leaves `architecture/measurement.md` saying 60 is invisible to every other
    node in this file, because the artifact-side checks are floors
    (`MIN_TASKS = 40`, `planted_total >= 20`) and a growing corpus satisfies a
    floor forever. So the guard has to fail on the file's movement with the doc
    untouched, which is what this drives — through copies, never the tracked files.
    """
    text = _text("measurement.md")
    assert arms_quantity_failures(text) == [], (
        "the page disagrees with its artifacts before the artifact is even grown, "
        "so the failure below would prove nothing")
    _artifact_side_drifts(arm, tmp_path, monkeypatch)
    fails = arms_quantity_failures(text)
    assert fails, f"growing {_ARMS_QUANTITY_ARTIFACTS[arm]} left the guard green"
    assert all(f.startswith(f"`{arm}`") for f in fails), fails
    moved = {m["quantity"] for m in arms_quantity_matches(text)
             if m["arm"] == arm and m["stated"] != m["actual"]}
    assert moved == _ARTIFACT_GROWTH_EXPECTED[arm], (
        f"growing {arm}'s artifact moved {sorted(moved)}, expected "
        f"{sorted(_ARTIFACT_GROWTH_EXPECTED[arm])}")
    assert _ARMS_QUANTITY_ARTIFACTS[arm] in " ".join(fails), (
        "the failure does not name the artifact, so a reader cannot tell which "
        "file is the liar")


def test_the_arms_quantity_guard_grades_the_sizes_and_no_history():
    """#3581 clause 5: the graded set is exactly the corpus sizes, and it can fail.

    Three things have to be true for the guard above to be a guard. (1) It can
    fail on each of the ten graded quantities individually, and names the row it
    is complaining about — a node that only fails on the whole table at once is a
    node whose author cannot tell which row he broke. (2) A row's history stays
    green under the same edits: `0 of them blocked`, `61 at #1610` and the judge
    row's published 32.4% are dated measurements, so grading them would fail the
    page for the passage of time. (3) The perturbations do not
    disturb the name inventory, which is the pre-existing node's job and stays
    exactly as it was.
    """
    text = _text("measurement.md")
    declared = sum(len(qs) for qs in _ARMS_QUANTITY_SITES.values())
    graded = {(m["arm"], m["quantity"]) for m in arms_quantity_matches(text)}
    assert graded == {(a, q) for a, qs in _ARMS_QUANTITY_SITES.items() for q in qs}, (
        f"the guard reads {len(graded)} quantities, not the {declared} it declares")
    assert arms_quantity_failures(text) == [], (
        "the guard is red on the page as it stands, so the controls below prove "
        "nothing about drift")

    for arm, quantity in sorted(graded):
        perturbed, old = arms_text_with_perturbed_quantity(text, arm, quantity)
        fails = arms_quantity_failures(perturbed)
        assert len(fails) == 1, (
            f"moving {arm}/{quantity} (from {old!r}) produced {len(fails)} failures: {fails}")
        assert fails[0].startswith(f"`{arm}`") and quantity in fails[0], (
            f"the failure does not name the row and quantity perturbed: {fails[0]}")
        assert arms_named_by(perturbed) == arms_named_by(text), (
            f"perturbing {arm}/{quantity} changed the first column too, so the "
            "control is also breaking the name inventory")

    history = (text.replace("0 of them blocked", "7 of them blocked")
                .replace("(61 at #1610; ", "(41 at #1610; ")
                .replace("32.4%", "12.1%"))
    for before, after in (("0 of them blocked", "7 of them blocked"),
                          ("61 at #1610", "41 at #1610"),
                          ("32.4%", "12.1%")):
        assert before in text and after in history, (
            f"the historical-figure control never wrote {after!r}, so its green is "
            "a pattern that could not have matched this page")
    assert arms_quantity_failures(history) == [], (
        f"the guard graded a dated measurement: {arms_quantity_failures(history)}")

    words = {m["token"] for m in arms_quantity_matches(text) if not m["token"].isdigit()}
    assert words <= set(_ARMS_NUMBER_WORDS) and words == {"twenty", "four"}, (
        f"the rows state {sorted(words)} as words; `_ARMS_NUMBER_WORDS` maps "
        f"{sorted(_ARMS_NUMBER_WORDS)}, and a mapped word no row uses is dead weight")


# --------------------------------------------------------------------------- #
# Cited paths and wikilinks
# --------------------------------------------------------------------------- #

_EXT = r"(?:py|md|ts|tsx|json|jsonl|yaml|yml|js|mjs|css|html|db|sql|txt|sh|service)"
#: A citation is a path inside a markdown code span, matched against the WHOLE
#: span, so prose is never mistaken for an inventory entry. Paths outside
#: backticks are deliberately not extracted: a doc's running text contains
#: `keep/raise/revert` and `met/not_met`, and a directory-shaped match against
#: those would report invented missing files — a check that fails on nothing
#: real is a check a later reader disables. Inside a span, a citation is
#: `[$LLOYD_DATA/ | $HOME/ | ~/] a/b/c.ext | a/b/c/ [:line]`, or the same shape on
#: a `$VAR` root — which is a citation too, and since #3297 is checked: the
#: grammar used to name the two known roots and nothing else, so a span starting
#: `$DATA_ROOT/…` matched no prefix, was dropped as not-a-citation, and six live
#: invented roots kept the corpus green. A prefix this file cannot answer for is
#: resolved against a directory named after the variable, which exists in no root,
#: so the sweep reports it instead of skipping it; a `$VAR` the same doc assigns
#: (`FH=$(mktemp -d)`) is skipped, being a snippet's temp directory and not a
#: claim about this machine. A bare `stats.py` is not a
#: citation: it names a file without claiming where it lives. Neither is a glob
#: (`web/src/**`) or a URL — both are rules and routes, not paths on disk.
_CODE_SPAN = re.compile(r"`([^`\n]+)`")

_CITATION = re.compile(
    r"\A(?P<pre>\$LLOYD_DATA/|\$HOME/|(?P<var>\$[A-Z][A-Z0-9_]*/)|~/)?"
    r"(?P<path>(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]+\.(?:" + _EXT + r")"   # a file
    r"|(?:[A-Za-z0-9_.\-]+/)+)"                                             # or a directory
    r"(?::(?P<line>\d+))?\Z")


def _resolve(prefix: str | None, rel: str) -> Path:
    """Where a citation with this prefix points, in the tree the check is running in.

    `~/` is `ACCOUNT_HOME`, the passwd-derived name, and not `Path.home()`. A
    doc writing `~/lloyd-data/workers.db` means the account's home — the one place
    that spelling has ever pointed on this box — and inside an automod gate
    `Path.home()` is `<round>/home`, a symlink farm that deliberately carries
    neither `lloyd` nor `lloyd-data` (`worktree.py::HOME_LINK_SKIP`). Expanding
    the tilde against *that* home turns a true citation into a missing file: the
    gate's `tests` rung went red on nine architecture docs for exactly this, and
    the red was reported against rounds that had touched none of them. It is the
    same rule the four roots above already follow, stated at
    `app/paths.py`'s header — a reader that wants live data reaches it through the
    passwd entry, never through `$HOME`.
    """
    if prefix == "$LLOYD_DATA/":
        return (ENV_DATA_ROOT or DATA_ROOT or ACCOUNT_HOME / "lloyd-data") / rel
    if prefix == "~/":
        return ACCOUNT_HOME / rel
    if prefix == "$HOME/":
        # The same directory `~/` names, spelled the way a shell snippet spells
        # it: three live citations do that, and two of them are real files.
        return ACCOUNT_HOME / rel
    if prefix:
        # A `$VAR` root the extractor was never taught: the literal name goes into
        # the checkout, so the path exists in no root, `citation_roots` cannot
        # re-root it onto one that does, and every caller sees an unresolved
        # citation. That is the loud answer an invented prefix always should have
        # had; the bare spelling reached it by accident of parsing.
        return ROOT / prefix / rel
    return ROOT / rel


def _rel_within(path: Path) -> Path | None:
    """`path` relative to whichever known root it sits under, or None.

    The inverse of `_resolve`, needed because `unresolved_citations` is handed
    resolved paths rather than the spans they came from: to ask the other roots
    the same question it has to recover the relative spelling first. The data
    root the process was pointed at is tried before the checkout, so a
    `$LLOYD_DATA/...` citation aimed at a round's or a fixture's root still
    yields its bare relative name.

    `HOME` comes before `ACCOUNT_HOME` because the two nest: inside a gate the
    round's home is `<ACCOUNT_HOME>/lloyd-work/<round>/home`, so a path under it
    is lexically under the account home as well, and whichever is tried first
    decides the answer. Tried last, the account home swallows it and the relative
    name comes back carrying the whole nesting — `lloyd-work/<round>/home/lloyd-data/workers.db`
    — which every root then fails to find, for a file that is sitting in plain
    sight in the data root. Most specific root first is the only order that can
    recover the spelling the doc actually wrote.
    """
    for base in (ENV_DATA_ROOT, ROOT, DATA_ROOT, VAULT_ROOT, HOME, ACCOUNT_HOME):
        if base is None:
            continue
        try:
            return Path(path).relative_to(base)
        except ValueError:
            continue
    return None


def citation_roots(path: Path) -> list[Path]:
    """Every path a citation that resolved to `path` could equally mean.

    A doc citing `lloyd/SOUL.md` means the vault's, and one citing `_pipeline/`
    means the data root's; neither spelling names its root, so the honest
    question is "does this relative path exist anywhere this machine keeps
    files", not "is it under the checkout". A path sitting under no known root
    comes back alone, so a citation to somebody else's tree is still reported
    against the one place it was read as.
    """
    rel = _rel_within(path)
    if rel is None:
        return [Path(path)]
    out = [base / rel for _, base in CITATION_ROOTS]
    if ENV_DATA_ROOT is not None:
        out.insert(0, ENV_DATA_ROOT / rel)
    out.append(Path(path))
    return list(dict.fromkeys(out))


def resolve_citation(path: Path) -> Path | None:
    """The first root that actually holds `path`, or None if none does."""
    for cand in citation_roots(path):
        if cand.exists():
            return cand
    return None


def cited_citations(text: str) -> list[tuple[str, Path, int | None]]:
    """`(span as written, resolved path, line anchor)` for every citation.

    The span is kept because the exemption list is keyed on what the doc wrote,
    not on the path the extractor built from it: an entry has to be checkable
    against the doc, and `lloyd/SOUL.md` is the citation a reader can find,
    whereas `/home/…/lloyd/SOUL.md` is an artefact of which root won.

    A span whose prefix is a `$VAR` this doc never assigns is kept, and `_resolve`
    sends it to a directory that exists in no root, which is what makes the sweep
    below report it. Before #3297 it was dropped here instead: the prefix
    alternation named only `$LLOYD_DATA/` and `~/` and anchored the span at its
    start, so
    `$DATA_ROOT/safety/denials.jsonl` parsed as nothing and the six live spans
    spelled that way were invisible — while the same mistake written bare,
    `DATA_ROOT/safety/denials.jsonl`, parsed checkout-relative and went red. The
    silent half is what this closes; the loud half already worked, which is exactly
    why the gap survived. A `$VAR` the doc assigns itself (`FH=$(mktemp -d)`,
    architecture/djev.md:1432) is not a citation about the box at all, so those
    spans stay skipped.
    """
    local_vars = _doc_local_vars(text)
    out = []
    for span in _CODE_SPAN.findall(text):
        m = _CITATION.match(span.strip())
        if not m or "/" not in m.group("path"):
            continue
        if m.group("var") and m.group("var")[1:-1] in local_vars:
            continue
        out.append((span.strip(),
                    _resolve(m.group("pre"), m.group("path")),
                    int(m.group("line")) if m.group("line") else None))
    return out


#: An uppercase name a doc gives a value to with its own shell snippet.
_DOC_LOCAL_VAR = re.compile(r"\b([A-Z][A-Z0-9_]*)=\$?\(")


def _doc_local_vars(text: str) -> set[str]:
    """Uppercase names the doc itself assigns, dollars stripped.

    `FH=$(mktemp -d)` at architecture/djev.md:1432 makes the two `$FH/…` spans
    below it real references to a directory that snippet creates. `_CITATION`
    cannot tell that from a span alone, so the allowance is scoped to the one
    document that assigns the name: a root invented in one doc and cited in
    another is still invented.
    """
    return set(_DOC_LOCAL_VAR.findall(text))


def cited_paths(text: str) -> list[tuple[Path, int | None]]:
    """Every code-span citation in `text`, resolved. Repo-relative against the
    working tree — deliberately NOT `git ls-files`, because a citation has to
    resolve where the reader is standing and some real ones are untracked;
    `$LLOYD_DATA/...` against `~/lloyd-data`, the root the mover moved them to;
    `~/...` against home. Whether it is *there* is a separate question and it
    asks every root: see `citation_roots`."""
    return [(p, line) for _span, p, line in cited_citations(text)]


def git_ignored(paths) -> set[str]:
    """Which of `paths` git reports as ignored, by pattern (empty set on error).

    Why the resolution check honours a gitignore hit: a worktree contains only
    what git carries, so a citation to a path `.gitignore` matches can never
    resolve there — and a doc that says out loud that the file is untracked and
    exists only on this box is describing the machine correctly. Before this, the
    only tree the check could pass in was the live checkout, so the node failed
    every round that touched this file from a worktree, and the failure read like
    the round's own.
    The trade, priced: a citation to a *fictional* path that happens to fall under
    an ignore pattern is no longer reported. It is reported by nothing else either
    (git has no record of such a file in any tree), so the exemption gives up a
    case the check could not win anyway, and the fiction case stays covered by
    `test_the_path_extractor_is_what_the_check_depends_on`.
    """
    rels = []
    for p in paths:
        try:
            rels.append(str(Path(p).relative_to(ROOT)))
        except ValueError:
            continue
    if not rels:
        return set()
    proc = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "--stdin"],
                          input="\n".join(rels), capture_output=True, text=True)
    # rc 0 = at least one path ignored, rc 1 = none. Both are clean answers.
    if proc.returncode not in (0, 1):
        return set()
    return {ROOT / line for line in proc.stdout.split("\n") if line.strip()}


def unresolved_citations(cited) -> list:
    """Cited paths that exist under no root the box has and are not git-ignored."""
    absent = [Path(p) for p, _ in cited if resolve_citation(p) is None]
    ignored = git_ignored(absent)
    return [p for p in absent if p not in ignored]


def unexplained_citations(text: str, exempt: dict) -> list[tuple[str, Path]]:
    """The citations in `text` that exist under no root and carry no reason.

    Factored out of `test_every_path_an_architecture_doc_cites_resolves_in_the
    _working_tree`, which now asks this, so a fixture can be put to the identical
    question the corpus is graded by — extractor, git-ignore allowance and
    exemption lookup all included. A control that reimplemented the rule could
    report on a rule the corpus is never checked against.
    """
    cited = cited_citations(text)
    absent = [pth for _s, pth, _l in cited if _resolved_or_none(pth) is None]
    ignorable = {str(p) for p in git_ignored(absent)}
    return [(span, pth) for span, pth, _l in cited
            if _resolved_or_none(pth) is None
            and str(pth) not in ignorable
            and span not in exempt]


#: Every top-level architecture doc, read the way the cadence reads it:
#: `ARCH.glob("*.md")`, the same glob `workers/sources/arch_review.py::doc_slugs`
#: uses to decide what is a review unit at all. The path half is parameterized
#: over this and not over `NEW_DOCS` (#2582): a citation is a citation wherever
#: it is written, and the citations in the docs outside `NEW_DOCS` were read by
#: no node at all.
PATH_DOC_SLUGS = [p.name for p in sorted(ARCH.glob("*.md"))]

#: Citations allowed not to be on disk, keyed by the doc that writes them and by
#: the span exactly as written, with the reason the sentence is honest despite the
#: missing file. Four kinds earn a place here, and the reason has to name which:
#:
#:   * `generated:` runtime state the box writes under one of the roots — absent
#:     in a fresh worktree, before the job that makes it has run, or in an
#:     untracked production directory like `agent-services/cert/`;
#:   * `historical:` the sentence is dated or says itself that the path is gone,
#:     moved or absent ("no `archived/` directory of any kind", a `git show
#:     <sha>^:` recovery, a file-name *pattern*), so it is a record, not a pointer;
#:   * `other-tree:` the path is in a checkout the extractor cannot see — the
#:     `qmd/` fork, an upstream package's own module layout, a different box —
#:     including the sub-path case, where the sentence names a directory
#:     (`agent-services/`) and lists its internals relative to it;
#:   * `stale:` the path moved or was retired *in this repo* and the sentence
#:     still points at the old spelling. This is the one kind that is rot: it is
#:     here because clearing it is a doc edit with its own investigation, not a
#:     one-line change, which is what the owed-check on #2582 exists to watch.
#:
#: What this list must never become is a place to park rot: it is a report with a
#: date, and `test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes`
#: refuses an entry no doc cites, so the only way to add one is to write the
#: sentence that needs it. The owed-check on #2582 rules on whether it shrinks.
PATH_CITATION_EXEMPTIONS: dict[str, dict[str, str]] = {
 'arch-review.md': {
  '.archive/':
   ('historical: the page quotes the `.gitignore` rule'
    '`/architecture/.archive/` and the directory as it was; this is'
    'the subject of `test_index_md_sends_a_reader_to_history_rather'
    '_than_the_absent_archive`'),
  'agent_mcp/memory_ops.py:12': (
      "historical: the line is the review log's own list of what had drifted, and the module "
      "it cites was retired in ed78a3a9 with eleven other tools — the drift is the record "
      "here, not a pointer to the module"
  ),
  'arch-review-conflicts/':
   ("generated: keep_conflict in workers/sources/arch_review.py copies the whole "
    "reviewed doc into this dir under the automod state root whenever live HEAD "
    "moves under a review — one file per unit per conflict, kept for a human to "
    "read — and that same writer prunes it back to MAX_KEPT_PER_UNIT files for the "
    "unit, oldest mtime first. Nothing outside that module removes them: the dir is "
    "outside the data root the groundskeeper retention rules cover, and the round "
    "that produced one is long gone before anyone reads it"),

  'pending-research/':
   ('generated: the vault staging directory the research worker'
    'fills while a sweep is in flight and empties when the note'
    'lands'),
 },
 'automod.md': {
  '.venvs/':
   ('generated: interpreter venvs the install scripts build, never'
    'committed, so no worktree has them'),
  'app/x.py:164':
   ("historical: the invented path of the section's worked example,"
    "the same shape as this file's own `app/paths.py:999999`"
    'control'),
  'dist/':
   ("other-tree: the qmd fork's build output, named as the"
    'directory the daemon serves; the fork sits at `~/lloyd/qmd`,'
    'which is gitignored and in no worktree'),
  'graphify-out/':
   ("generated: graphify's own output directory, written by a hand"
    'run or a cadence job and left unanchored on purpose'
    '(automod.md:2088)'),
  'scripts/a.py:224':
   ("historical: the 2026-11-11 review-log sweep of the doc's own"
    "backticked paths quotes the invented path §4.5's worked example"
    'writes, beside the admitted `app/x.py:164` (#4061); the dated'
    'bullet is the record of what that sweep measured, not a pointer'),
 },
 'autonomy-jobs.md': {
  '_archived/':
   ("historical: the vault task directory's archive subdirectory,"
    "which the page's point is that a non-recursive `glob` cannot"
    'see'),
  'agents/':
   ('generated: a scan target under the vault that exists only once'
    'a subagent profile has landed there'),
  'archived/':
   ("historical: the sentence's own claim is that no `archived/`"
    'directory exists under `~/obsidian/backlog/`, which is the'
    'finding being reported'),
  'memory/reflection/morning-briefing-latest.md':
   ('historical: the paragraph says plainly that this documented'
    'output exists nowhere and the job keeps no durable record'),
  'proposed/':
   ('generated: the staging directory the research-queue job'
    'creates when it has a candidate to propose'),
  'references/prefs.yaml':
   ('other-tree: a path inside the skill directory the sentence'
    'names, which the extractor roots only at the four box roots'),
  'scripts/groundskeeper/groundskeeper-survey.py': (
      "historical: the section is the survey's own description, now written in the past and "
      "naming 201901b4 (#1012, 2026-09-23) as the deletion; the page exists to explain why "
      "the survey was retired, so the script is its subject"
  ),
  'scripts/memory/batch-process-orphans.py': (
      "historical: both sentences that name it are dated 2026-09-19 narratives about the two "
      "queue consumers, and both now say 201901b4 deleted them (#1012, 2026-09-23)"
  ),
  'scripts/memory/process-groundskeeper-queue.py': (
      "historical: dated narrative, the same 201901b4 retirement as its sibling consumer and "
      "named in both paragraphs that cite it — the queue-writer history is the claim"
  ),
  'scripts/state.json':
   ('other-tree: a path inside the skill directory the sentence'
    "names; the job's own state lives under its runtime root"),
    '~/obsidian/memory/facts/': (
      "historical: the sentence exists to report that 15,299 queue rows name a vault prefix "
      "that is gone, and it names the layout that replaced it — "
      "~/lloyd-data/_pipeline/vault-derived/facts/, VAULT_FACTS_ROOT at app/paths.py:310 — so "
      "the dead prefix is quoted, not followed"
  ),
 },
 'autonomy.md': {
  '_archived/':
   ("historical: the vault task directory's archive subdirectory,"
    "which the page's point is that a non-recursive `glob` cannot"
    'see'),
  '~/obsidian/autonomy/NN-slug.md':
   ('historical: the file-name pattern the page defines for a task'
    'file, with `NN` a placeholder rather than a path'),
 },
 'background-runs.md': {
  'sessions-background/':
   ('generated: background-run transcripts under the runtime root,'
    'created by the first concurrent run and bounded by the'
    'retention sweep'),
   },
 'backlog.md': {
  '~/.openclaw/':
   ('historical: the sentence states that neither `~/.openclaw/`'
    'nor its database exists on this machine any more'),
  '~/.openclaw/data/backlog.db':
   ('historical: the predecessor store the page is describing as'
    'migrated away, not a live pointer'),
  '~/Development/clawdeck/':
   ('other-tree: a checkout on a different box that the page names'
    'as the predecessor project; it is not on this machine and'
    'never in a worktree'),
 },
 'data-home.md': {
  '.venvs/':
   ('generated: interpreter venvs the install scripts build, never'
    'committed, so no worktree has them'),
  'desktop/':
   ('generated: the desktop-lease directory under the runtime root,'
    'created the first time the desktop tool grants a lease'),
  'qmd/':
   ("other-tree: the qmd fork's checkout in the production tree,"
    'which `.gitignore:155` excludes, so no worktree contains it'),
 },
 'desktop.md': {
  'eval/desktop_grounding/':
   ("historical: the page's own finding is that the directory does"
    'not exist, which is why the section could not cite an outcome'),
  'tools/computer_use/':
   ('other-tree: a directory of the upstream hermes-agent project'
    'the row names, whose tree the extractor cannot see'),
  '~/lloyd-data/desktop/lease.json':
   ('generated: the lease file the desktop tool writes when it'
    'first grants one; the directory is not there before the'
    'feature runs'),
 },
 'djev.md': {
  'server/structured_server.py':
   ('other-tree: a file of the upstream djev-spark repository the'
    'same row names, not of this checkout'),
 },
 'editing-safeguards.md': {
  'app/inner_voice/heuristics.py': (
      "historical: the 2026-09-13 review-log entry reports a docstring that still named the "
      "deleted module and now names 4da219fa as the retirement; the finding's subject is the "
      "stale docstring, not the file"
  ),
 },
 'guard-coverage.md': {
  '.venvs/':
   ('generated: interpreter venvs the install scripts build, never'
    'committed, so no worktree has them'),
 },
 'harness.md': {
  'entrypoints/chat_utils.py:2000':
   ('other-tree: a module inside the upstream vLLM package whose'
    "line the page cites; that layout is not this repo's"),
 },
 'index.md': {
  '.archive/':
   ('historical: the page quotes the `.gitignore` rule'
    '`/architecture/.archive/` and the directory as it was; this is'
    'the subject of `test_index_md_sends_a_reader_to_history_rather'
    '_than_the_absent_archive`'),
  'architecture/.archive/':
   ("historical: the archive rule #2582 corrected in this page's"
    'own preamble: the name is a `.gitignore` pattern and the'
    'directory is absent'),
 },
 'infrastructure.md': {
  'agent-services/autonomy.service': (
      "historical: the sentence states the deletion itself — `511807a8` (#1110, 2026-09-24) — "
      "so it is a record of a unit the tree no longer has. There is no other spelling to "
      "correct it to: agent-services/systemd/ holds twenty tracked units and none of them is "
      "this one, which is why #2795 re-kindled the entry instead of re-pointing it as the "
      "item prescribed"
  ),
  'agent-services/cert/':
   ('generated: TLS material `scripts/gen-cert.sh` writes into the'
    "production tree; a worktree has no copy of the machine's"
    'secrets'),
  'bin/start-livekit-server.sh':
   ('other-tree: a sub-path of `agent-services/`, the directory the'
    'section is about, so the real file is `agent-services/bin/...`'),
  'bin/start-obsidian-sync.sh':
   ('other-tree: a sub-path of `agent-services/`, the directory the'
    'section is about, so the real file is `agent-services/bin/...`'),
  'bin/start-qwen3-tts.sh':
   ('other-tree: a sub-path of `agent-services/`, the directory the'
    'section is about, so the real file is `agent-services/bin/...`'),
  'bin/start-qwen3-tts-omni.sh':
   ('other-tree: a sub-path of `agent-services/`, the directory the'
    'section is about, so the real file is `agent-services/bin/...`'
    '; #2697 added the row for the omni TTS'),
  'bin/start-qwen38-flash-next.sh':
   ('other-tree: a sub-path of `agent-services/`, the directory the'
    'section is about, so the real file is `agent-services/bin/...`'),
  'bin/start-secondary.sh':
   ('other-tree: a sub-path of `agent-services/`, the directory the'
    'section is about, so the real file is `agent-services/bin/...`'),
  'conf.d/':
   ('other-tree: a sub-path of `agent-services/`, whose supervisor'
    'drop-in directory the sentence is describing'),
  'conf/livekit.yaml':
   ('other-tree: a sub-path of `agent-services/`, so the file the'
    'row means is `agent-services/conf/livekit.yaml`'),
  'scripts/qmd-watcher.sh':
   ('other-tree: a sub-path of `agent-services/`, so the file is'
    '`agent-services/scripts/qmd-watcher.sh`'),
  'starlette/middleware/cors.py:91':
   ('other-tree: a module of the starlette distribution installed in this'
    'interpreter\'s site-packages, which no citation root covers; the line'
    'is the middleware\'s inline preflight test, and'
    '`tests/test_api_client_gating.py` resolves the spelling this page and'
    'the gate comment cite'),
 },
 'knowledge-graph.md': {
  'facts-rebuild/':
   ('generated: the staging directory a fact-store rebuild writes'
    'before it swaps the new store in, and is removed after'),
  'vLLM/vLLM-state.md':
   ('historical: a vault note the rebuild collapsed into another'
    'entity; the collision count carried beside it is a dated'
    'figure'),
 },
 'memory.md': {
  'agent_mcp/memory_ops.py': (
      "historical: the paragraph is the dated `Then (2026-09-09 to 2026-09-23)` step of the "
      "consolidation narrative and now names ed78a3a9 as the retirement, so the four verbs "
      "are the subject of a history rather than a live surface"
  ),
 },
 'mission-control.md': {
  'agent-services/cert/':
   ('generated: TLS material `scripts/gen-cert.sh` writes into the'
    "production tree; a worktree has no copy of the machine's"
    'secrets'),
 },
 'qmd.md': {
  '$LLOYD_DATA/_pipeline/reflection/qmd-stray-keep-list.json':
   ('generated: the keep-list the qmd stray sweep writes under the'
    'runtime root when it next runs'),
  '$LLOYD_DATA/_pipeline/reflection/qmd-stray-release-list.json':
   ('generated: the optional hand-written release list beside the'
    'keep-list; `read_release_list` reads an absent file as no'
    'additional entries by design, and the seed that is always in'
    'force lives in the `RELEASED_STRAYS` constant, so the file'
    'exists only once a person writes a ruling into it'),
  'dist/':
   ("other-tree: the qmd fork's build output, named as the"
    'directory the daemon serves; the fork sits at `~/lloyd/qmd`,'
    'which is gitignored and in no worktree'),
  'dist/cli/qmd.js':
   ("other-tree: the qmd fork's built entry point, named in the"
    'same sentence as the fork at `~/lloyd/qmd`'),
  'src/':
   ("other-tree: the qmd fork's TypeScript sources, named in the"
    'same sentence as the fork at `~/lloyd/qmd`'),
  'src/llm.ts':
   ("other-tree: the qmd fork's model resolver, named in the same"
    'sentence as the fork at `~/lloyd/qmd`'),
  'src/mcp/server.ts':
   ("other-tree: the qmd fork's REST layer, named in the same"
    'sentence as the fork at `~/lloyd/qmd`'),
  'src/store.ts':
   ("other-tree: the qmd fork's indexing layer, named in the same"
    'sentence as the fork at `~/lloyd/qmd`'),
  'src/vecindex.ts':
   ("other-tree: the qmd fork's vector index, named in the same"
    'sentence as the fork at `~/lloyd/qmd`'),
 },
 'research-pipeline.md': {
  'pending-research/domain-research/':
   ('generated: the vault staging directory the research worker'
    'fills while a domain sweep is in flight, empty between runs'),
   },
 'retrieval.md': {
  'architecture/recall-research-2026-09-24.md':
   ("historical: deleted in 4a6cdd54; index.md's Retired section"
    'reads it back with `git show`, which is what the citation'
    'means'),
 },
 'skills.md': {
  '.archived/':
   ('generated: the quarantine directory a skill is renamed into,'
    'present only while a skill is actually parked there'),
  'arxiv/scripts/':
   ('other-tree: a supporting path inside a skill directory under'
    'the vault, which the sentence names rather than spells out'),
  'autolink/autolink.py':
   ('other-tree: a supporting path inside a skill directory under'
    'the vault, which the sentence names rather than spells out'),
  'github-pr-workflow/references/':
   ('other-tree: a supporting path inside a skill directory under'
    'the vault, which the sentence names rather than spells out'),
  '~/.npm-global/lib/node_modules/openclaw/skills/':
   ("historical: the retired openclaw install's skill root, which"
    'the page lists as a location the migration left'),
  '~/.openclaw/skills/':
   ("historical: the retired openclaw install's skill root, listed"
    'as a location the migration away from it left behind'),
  '~/lloyd/skills/':
   ('historical: the pre-migration skills root; the library moved'
    'to `~/obsidian/skills/`, which is why the row lists it as a'
    'stale location'),
 },
 'subliminal.md': {
  'agent_mcp/subliminal.py': (
      "historical: the changelog line says itself that the module was deleted the same day "
      "and now names f5789b71; a deleted file is the event being recorded, so no sentence "
      "about it can resolve"
  ),
  'architecture/recall-research-2026-09-24.md':
   ("historical: deleted in 4a6cdd54; index.md's Retired section"
    'reads it back with `git show`, which is what the citation'
    'means'),
  'sessions-background/':
   ('generated: background-run transcripts under the runtime root,'
    'created by the first concurrent run and bounded by the'
    'retention sweep'),
  'vault-derived/sessions-background/':
   ('generated: a directory of the nightly derived index under the'
    'vault, rebuilt by the consolidation job and absent before its'
    'first run'),
  'vault-derived/sessions/':
   ('generated: a directory of the nightly derived index under the'
    'vault, rebuilt by the consolidation job and absent before its'
    'first run'),
  '~/lloyd/agent_mcp/subliminal.py': (
      "historical: the same f5789b71 retirement as the bare spelling, in the table row that "
      "opens **Removed 2026-09-03** — the row exists to say the module is gone"
  ),
  '~/lloyd/skills/':
   ('historical: the pre-migration skills root; the library moved'
    'to `~/obsidian/skills/`, which is why the row lists it as a'
    'stale location'),
 },
 'testing.md': {
  '.venvs/':
   ('generated: interpreter venvs the install scripts build, never'
    'committed, so no worktree has them'),
  'agent-services/cert/':
   ('generated: TLS material `scripts/gen-cert.sh` writes into the'
    "production tree; a worktree has no copy of the machine's"
    'secrets'),
  'qmd/':
   ("other-tree: the qmd fork's checkout in the production tree,"
    'which `.gitignore:155` excludes, so no worktree contains it'),
 },
 'tools.md': {
  'graphify-out/':
   ("generated: graphify's own output directory, written by a hand"
    'run or a cadence job and left unanchored on purpose'
    '(automod.md:2088)'),
 },
 'vllm.md': {
  '.archive/':
   ('historical: the page quotes the `.gitignore` rule'
    '`/architecture/.archive/` and the directory as it was; this is'
    'the subject of `test_index_md_sends_a_reader_to_history_rather'
    '_than_the_absent_archive`'),
  'v1/core/kv_cache_utils.py':
   ('other-tree: a module inside the upstream vLLM package the'
    'paragraph is describing, not a path in this repository'),
  'v1/core/kv_cache_planning.py': (
      "other-tree: the same upstream vLLM module layout as the entry above, in the "
      "newer spelling — vLLM moved `_warn_if_unannotated_eagle_mamba` out of "
      "`kv_cache_utils.py` into `kv_cache_planning.py` between the build the conf "
      "pins and the `-main` revert target, and both files live under the primary "
      "venv's site-packages, a checkout the extractor cannot see"
  ),
  '~/.config/systemd/user/nvidia-power-limit.service':
   ('generated: the installed copy of `agent-'
    'services/systemd/nvidia-power-limit.service`, which the'
    'install step links into the user unit directory when it runs'),
 },
 'voice.md': {
  'agent-services/services/tts/qwen3-tts/':
   ('generated: an untracked service checkout in the production'
    'tree, so a worktree has never contained it'),
  'api/backends/optimized_backend.py':
   ('other-tree: a module of the upstream vllm-omni project the'
    'paragraph names, whose tree the extractor cannot see'),
  'bin/':
   ('other-tree: a sub-path of `agent-services/`, the directory the'
    'section enumerates'),
  'listen/decide/':
   ('other-tree: a sub-path of the voice service directory the'
    'section enumerates, not of the repository root'),
  'models/':
   ('other-tree: a sub-path of the voice service directory the'
    'section enumerates, holding downloaded weights that are never'
    'committed'),
  'qwen3-tts/models/':
   ('other-tree: a sub-path of the untracked qwen3-tts service'
    'checkout, holding downloaded weights that are never committed'),
  'resemblyzer/audio.py':
   ('other-tree: a module of the upstream resemblyzer package the'
    'sentence names, whose tree the extractor cannot see'),
  'scripts/ww_replay.py':
   ('other-tree: a sub-path of `agent-services/`, so the file meant'
    'is `agent-services/scripts/ww_replay.py`'),
  'stop/':
   ('other-tree: a sub-path of the voice service directory the'
    'section enumerates'),
  'voice/addressee.py':
   ('other-tree: a sub-path of `agent-services/`, so the file meant'
    'is `agent-services/voice/addressee.py`'),
  'voice/thinking.py':
   ('other-tree: a sub-path of `agent-services/`, so the file meant'
    'is `agent-services/voice/thinking.py`'),
  'voice/timeline.py':
   ('other-tree: a sub-path of `agent-services/`, so the file meant'
    'is `agent-services/voice/timeline.py`'),
  'voice/wake.py':
   ('other-tree: a sub-path of `agent-services/`, so the file meant'
    'is `agent-services/voice/wake.py`'),
  'voice_library/profiles/dave_cullen/':
   ('generated: a cloned voice profile produced by a sample run, so'
    'it exists only on a box where that profile was built'),
  '~/.lloyd/':
   ('historical: the home dot-directory the wake-miss corpus lived'
    'in before #1444 moved it to the data root, and the 2026-10-24'
    'review line lifts it only to say the corpus is NOT there — the'
    'same line names the live spelling `~/lloyd-data/ww_diag`, which'
    'resolves on this box — so the citation is the record of a move,'
    'and the dot-directory itself is gone from the account home'),
  '~/Projects/lloyd-services/':
   ("other-tree: a checkout on the machine this page's history"
    'describes, not on this box and never in a worktree'),
 },
 'workers-jobs.md': {
  'distill/':
   ("historical: the sentence's finding is that the staging"
    'directory does not exist, from a layout the job no longer uses'),
  'pending-research/':
   ('generated: the vault staging directory the research worker'
    'fills while a sweep is in flight and empties when the note'
    'lands'),
  'pending-research/domain-research/':
   ('generated: the vault staging directory the research worker'
    'fills while a domain sweep is in flight, empty between runs'),
  # Keyed to the span the page writes in backticks, character for character and
  # including the filename — NOT to `~/lloyd-data/secrets/`. The sweep's lookup is
  # `span not in exempt` (`unexplained_citations`), so a container key excuses
  # nothing the page cites, and the `generated:` class rail below
  # `test_the_generated_class_rail_...` then refuses it as excusing no citation at
  # all. `test_the_credential_registry_exemption_is_keyed_to_its_own_citation`
  # drives both spellings through the real sweep.
  '~/lloyd-data/secrets/credentials.json':
   ('generated: the credential registry `store_path()` builds from'
    "`STORE_TEMPLATE` in `app/harness/credential_store.py`, which"
    'creates the directory when the first secret is enrolled. `ls -d'
    '~/lloyd-data/secrets` reported `No such file or directory` on'
    '2026-11-27, so the deny-list entry `#3846` added to'
    '`PROTECTED_READ_ROOTS` points at a store this box has not written'
    'yet. Delete this entry the day the file appears — an entry beside a'
    'citation that resolves excuses nothing (#4182)'),
 },
 'workers.md': {
  'pending-research/':
   ('generated: the vault staging directory the research worker'
    'fills while a sweep is in flight and empties when the note'
    'lands'),
 },
}

#: Upper bound on the `stale:` population of PATH_CITATION_EXEMPTIONS — the rot kind: a
#: sentence in an architecture page still pointing at a path this repo already retired.
#:
#: #2795, 2026-10-16. The widening that put this list on the corpus (`afb27381`) arrived
#: with 105 entries, thirteen of them stale, and a week of nightly runs cleared NONE of
#: them: nothing owned them. The scale rail in
#: `test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes` cannot own
#: them — at 109 entries against 2,049 citations it engages only past 512, so an added
#: entry has cost nothing since the week that rail was written, which is the rail's own
#: warning coming true: the list said it existed to be cleared, and clearing was optional.
#: This constant is the bound that engages.
#:
#: ZERO, because #2795 cleared all thirteen. Three sentences were corrected until the
#: citation itself resolves and their entries went away with them: the delivery gate the
#: page called `workers/handlers/ambient.py`, a spelling with no commit in this repo's
#: history, is now `app/prefetch.py`, the file #2598 moved that decision into; the research
#: checklist's dead path became the retirement itself (vault commit `d488e0a8`), leaving the
#: archive the next sentence already cites; and the deleted task file
#: `85-secondary-routing-eval.md` became the skill that outlived it, under the vault's
#: skills directory. The other ten were dated narrative about something retired, and are
#: re-kindled `historical:` — with the retirement named in the SENTENCE (`ed78a3a9`,
#: `f5789b71`, `4da219fa`, `201901b4`, and `511807a8` for the systemd unit), not only in
#: the reason, which is what turns `historical:` from a word an entry chose for itself into
#: a claim a reader can check. `agent-services/autonomy.service` is one of those ten and
#: NOT a correction: the item prescribed re-pointing it at the same name under
#: `agent-services/systemd/`, which is absent too — twenty tracked units there, none of them
#: this one, because `511807a8` (#1110) deleted the unit outright rather than moving it,
#: autonomy having run under supervisord all along.
#:
#: LOWER IT IN THE SAME COMMIT as each further clear, so the ratchet records the shrink. It
#: bounds the rot kind only, deliberately not the whole list: between `afb27381` and the
#: `917f669b` reading below the list grew by five entries and every one of them is
#: `generated:` about a file that exists, so a bound on the whole list would have reddened
#: honest reporting and taught the next reader to distrust it. At zero, one new rot
#: exemption fails the suite by itself.
#: It has stayed there, and the residue #2795 left open was ruled on 2026-10-18 at
#: `917f669b`, not left as a question. Re-measured 2026-10-25, after #3297 added one
#: `generated:` entry for the quarantine directory `data-home.md` has always cited
#: (the span was spelled on an invented root, so the sweep could not see it until the
#: re-spelling made it a citation), on top of the #3255 entry that records the
#: retirement `voice.md` states in its own sentence (`~/.lloyd/`, the home
#: dot-directory the wake-miss corpus left in #1444): 109
#: exemptions across 29 docs —
#: other-tree 43, generated 34, historical 32 — and NONE of them is `stale:`; and `git log
#: -L` on the line below names `24228136` and nobody since, so the bound has not moved in
#: the 93 commits landed since it was cut. No run count is quoted here because the ledger
#: cannot produce one: a `promotions.jsonl` gate row has no field marking a full-suite run.
#: Re-measured 2026-11-11, the day the list gained its one entry since #3297: the span is
#: the invented path `automod.md`'s own review-log sweep quotes — §4.5's worked-example
#: placeholder, admitted for the same reason `app/x.py:164` is (#4061) — and the list is
#: now 110 exemptions across 29 docs — other-tree 43, generated 34, historical 33 — with
#: NONE of them `stale:`. #4058 moved no count here and is worth the sentence anyway: it
#: rewrote the `generated:` reason on `arch-review-conflicts/`, which had the arch-review
#: keepers as the gate's per-round reports "swept with the round" — nothing of the sort,
#: `keep_conflict` writes them by unit and prunes them itself — and the page now names the
#: other keeper, the `arch-review-rejected` dir, by its constant rather than by a new
#: path-shaped citation, so a store the size rail counts gained no debt row.
#: Re-measured 2026-11-16, the day the list lost an entry rather than gaining one.
#: #4182 deleted the whole `ambient-context-injection.md` key, which held a single
#: span — `~/lloyd-data/next-session-notes.json`, admitted `generated:` by `05abd9b3`
#: on the ground that `app/next_session_notes.py` writes the store only on its first
#: note. The store has been here since 2026-10-17, 31 bytes and `"notes": []`, so the
#: page's citation resolves on the very note-less box its reason says shows only the
#: `.lock`, and an entry beside a citation that resolves excuses nothing — it only
#: keeps the sweep from seeing that the reason died. No node ever asked whether an
#: exempted span still fails to resolve; #4182's own node now asks it, for that span.
#: The list is 109 exemptions across 28 docs — other-tree 43, generated 33,
#: historical 33 — and NONE of them is `stale:`.
#: Re-measured 2026-11-21, the day the list gained an entry again for the reason the
#: list exists to carry, not the reason it exists to refuse. `e735dbd5` corrected
#: `vllm.md`'s unannotated-draft-group bullet against the venv the conf pins, and the
#: correction was true in both of its halves: `_warn_if_unannotated_eagle_mamba` is
#: defined in `kv_cache_planning.py` there and in `kv_cache_utils.py` in the `-main`
#: revert target. But the sentence now names TWO upstream modules and the `vllm.md`
#: key excused only the older one, so the sweep reported the newer spelling as an
#: invented path and `…[vllm.md]` went red on a page that had just been made more
#: accurate. That is the `other-tree:` kind working as designed — an upstream
#: package's own module layout, under a venv the extractor cannot see and a round's
#: worktree never carries — so the fix is the entry beside its sibling, not a
#: re-spelling of a sentence `git grep` will find wrong the next time a rebuild moves
#: the function again. The list is 110 exemptions across 28 docs — other-tree 44,
#: generated 33, historical 33 — and NONE of them is `stale:`.
#: Re-measured 2026-11-24, the day #4335 deleted three `generated:` entries for the reason
#: this list exists to refuse rather than the reason it exists to carry: the path each one
#: excuses now EXISTS, so each reason is dead text. The spans are
#: `~/.local/state/lloyd-automod/landed_outcomes.jsonl` and `~/lloyd-data/supply-chain/observed/`
#: in `autonomy-jobs.md`, and `$LLOYD_DATA/quarantine/tree-strays/` in `data-home.md`. Two
#: rested on a job having run zero times — #97 appends that JSONL row and #99's scan creates
#: that observed tree — and the third on a directory `quarantine` names no part of; measured
#: on 2026-11-24 the row file is 343,620 bytes over 38 lines (last written 2026-11-23), the
#: observed tree holds 8 site directories, and `quarantine/tree-strays` holds 2 entries, so
#: all three spans resolve and an exemption that excuses nothing only stops the sweep
#: noticing its reason died. The three doc sentences stayed — a job card states where its
#: outputs go, and the sweep's verdict on a citation is `resolve_citation`, not the list — so
#: the entries were deleted and the citations were not. The sizes above are measurements with
#: a date, not properties, and this paragraph's whole rule is that the date is what makes a
#: stale claim checkable: the journal is appended by #2572's daily record, so its byte count
#: moves on its own, and 304,850 — the figure #4335's triage read on 2026-11-19 — sat in this
#: paragraph under today's date until the re-measure above replaced it. retire_when: any later
#: reader who needs the size runs the command rather than copying the number, and the command
#: is `wc -l -c` plus `date -r` on the journal and `ls -1` / `ls -A | wc -l` on the two
#: directories, where `$LLOYD_DATA` is `app.paths.DATA_ROOT` — the production root, named off
#: the passwd entry, even when the reader sits in a round's worktree.
#: `test_no_generated_exemption_outlives_the_appearance_of_its_path` is the bounded
#: generalization of #4182's single-span node: it asks "does this still fail to resolve?" of
#: every remaining `generated:` entry, so the next exemption whose path appears is caught by a
#: node instead of by a survey. The list is 107 exemptions across 28 docs — other-tree 44,
#: generated 30, historical 33 — and NONE of them is `stale:`.
#: Re-measured 2026-11-27, the day the list gained its second `generated:` entry since
#: #3297. The span is the credential registry `~/lloyd-data/secrets/credentials.json`,
#: which `workers-jobs.md` names as one of the five `PROTECTED_READ_ROOTS` entries #3846
#: added; `store_path()` in `app/harness/credential_store.py` builds it from
#: `STORE_TEMPLATE` and makes the directory only when the first secret is enrolled, and
#: `ls -d ~/lloyd-data/secrets` reported `No such file or directory` on 2026-11-27. The
#: list is 108 exemptions across 28 docs — other-tree 44, generated 31, historical 33 —
#: and NONE of them is `stale:`. What that entry had to get right, and what the round
#: that first proposed it got wrong: the key is the span the page cites, not
#: `~/lloyd-data/secrets/`. `unexplained_citations` grants a pass with `span not in
#: exempt`, so a parent-directory key excuses no citation on the page and leaves the
#: sweep red anyway, while the `generated:` class rail above refuses such an entry as
#: excusing a citation the doc does not make. One red node became two.
#: The ruling, from that owed-check: `stale` STAYS an admitted kind, and this ceiling — not
#: the kind list — is the rail. Deleting the kind was refused for a reason worth keeping
#: beside the number, because it is the rail's own text: the failure message of
#: `test_the_stale_population_is_at_or_under_its_bound_and_names_every_offender` tells a
#: cleared-entry reader to re-kind the entry `historical:` where the sentence is dated
#: narrative about the retirement, so a kind list that no longer admitted `stale` would be
#: instructing a re-labelling that the kind gate — `assert kind in ("generated",
#: "historical", "other-tree", "stale")` in
#: `test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes` — then refuses
#: as a fifth kind nobody reviewed. The clear would have become a re-kind, which is the
#: parking lot this list exists to keep shut. The node reading this ruling out of these
#: bytes, and checking its figures against the list the AST sees, is
#: `test_the_ceiling_s_ruling_is_recorded_in_its_own_comment`.
STALE_EXEMPTION_CEILING = 0  # 13 at `ef7ec109` (measured 2026-10-15) -> 0 on 2026-10-16, #2795



def _resolved_or_none(path: Path) -> Path | None:
    return resolve_citation(path)


@pytest.mark.parametrize("slug", PATH_DOC_SLUGS)
def test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree(slug):
    """Clause 1 (#2582): the path check reads the corpus, not a named few.

    Existence is asked of every root the box has (`citation_roots`), because the
    corpus cites the vault, the data root and the account home as plainly as it
    cites the checkout — see the header. A citation still absent everywhere is
    legitimate only if `PATH_CITATION_EXEMPTIONS` carries the doc's reason for
    it, and a line anchor is checked against the file the citation actually
    resolved to, not against the checkout's guess at it.
    """
    text = _text(slug)
    cited = cited_citations(text)
    assert cited, f"{slug} cites no path at all — the doc has stopped being checkable"
    exempt = PATH_CITATION_EXEMPTIONS.get(slug, {})
    resolved = []
    for _span, path, line in cited:
        hit = _resolved_or_none(path)
        if hit is None:
            continue
        resolved.append(hit)
        if line is not None:
            n_lines = len(hit.read_text(encoding="utf-8", errors="replace").splitlines())
            assert n_lines >= line, (
                f"{slug} cites {hit}:{line}, but that file has {n_lines} lines — a "
                "line anchor past the end is a pointer to nothing")
    assert resolved, (
        f"{slug} cites {len(cited)} paths and not one of them exists under any root "
        "the box has — a doc whose every citation is exempt has stopped being "
        "checkable, which is the failure the exemption list exists to be unable to hide")
    # One batched git-ignore call for the whole doc, inside the helper the
    # fixture-level node is put to as well: the corpus and the synthetic line are
    # graded by literally the same call.
    missing = sorted({span for span, _path in unexplained_citations(text, exempt)})
    assert not missing, (
        f"{slug} cites paths that exist under none of the "
        f"{len(CITATION_ROOTS)} roots, are not git-ignored, and carry no exemption "
        f"reason: {missing}")


#: The words `subliminal.md` uses for the #1490 Skill2Query cache being absent.
#: Matched inside a whitespace-collapsed bullet rather than a physical line,
#: because the sentence is hard-wrapped and the phrase straddles a wrap in the
#: fixed spelling.
_NEVER_GENERATED_CACHE = "has never been generated"

#: A cache file that cannot exist by construction. The control cites the same
#: directory the real cache would live in — so it proves the reader reaches the
#: data root and asks it for a file — but is not the real filename, because a
#: control naming `skill-pseudo-queries.json` would go satisfiable the day the
#: arm is switched on and that generator run, which is a box state, not a
#: property of this check.
_NEVER_WRITTEN_CONTROL = "~/lloyd-data/_pipeline/skill-pseudo-queries-zzz-control.json"


def _pseudo_query_cache_claim(text: str) -> str:
    """The one bullet of a doc that says the #1490 cache has never been generated,
    with its soft wraps collapsed to single spaces.

    The unit is a list item, not a blank-line block: this doc's `Prefetch
    workers` bullets run consecutively with no blank between them, so a block
    would span the `Source:` bullet as well and the node below would be grading a
    sentence it never named. Exactly one unit may carry the phrase, for the reason
    #2606 demands one `Re-measured` paragraph: two would mean the extractor is
    grading a claim nobody decided to grade.
    """
    units = [re.sub(r"\s+", " ", u).strip()
             for u in re.split(r"\n\s*\n|\n(?=- )", text)]
    hits = [u for u in units if _NEVER_GENERATED_CACHE in u]
    assert len(hits) == 1, (
        f"{len(hits)} bullets carry {_NEVER_GENERATED_CACHE!r}; the node below "
        "grades one, so a second is a claim nothing reads")
    return hits[0]


def test_the_absent_pseudo_query_cache_is_cited_by_what_defines_it():
    """#3083: a sentence may report a runtime file absent; it may not do it with a
    citation nobody can follow.

    `subliminal.md` said the #1490 Skill2Query cache has never been generated and
    named it `~/lloyd-data/_pipeline/skill-pseudo-queries.json`. Both halves were
    true — `scripts/skill_pseudo_queries.py` writes that file offline and
    `agent_mcp/skills.py::pseudo_query_settings` only reads it when
    `skills.pseudo_queries.enabled` is `True` — and the second was still a
    pointer to nothing: a box where the arm has never run holds no such file
    under any of the four roots, which is precisely what the node above reports.

    The fix is the sentence, not an exemption entry. `STALE_EXEMPTION_CEILING`'s
    comment is the precedent — entries were cleared by correcting the sentence
    until the citation resolves — and an exemption would be a worse trade here
    than most: it would excuse the path for as long as the arm stays off and
    outlive its reason the moment the file is written, since the anti-growth rail
    only refuses an entry no doc cites, never one that stopped being needed. So
    the sentence now names the constant that decides the location,
    `SKILL_PSEUDO_QUERIES_PATH` at `app/paths.py:227`, which holds whether or not
    the cache exists.

    Graded three ways: every citation in that claim resolves; no exemption
    anywhere in the list excuses a `skill-pseudo-queries` spelling, so the green
    cannot be bought with debt; and the reader is shown to catch an unresolvable
    citation of this exact shape, so the first assertion is a check and not a
    pattern over an empty set.
    """
    claim = _pseudo_query_cache_claim(_text("subliminal.md"))
    cited = cited_citations(claim)
    assert cited, (
        "the cache claim cites no path at all — the sentence stopped being "
        "checkable, so asserting it has no broken citation proves nothing")
    unresolved = [span for span, path, _line in cited
                  if _resolved_or_none(path) is None]
    assert unresolved == [], (
        f"the claim's citations resolve under none of the {len(CITATION_ROOTS)} "
        f"roots: {unresolved} — name the constant that defines the location "
        "instead of the runtime file the arm has not written")

    excused = [f"{slug}: {span}" for slug, entries in PATH_CITATION_EXEMPTIONS.items()
               for span in entries if "skill-pseudo-queries" in span]
    assert excused == [], (
        f"the absent cache was exempted rather than re-pointed: {excused} — an "
        "exemption here is an excuse that outlives the arm being off")

    control = f"the cache `{_NEVER_WRITTEN_CONTROL}` {_NEVER_GENERATED_CACHE}"
    caught = [span for span, path, _line in cited_citations(control)
              if _resolved_or_none(path) is None]
    assert caught == [_NEVER_WRITTEN_CONTROL], (
        f"the reader caught {caught} in a citation of the pre-fix shape, so the "
        "assertion above would pass on a doc that cites nothing")


def test_an_invented_dollar_root_is_reported_where_the_named_root_is_not():
    """The silent half of #3297, in one pair of lines.

    Two fixtures, one span apart: a root the extractor was never taught
    (`$DATA_ROOT/`) must be reported by the same call the corpus sweep makes, and
    the root it was taught (`$LLOYD_DATA/`) must not be. Both halves are needed.
    Asked only of the bad line, a guard could pass by parsing nothing at all —
    `$DATA_ROOT/safety/x.jsonl` matched no citation rule before this and so was
    never reported, which is how six live citations went unseen while the file
    stayed green. The good line being *extracted* is what makes that impossible
    here: `_CITATION` and `cited_citations` produce it, and the report the node
    reads out of the failure is that function's own output, not a copy.
    """
    bad = "The journal lands in `$DATA_ROOT/safety/x.jsonl` on every denial."
    good = "The journal lands in `$LLOYD_DATA/safety/denials.jsonl` on every denial."

    bad_cited = cited_citations(bad)
    good_cited = cited_citations(good)
    assert [s for s, _p, _l in bad_cited] == ["$DATA_ROOT/safety/x.jsonl"], \
        f"the invented root was not extracted at all: {bad_cited}"
    assert [s for s, _p, _l in good_cited] == ["$LLOYD_DATA/safety/denials.jsonl"], \
        f"the named root was not extracted either: {good_cited}"

    caught = unexplained_citations(bad, {})
    assert [s for s, _p in caught] == ["$DATA_ROOT/safety/x.jsonl"], (
        f"an invented root prefix passed the sweep unseen: {caught}")
    # The good half asks whether a file on this box exists, so say which half
    # failed when the box, not the guard, is the problem: without this a deleted
    # data-root file would redden the assertion below, whose message blames the
    # guard for keying on `$`.
    assert _resolved_or_none(good_cited[0][1]) is not None, (
        f"precondition, not a verdict: `{good_cited[0][0]}` names a file the data "
        "root no longer holds, so this pair cannot say anything about the guard")
    assert unexplained_citations(good, {}) == [], (
        "the real root the extractor resolves was reported as invented — the guard "
        "is keying on `$` and not on whether the root is one it can answer for")

    # And the reported path is the one nobody can answer for: the variable name
    # survives into it, so no root on the box can hold it. That is what turns the
    # bare spelling loud and now, the same, the `$` spelling.
    assert "$DATA_ROOT" in str(caught[0][1]), str(caught[0][1])


def test_a_dollar_name_is_only_an_invented_root_when_no_doc_assigns_it():
    """The allowance that keeps clause 5 quiet, and its edge.

    `$FH/.local/state/lloyd-djev/shadow.jsonl` (architecture/djev.md:1434 and
    :1736) is a directory the snippet three lines above creates — `FH=$(mktemp
    -d)` at :1432 — so it is not a claim about a root on this machine at all, and
    the two live spans must go on being skipped. A name nothing assigns is a
    different matter: it is the same invention under a different spelling, and
    reported. `$HOME/` is in neither camp: it is a root the extractor answers for
    (the account home, same as `~/`), which is why `automod.md:3115`,
    `djev.md:1421` and `skills.md:425` are untouched.
    """
    assigned = ("FH=$(mktemp -d); HOME=$FH\n"
                "touch `$FH/.local/state/lloyd-djev/shadow.jsonl`\n")
    assert _doc_local_vars(assigned) == {"FH"}
    assert cited_citations(assigned) == [], "a snippet's own temp directory was cited"
    assert unexplained_citations(assigned, {}) == []

    unassigned = "touch `$FH/.local/state/lloyd-djev/shadow.jsonl`\n"
    assert _doc_local_vars(unassigned) == set()
    assert [s for s, _p in unexplained_citations(unassigned, {})] == \
        ["$FH/.local/state/lloyd-djev/shadow.jsonl"], \
        "a dollar root no doc assigns is still invisible to the sweep"

    home = "`$HOME/.local/state/lloyd-djev/shadow.jsonl` and `$HOME/obsidian`\n"
    assert [s for s, _p in unexplained_citations(home, {})] == [], \
        "the account home was reported as an invented root"

    # Corpus leg, measured from the docs rather than from this node's own fakes, so
    # clause 5's five spans are pinned where they are written. Each is a different
    # reason to be left alone, and the node says which: `djev.md:1421`'s span IS a
    # citation, on the account home, and the file is real; `automod.md:3115`'s
    # `$HOME/obsidian` and `skills.md:425`'s `$HOME/…` are not citations at all —
    # one path segment, and a literal ellipsis — so the grammar never claims them;
    # `workers.md:988`'s `AUTONOMY_RUNS_DIR/**/run_*.md` is a glob, which the
    # grammar has always refused. None of the five is newly reported, and none of
    # them needed an exemption entry to stay green.
    untouched = ("automod.md", "djev.md", "skills.md", "workers.md")
    for slug in untouched:
        assert unexplained_citations(_text(slug),
                                     PATH_CITATION_EXEMPTIONS.get(slug, {})) == [], (
            f"{slug} gained an unexplained citation from the widened grammar")
    djev = {s: str(p) for s, p, _l in cited_citations(_text("djev.md"))}
    assert "$HOME/.local/state/lloyd-djev/shadow.jsonl" in djev
    # Where the span points, not whether the file is there: this store is 300 MB
    # of live djev traffic, and a node that asked for its existence would redden
    # on a cleared cache while blaming the guard for keying on `$`.
    assert djev["$HOME/.local/state/lloyd-djev/shadow.jsonl"] == \
        str(ACCOUNT_HOME / ".local/state/lloyd-djev/shadow.jsonl"), \
        "the $HOME span stopped resolving to the account home"
    fh_spans = [s for s in djev if s.startswith("$FH/")]
    assert fh_spans == [], f"djev.md assigns FH itself, so nothing cites it: {fh_spans}"
    for slug, prose_span in (("automod.md", "$HOME/obsidian"),
                             ("skills.md", "$HOME/…"),
                             ("workers.md", "AUTONOMY_RUNS_DIR/**/run_*.md")):
        assert prose_span not in {s for s, _p, _l in cited_citations(_text(slug))}, (
            f"{slug}'s `{prose_span}` is now claimed as a citation — one of the "
            "grammar's refusals (single segment, non-ASCII, glob) came off")


def test_the_quarantine_citation_needs_no_exemption_and_has_none():
    """The reverse of what this node pinned until #4335, because the box moved.

    It used to require a dated `generated:` entry for `$LLOYD_DATA/quarantine/tree-strays/`
    and a corpus-wide count of one, on the premise (its own words, dated 2026-10-25)
    that the directory was "created the first time a stray is actually moved, so it is
    legitimately absent today". That measurement stopped being true: `ls -ld` on 2026-11-24
    shows `/home/alansrobotlab/lloyd-data/quarantine/tree-strays` holding 2 entries, and the
    sweep's own instrument finds it there — `_resolved_or_none` asks every root the box has, which
    is why the ruling below is stated as "the sweep explains this citation with no exemption
    offered" rather than as "`resolve_citation` resolves it": inside a test session that answers
    `None`, because `ENV_DATA_ROOT` is the redirected `$LLOYD_DATA`, and a node that claimed
    otherwise would be asserting something the run contradicts. The excuse therefore excused
    nothing and #4182's doctrine ("an exemption whose path has appeared has to be deleted",
    `648b29d9`) removed the entry. Three things hold now, and the middle one is the load-bearing
    half: no doc may re-excuse a quarantine span, `data-home.md` still MAKES the citation and
    passes the sweep with an empty exemption dict, and the same call demonstrably reports an
    invented absent span while clearing a tracked file, so that empty set is a verdict and not a
    silence. The corpus's other quarantine mention, `$LLOYD_DATA/quarantine/tree-strays/<name>`,
    matches no path grammar at all; that is the extractor's business and `test_a_dollar_name_is_only_an_invented_root_when_no_doc_assigns_it`
    already rules on grammar refusals, so this node keeps no assertion about it.
    """
    quarantine = {s: [span for span in PATH_CITATION_EXEMPTIONS.get(s, {})
                      if "quarantine" in span]
                  for s in PATH_DOC_SLUGS}
    assert not any(quarantine.values()), (
        f"{ {s: v for s, v in quarantine.items() if v} } re-excused a quarantine span "
        "that resolves on this box; delete the entry, do not re-spell the doc")
    # The half that makes #4335's deletion more than bookkeeping: the page still MAKES the
    # citation, and the sweep explains it with nothing withheld. Passing an EMPTY exemption
    # dict is the whole point — `unexplained_citations(text, {})` asks what the rule owes
    # `data-home.md` once no reason is on offer for any span, which is precisely the state the
    # deleted entry used to prevent. It fails in the one case that matters: if the directory
    # stopped existing under every root the box has, this set would name the span, and so would
    # `test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree[data-home.md]`
    # for the same reason — the two never disagree, and that reading is what the #4335
    # owed-check rules on.
    surfaced = {span for span, _p, _l in cited_citations(_text("data-home.md"))}
    assert "$LLOYD_DATA/quarantine/tree-strays/" in surfaced, (
        "data-home.md stopped citing the quarantine directory at all, so the ruling above is "
        "about a page that no longer needs one — the fix would be to restore the sentence, "
        "never to re-admit an exemption")
    naked = {span for span, _p in unexplained_citations(_text("data-home.md"), {})
             if "quarantine" in span}
    assert naked == set(), (
        f"with every exemption withheld the sweep still calls the quarantine citation "
        f"unexplained ({naked}), which means the path stopped existing under any root the box "
        "has; the page would then genuinely need a fresh dated reason, and #4335's deletion "
        "should be revisited in the open rather than quietly undone")
    # That empty set is worth nothing unless the same call can report something, so it is
    # asked about two spans in one invented sentence: an absent directory, which it must name,
    # and a tracked file, which it must clear. Both halves are the node's own text, so this
    # cannot redden because a directory appeared or a box changed hands.
    probe = "one sentence citing `$LLOYD_DATA/no-such-dir-4335-xyzzy/` and `app/paths.py`"
    assert {span for span, _p in unexplained_citations(probe, {})} == {
        "$LLOYD_DATA/no-such-dir-4335-xyzzy/"}, (
        "`unexplained_citations` no longer separates an absent span from a tracked file, so the "
        "empty ruling above is not evidence that the quarantine citation is explained — it would "
        "be the same empty set returned by a call that never reports anything")


def test_the_path_extractor_is_what_the_check_depends_on():
    """Negative control over deliberately wrong text: one real path, one
    invented one, one line number past the end. If the extractor could not tell
    these apart, `test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree`
    would pass on a doc full of fiction."""
    real = "app/paths.py"
    text = ("see `app/paths/no_such_module_really.py`, then `$LLOYD_DATA/eval/nope/`, "
            f"then `{real}:100` and `{real}:999999`, written over "
            "https://example.com/app/paths.py, with keep/raise/revert decisions and "
            "a bare `stats.py` and a rule over `web/src/**`")
    cited = cited_paths(text)
    paths = [p for p, _ in cited]
    assert ROOT / real in paths, "the extractor missed a path that is plainly there"
    # The data root a run is pointed at is not always `~/lloyd-data`: conftest
    # gives the suite a scratch one, and a gate round points `LLOYD_DATA` at the
    # round's. The assertion is that the prefix became a path under *that* root,
    # which is the behaviour the resolver owes, not which directory it names.
    data_span = [q for q in paths if q.name == "nope" and "eval" in q.parts]
    assert data_span, (
        "a $LLOYD_DATA citation was not extracted, so the data-root half of the "
        "resolution check has nothing to resolve")
    assert all(q.parent == (ENV_DATA_ROOT or DATA_ROOT) / "eval" for q in data_span), (
        f"the $LLOYD_DATA citation resolved outside the data root the run names "
        f"({ENV_DATA_ROOT or DATA_ROOT}): {data_span}")
    missing = {str(p) for p in paths if not p.exists()}
    assert any("no_such_module_really" in m for m in missing), (
        "an invented path slipped through the extractor, so the resolution check "
        "above cannot fail on a doc full of fiction")
    assert any(str(p).endswith("eval/nope") for p in paths if not p.exists()), (
        "an invented $LLOYD_DATA directory resolved, or was never extracted")
    joined = " ".join(missing)
    assert "example.com" not in joined, (
        "a URL was extracted as a repo path, which would fail a doc for citing "
        "somebody else's file")
    assert "keep" not in joined and "met" not in joined, (
        "prose was read as a path: `keep/raise/revert` is a decision, not a "
        "directory, and a doc that fails on it is failing on nothing")
    assert not any(p == ROOT / "web/src" for p in paths), (
        "a glob was extracted as a path, so a rule over a tree reads as an "
        "inventory entry")
    anchored = sorted(n for p, n in cited if p == ROOT / real and n)
    assert anchored == [100, 999999], "line anchors were not parsed beside their paths"
    assert len((ROOT / real).read_text(encoding="utf-8").splitlines()) < 999999


# ── #2582: the path surface is the corpus, and a citation lands in any root ───

def test_the_path_surface_is_the_whole_corpus_the_vacuity_number_holds():
    """Clause 1's other half: the widened node's id-set is the corpus, and the
    corpus has a size.

    `test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree` is
    parameterized over `PATH_DOC_SLUGS`, which is the glob's own output — so if
    the glob ever finds nothing (a moved `architecture/`, a wrong `ROOT`, a
    worktree cut before the docs landed) pytest collects no id of that node and
    the widening passes by grading nothing. A parametrize over a glob needs a
    count beside it: this is the vacuity guard the #1890 command nodes have
    always had, now over the path half too.
    """
    on_disk = [p.name for p in sorted(ARCH.glob("*.md"))]
    assert on_disk == PATH_DOC_SLUGS, (
        "the node's parametrised id-set is no longer the glob it claims to read")
    assert len(PATH_DOC_SLUGS) == ARCH_DOC_SURFACE, (
        f"the glob found {len(PATH_DOC_SLUGS)} top-level architecture docs, want "
        f"{ARCH_DOC_SURFACE}: either a doc landed (the path node grades it now, so "
        f"move the constant up) or this file is reading the wrong tree")
    assert set(NEW_DOCS) <= set(PATH_DOC_SLUGS), (
        "a doc in NEW_DOCS is not in the corpus-wide glob, so the path node the "
        "#1699 nodes were written beside has quietly narrowed")


#: One real citation per root the path check is supposed to consult, drawn from
#: sentences the corpus already writes, plus one invented path that has to stay
#: unresolvable. The relative spellings are the point: every example but the
#: checkout row is a path `ROOT` does not have, so this node fails on a resolver
#: that went back to asking only the repo — the state #2582 was filed about, and
#: the state a `citation_roots` that stopped consulting the other roots silently
#: returns to.
ROOT_PROOFS: tuple[tuple[str, str], ...] = (
    ("checkout", "app/harness/safety.py"),      # in the tree under test
    ("vault", "lloyd/SOUL.md"),                 # the vault's identity file
    ("data", "_pipeline"),                      # the runtime store's own root
    ("home", ".config/systemd/user"),           # units outside every tree
)

#: Invented, and must stay missing under every root.
FICTIONAL_CITATION = "app/harness/no_such_root_proof_zzz.py"


def test_a_cited_path_resolves_under_every_root_the_box_has_not_just_the_repo():
    """Clause 2: the root map, pinned with one real citation per root and the
    fiction case beside it.

    `architecture/authority-surfaces.md` cites the vault's `lloyd/SOUL.md` and
    `architecture/data-home.md` cites `_pipeline/`; both were invisible to the old
    resolver, which asked only `ROOT` for a spelling that names no root. That is
    why the widening had to come with a root map rather than with the git-ignore
    exemption #2582 first proposed: `git check-ignore` answers rc=1 for `sessions`,
    `_pipeline` and `lloyd/MEMORY.md` — they are not ignored, they are in another
    tree, which is the one thing `git` was never asked about.

    Asserted per root, and asserted *against the checkout* for the three rows that
    are not it: a proof that resolved under `ROOT` as well would pass on a
    repo-only resolver and prove nothing, which is the trap
    `test_the_identity_file_is_still_cited_and_lands_outside_the_repo` names for
    the vault row.
    """
    named = dict(CITATION_ROOTS)
    assert [label for label, _ in CITATION_ROOTS] == ["checkout", "vault", "data", "home"]
    for label, rel in ROOT_PROOFS:
        assert (named[label] / rel).exists(), (
            f"the {label} root proof {named[label] / rel} is not on disk, so this "
            "node is grading a root it cannot see")
        hit = resolve_citation(ROOT / rel)
        assert hit is not None, (
            f"a citation of `{rel}` resolved under no root: the widened check has "
            f"lost the {label} root, which is the root that makes the corpus's "
            f"sentence about it true — `{rel}` is not under the checkout")
        if label != "checkout":
            assert not (ROOT / rel).exists(), (
                f"the {label} proof now resolves inside the checkout too, so this "
                "node can no longer tell a root-map resolver from a repo-only one "
                f"— move the proof to something only the {label} root has")
    assert resolve_citation(ROOT / FICTIONAL_CITATION) is None, (
        f"the invented `{FICTIONAL_CITATION}` resolved, so the widened check "
        "accepts fiction from some root the map is too generous about")


def test_the_root_map_covers_the_roots_and_prices_what_that_gives_up():
    """The shape of the map, so a later narrowing cannot hide inside a green.

    `citation_roots` is the one place the widened check decides where a citation
    may live, so its surface is pinned: the four roots of clause 2, the data root
    the process was pointed at when there is one, and the original path for a
    citation under no known root (which must come back unchanged rather than get
    re-rooted onto the box — a doc citing somebody else's tree is a finding, not
    a path to relocate).

    The priced cost, stated here because it is a real trade and not a bug: an
    unprefixed spelling that exists under two roots counts as resolved on the
    first of them, and a `~/`-spelled fiction whose relative name happens to exist
    in the checkout is not reported. It is the same case the git-ignore exemption
    already gives up (see `git_ignored`), and the fiction case stays covered by
    `test_the_path_extractor_is_what_the_check_depends_on`.
    """
    rel = "app/paths.py"
    roots = citation_roots(ROOT / rel)
    for label, base in CITATION_ROOTS:
        assert base / rel in roots, (
            f"citation_roots no longer offers the {label} root: {roots}")
    untouched = citation_roots(Path("/nowhere/on/this/box/app/x.py"))
    assert untouched == [Path("/nowhere/on/this/box/app/x.py")], (
        f"a path under no known root got re-rooted onto the box: {untouched}")
    assert resolve_citation(Path("/nowhere/on/this/box/app/x.py")) is None


def test_the_module_header_states_the_surface_it_grades_without_a_count():
    """Clause 5: the header says what the path half grades, and no hand-typed
    count of graded docs survives to rot.

    `architecture/threat-model.md`'s false parenthetical — "as for every other doc
    in this directory", over a five-name parametrize — was a *prose* claim about
    the surface, and it survived because the only account of the surface a reader
    gets is the header. A sentence that names a number is a second definition of
    the glob, and #2563's finding is that a second definition drifts the moment a
    doc lands without a test forcing the sentence to move. So the header names the
    glob and the guard constant by their real names, and a spelled-out or typed
    count in front of "docs" is what this node refuses.
    """
    header = __doc__
    assert "ARCH.glob(\"*.md\")" in header, (
        "the header no longer says the path half reads the corpus-wide glob")
    assert "ARCH_DOC_SURFACE" in header, (
        "the header no longer names the vacuity guard that keeps a sweep over "
        "\"every doc\" from meaning a sweep over nothing")
    counted = re.findall(
        r"(?i)\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
        r"thirty|thirty-four|thirty-six)\s+(?:top-level\s+)?(?:architecture\s+)?docs?\b",
        header)
    assert counted == [], (
        f"the header types a count of graded docs ({counted}) instead of naming "
        "the glob — a number here is a second definition of the surface and the "
        "first thing to go stale when a doc lands")


def test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes():
    """Clause 3's anti-growth rail. An exemption list read only by the check it
    exempts is how a report quietly becomes a permanent excuse: nothing in the
    widened node notices an entry whose sentence was deleted, so an unpoliced list
    outlives its reason and swallows the next author's rot.

    So each entry is checked against the doc it is filed under — the span has to
    be one that doc still cites, and the reason has to name one of the three kinds
    `PATH_CITATION_EXEMPTIONS`'s comment admits — and any doc that exempts
    anything has to have a citation that resolves, which is the same "a doc that
    cites nothing is an all-clear" rule the widened node enforces from the inside.
    The scale of the list is asserted too: exemptions are the corpus's debt, and a
    list reaching a quarter of every citation in it is not a report anybody will
    clear but a second, undocumented surface.
    """
    assert PATH_CITATION_EXEMPTIONS, (
        "the exemption list is empty while the path node reads the whole corpus. "
        "An empty list passing here and a corpus passing there are the same green "
        "for two different reasons — if the corpus really is clean, delete the "
        "list, this node and the exemption clause in the widened node together")
    for slug, entries in PATH_CITATION_EXEMPTIONS.items():
        assert slug in PATH_DOC_SLUGS, (
            f"{slug} is exempted but is not a top-level architecture doc: an entry "
            "that survives its doc is an exemption with nothing left to excuse")
        assert entries, f"{slug} maps to no exemption at all — drop the key"
        cited = {span for span, _p, _l in cited_citations(_text(slug))}
        for span, reason in entries.items():
            assert span in cited, (
                f"{slug} is exempted for `{span}` but does not cite it: the "
                "sentence went and the excuse stayed, which is how this list would "
                "come to cover a citation nobody wrote yet")
            kind = reason.split(":", 1)[0].strip()
            assert kind in ("generated", "historical", "other-tree", "stale"), (
                f"{slug}: the `{span}` exemption reasons with {reason!r}, which "
                "does not open with one of the four kinds the list admits "
                "(generated / historical / other-tree / stale) — a fifth kind is "
                "a decision nobody has reviewed")
            assert len(reason.split(":", 1)[-1].strip()) > 30, (
                f"{slug}: the `{span}` exemption reason {reason!r} names a kind "
                "but no mechanism — say what about this box makes the sentence "
                "true anyway")
        assert [p for _s, p, _l in cited_citations(_text(slug))
                if resolve_citation(p) is not None], (
            f"{slug} exempts every citation it makes, so nothing about it is "
            "checkable any more")
    total = sum(len(v) for v in PATH_CITATION_EXEMPTIONS.values())
    every_citation = sum(len(cited_citations(_text(slug))) for slug in PATH_DOC_SLUGS)
    assert total <= every_citation // 4, (
        f"{total} exemptions against {every_citation} citations in the corpus: the "
        "widening has stopped reporting rot and started documenting an absence, "
        "and the honest move is a doc fix or a filed item, not another entry")


#: The spelling the 2026-10-24 review bullet in `voice.md`'s change log cites for the
#: home dot-directory the wake-miss corpus lived in before #1444 moved it under the
#: data root. The extractor lifts it because the trailing slash makes it read as a
#: directory, and no root the box has holds it.
RETIRED_HOME_SPAN = "~/.lloyd/"

#: The live spelling the same line puts beside it, and the relative path it means.
#: `ww_diag` has neither a trailing slash nor an extension, so the extractor lifts
#: nothing from it — which is why this node asks `resolve_citation` about the path
#: spelled out here rather than about the line's extracted citations.
LIVE_CORPUS_CITATION = "~/lloyd-data/ww_diag"
LIVE_CORPUS_REL = "lloyd-data/ww_diag"


def test_the_retired_home_citation_is_exempt_only_because_its_line_names_the_live_root():
    """#3255: that exemption is earned by its sentence, not by the list that holds it.

    `PATH_CITATION_EXEMPTIONS` is a report with a date, and the rail above proves only
    that a doc still writes the span and that the reason opens with an admitted kind —
    it cannot tell a record of a move from a pointer nobody corrected. #3255 is that
    ambiguity made visible: the 2026-10-24 review of this page wrote "the room corpus
    paths are `~/lloyd-data/ww_diag`, not `~/.lloyd/`", a sentence whose whole point is
    that the retired path is NOT where the data is, and the path node read it as a
    broken pointer. main was red on it — three nodes, at base `2e9fe880`.

    So the exemption stands on three properties of that one line, and all three are
    checked here rather than read: the retired span is exempted and reasons `historical:`
    (a fifth kind, or a re-spelling nobody cited, is the list's own rot); the line
    actually negates the retired span instead of pointing at it; and the live path it
    names on the same line exists, asked through the same passwd-home rule every other
    citation in this file uses, not `$HOME` — so the nested-home node's symlink farm
    cannot quietly make an untrue sentence look true.

    Rewrite the sentence into a bare pointer — drop the negation, or drop the live
    path beside it — and this node goes red with the exemption still in place, which is
    the moment the path check is supposed to fire again and a person, not the list, has
    to rule on where the corpus is.
    """
    entries = PATH_CITATION_EXEMPTIONS["voice.md"]
    assert RETIRED_HOME_SPAN in entries, (
        "the exemption for the retired dot-directory is gone, so the node that reads "
        "this page reports a true sentence about a moved corpus as a broken pointer — "
        "the exact red #3255 filed")
    assert entries[RETIRED_HOME_SPAN].startswith("historical:"), (
        f"the `{RETIRED_HOME_SPAN}` exemption now reasons "
        f"{entries[RETIRED_HOME_SPAN]!r}; only a record of a move excuses a directory "
        "this box no longer has")

    quoted = f"`{RETIRED_HOME_SPAN}`"
    lines = [ln for ln in _text("voice.md").splitlines() if quoted in ln]
    assert len(lines) == 1, (
        f"{quoted} is cited by {len(lines)} lines of voice.md, so this node cannot say "
        "which sentence the exemption was written for: " + repr(lines[:3]))
    line = lines[0]
    assert re.search(r",\s*not\s+" + re.escape(quoted) + r"(?![A-Za-z0-9])", line), (
        f"voice.md now writes {quoted} without negating it on the same line "
        f"({line!r}); the sentence has turned back into a pointer, so the exemption "
        "has to go and the path check has to answer for the spelling again")
    assert f"`{LIVE_CORPUS_CITATION}`" in line, (
        f"the sentence stopped naming `{LIVE_CORPUS_CITATION}` where it retires "
        f"{quoted}, and a negation with no live location beside it tells a reader "
        "nothing about where the corpus is")

    hit = resolve_citation(_resolve("~/", LIVE_CORPUS_REL))
    assert hit is not None and hit.is_dir(), (
        f"the live corpus path the line names does not resolve to a directory under "
        f"any root the box has ({hit!r}), so the retirement this exemption records is "
        "no longer true either")


# ── #2606: a collected count a doc states has to be re-measurable ────────────

#: The paragraph carrying the page's collected counts, found by its own marker and
#: not by a heading. A review log holds dated counts by the dozen; the one that
#: reads as current is the Status paragraph's, and `Re-measured` is written exactly
#: once in the page (asserted below), so the extractor cannot be grading some
#: older entry's numbers and calling the page current.
_REMEASURED_PARA = re.compile(r"^Re-measured .*?(?=\n\n)", re.S | re.M)

#: ``<code>tests/x.py</code> 93`` — a count is claimable only in that shape: a file
#: span immediately followed by its number. That is what makes the pair checkable
#: by a node rather than re-read by a human, and it is why the page's prose
#: ("collects 93 in `tests/test_prefetch.py`", the number behind the file) is
#: deliberately not a claim this reads.
_COLLECTED_PAIR = re.compile(r"`(?P<f>tests/[a-z0-9_]+\.py)`\s+(?P<n>\d+)")

#: The group total, in prose, parenthesised so it cannot be mistaken for a pair.
_COLLECTED_GROUP_TOTAL = re.compile(r"\((\d+) across those four\)")

#: The command the counts have to name. #2606's own page published "44 green … 73
#: in `test_prefetch.py`" with no command beside it, and no reader could say what
#: had been run that made 73 true. This is #2301/#2391's ruling for
#: guard-coverage's fenced blocks — a stated denominator, re-runnable — applied to
#: a test count instead of a block count.
COLLECT_COMMAND = "--collect-only"

#: The file whose ambient cases sit outside the four-file queue/resolver group.
PREFETCH_FILE = "tests/test_prefetch.py"


def _remeasured_paragraph(text: str) -> str:
    found = _REMEASURED_PARA.findall(text)
    assert len(found) == 1, (
        f"{len(found)} `Re-measured …` paragraphs on the page; the extractor reads "
        "one, so a second is a set of current counts nobody grades")
    return found[0]


def _collected_claims(para: str) -> dict[str, int]:
    claims = {m.group("f"): int(m.group("n"))
              for m in _COLLECTED_PAIR.finditer(para)}
    assert claims, (
        "no `file.py  N` pair came out of the Re-measured paragraph — that is this "
        "extractor failing, not the page having nothing to check")
    return claims


def collected_node_counts(files) -> dict[str, int]:
    """Nodes each file collects, from one batched `--collect-only -q` run.

    Batched because the per-file answer is the same either way — a node id names
    its own file before the first `::` — and one collection costs a fraction of
    what five cost. This is the command the page names, run as written; what it
    prints is the only number the page is allowed to state.
    """
    files = sorted(set(files))
    ran = _pytest(["--collect-only", "-q", *files])
    assert ran.returncode == 0, f"collecting {files} exited {ran.returncode}\n" \
                                + (ran.stdout + ran.stderr)[-900:]
    counts = dict.fromkeys(files, 0)
    for line in ran.stdout.splitlines():
        if "::" not in line:
            continue
        origin = line.strip().split("::", 1)[0]
        if origin in counts:
            counts[origin] += 1
    assert sum(counts.values()) > 0, f"no node ids attributed to {files}: {ran.stdout[:400]}"
    return counts


def _stale_collected_counts(claims: dict[str, int]) -> dict[str, tuple[int, int]]:
    """Which claims the named command does not bear out, as (stated, actual)."""
    actual = collected_node_counts(claims)
    return {f: (n, actual[f]) for f, n in claims.items() if actual[f] != n}


def test_the_ambient_page_states_the_command_its_collected_counts_came_from():
    """#2606 clause 4: every collected count the ambient page states as current is
    what `--collect-only -q` collects for that file today, the command is named
    beside the numbers, the group total adds up, and the node that reads the
    page's own citations is named somewhere on the page.

    What was published instead was "17 / 5 / 16 / 6 = 44 green across the four
    files that pin this page, 73 in `test_prefetch.py`" — a four-file selection
    reported as though it were the pinning surface, over a number the same command
    contradicts (93), and it went out an hour before the file it had not run
    reported this page's citations red. A count with no command beside it can only
    be aged by the author who ran it, which is the failure #2606 names and this
    node prices in the only currency that ages by itself: re-running the command.

    The counts are *collected*, never passing — a passing count is a verdict with a
    date on it, and the whole item is a doc edit that reported the wrong verdict.
    """
    text = _text("ambient-context-injection.md")
    para = _remeasured_paragraph(text)
    assert COLLECT_COMMAND in para, (
        "the Re-measured paragraph states counts without the command that produces "
        "them — the shape #2606 was filed about, and the one no later reader can "
        "check")
    stale = _stale_collected_counts(_collected_claims(para))
    assert stale == {}, (
        f"the page states counts the command does not bear out (stated, actual): {stale}")
    claims = _collected_claims(para)
    group = {f: n for f, n in claims.items() if f != PREFETCH_FILE}
    assert len(group) == 4, f"the total's group is {sorted(group)}, not four files"
    total = _COLLECTED_GROUP_TOTAL.search(para)
    assert total, "the page states no group total, so its own arithmetic is unreadable"
    assert int(total.group(1)) == sum(group.values()), (
        f"the paragraph says {total.group(1)} across those four while the four it "
        f"names collect {sum(group.values())}: {group}")
    assert ("test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree"
            "[ambient-context-injection.md]") in text, (
        "the page no longer names the node that reads its own citations, so a "
        "reader cannot tell which selection a green claim covered")


def test_a_collected_count_the_command_contradicts_is_what_the_node_flags():
    """The same helper, aimed at the sentence #2606 was filed about: the published
    claim comes back flagged, with the stated number beside the measured one.

    Without this the node above could be green because `collected_node_counts`
    counts nothing at all — the failure every extractor in this file is written
    against. 73 is in the fixture because that is what the page published; the
    assertion is the mismatch, and the measured side of it is re-read here rather
    than quoted, so the node cannot go stale by outliving 93.
    """
    published = ("Re-measured 2026-10-12: the four files that pin this page are "
                 "green, and `tests/test_prefetch.py` 73.\n\n")
    claims = _collected_claims(published)
    assert claims == {PREFETCH_FILE: 73}, claims
    stale = _stale_collected_counts(claims)
    assert list(stale) == [PREFETCH_FILE], (
        f"the helper found nothing wrong with the claim that started #2606: {stale}")
    stated, actual = stale[PREFETCH_FILE]
    assert stated == 73 and actual != 73, stale


# ── #3081: the badge list `subliminal.md` enumerates is one tuple ────────────

#: The lead-in of the sentence in `subliminal.md`'s "What the persisted row
#: carries" section that enumerates every subliminal badge name. The page states
#: the list as prose rather than a table, so the extractor below parses it out of
#: that sentence.
_BADGE_CLAIM_LEAD = "Source badges are detected by tag presence"

#: Spelled-out counts, because the sentence writes its two figures as words. The
#: node builds the expected phrase FROM the code and demands it in the prose, so
#: an unmapped count is a failure naming itself, not a silent pass.
_COUNT_WORDS = {"two": 2, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
                "twelve": 12}


def _count_word(n: int) -> str:
    word = next((w for w, v in _COUNT_WORDS.items() if v == n), None)
    assert word, (
        f"the page spells its counts and {n} is not in `_COUNT_WORDS` — the set "
        "it prices moved; add the word and correct the sentence")
    return word


def _badge_list_claim(text: str) -> tuple[list[str], str]:
    """The badge names the page enumerates, in the order it states them, plus the
    paragraph after the em dash that counts them and names the two extras.

    The list is captured up to the dash rather than to a full stop because the
    sentence's own tail cites `` `prefetch.CONTEXT_SECTION_TAGS` `` — a period
    inside a path citation would otherwise end the extraction mid-sentence. The
    tail runs to the end of its prose unit, the same unit split
    `_pseudo_query_cache_claim` uses, because the numbers and the extras the page
    states are in that sentence and nowhere else. Finding the lead-in at all is
    the non-empty proof this file demands of every extractor: a page that dropped
    the enumeration would otherwise pass on an empty list.
    """
    m = re.search(
        rf"{re.escape(_BADGE_CLAIM_LEAD)}.{{0,600}}?:\s*"
        r"((?:`[a-z_]+`,\s*)*`[a-z_]+`)\s*—(.*?)(?:\n\n|\n(?=- )|\Z)",
        text, re.DOTALL)
    assert m, (
        f"`subliminal.md` no longer carries a sentence starting "
        f"{_BADGE_CLAIM_LEAD!r} with a backticked badge list and a counting "
        "clause — the page stopped enumerating the list, so the node grading it "
        "has nothing to read")
    names = re.findall(r"`([a-z_]+)`", m.group(1))
    assert names, "the badge sentence matched with no backticked names in it"
    tail = re.sub(r"\s+", " ", m.group(2)).strip()
    assert tail, "the badge sentence has no counting clause to grade"
    return names, tail


def test_the_subliminal_page_enumerates_the_badge_tuple_the_code_carries():
    """#3081's two sentences were corrected, but nothing in the tree could read
    the correction, so the page is free to go stale again the same way.

    `_SUBLIMINAL_SOURCE_TAGS` (`app/routers/_messages_subliminal.py`) is the code;
    the sentence in `architecture/subliminal.md` is a copy of it. The gap the item
    was filed about sat unnoticed from #1516 until the page was re-read against
    the tree — and the count-claim family (#2606) is the proof that a sentence
    without a reader rots. So this node extracts the page's list and compares it
    to the tuple, name for name and in order, then builds the counting phrases
    from `len()` and demands those exact words in the prose.

    `skill` is the entry whose marker is a prefix, not a whole tag: a skill part
    always renders with `name=`/`score=` attributes, so its badge matches
    `<skill ` and `<skill>` never appears — the same reason `_SECTION_TOKEN_RE` in
    `app/prefetch.py` carries a lookahead instead of a word boundary, since `\b`
    matches between `skill` and `-hint`. The page names the badge `skill` either
    way, so the comparison is name-to-name.
    """
    from app.prefetch import CONTEXT_SECTION_TAGS
    from app.routers._messages_subliminal import _SUBLIMINAL_SOURCE_TAGS

    text = _text("subliminal.md")
    stated, tail = _badge_list_claim(text)
    carried = [name for name, _marker in _SUBLIMINAL_SOURCE_TAGS]
    assert stated == carried, (
        f"the page enumerates {stated} but `_SUBLIMINAL_SOURCE_TAGS` carries "
        f"{carried} — the sentence states rendering order, so a badge added to "
        "the tuple without it is the drift #3081 was filed about")

    assert f"{_count_word(len(carried))} names" in tail, (
        f"the page's counting clause ({tail[:160]}…) does not spell the "
        f"{len(carried)} badge names the tuple now carries")
    assert f"{_count_word(len(CONTEXT_SECTION_TAGS))} section tags" in tail, (
        f"the page does not spell the {len(CONTEXT_SECTION_TAGS)} section tags "
        f"`prefetch.CONTEXT_SECTION_TAGS` inventories today")

    # The page's two extras are a claim about the code, not a style choice: a
    # badge whose marker is not a rendered section tag rides the P1 turn tail
    # (`app/prompt_layout.py`), and those are the only two of its kind.
    section_markers = {f"<{s}>" for s in CONTEXT_SECTION_TAGS} | {
        f"<{s} " for s in CONTEXT_SECTION_TAGS}
    extras = [name for name, marker in _SUBLIMINAL_SOURCE_TAGS
              if marker not in section_markers]
    expected = (f"the {_count_word(len(extras))} extras being "
                + " and ".join(f"`{e}`" for e in extras))
    assert expected in tail, (
        f"the page must state the extras as {expected!r}; it says {tail[:200]!r} "
        "— a third non-section badge, or a renamed one, is prose drift")

    # Discrimination: drop one badge name from the sentence and the extracted
    # list has to change, or the first assertion above is reading nothing.
    dropped = _badge_list_claim(text.replace("`notes`, `skills`", "`skills`"))
    assert dropped[0] == [n for n in carried if n != "notes"], (
        "deleting `notes` from the enumerated list left the extraction showing "
        "the badge anyway — the node would grade a page that dropped it")


# ── #2583: a line anchor has to land inside a definition, not just a file ────

#: What the resolution node above asks of a `path:NNN` citation is that the FILE
#: is there and the number is smaller than its line count. `len(splitlines())`
#: is not an anchor: in a file of two thousand lines it points anywhere, so a citation whose
#: number lands on `def main()` in a module whose decider is elsewhere passed,
#: and passed in the two threat-model control cells that started #2583
#: (`guardian.py:2147` for a crash-loop verdict that `evaluate_liveness`
#: decided at `:689`; both are `def` HEADS, and #2846 has since moved them to
#: 2179 and 702, which is why the node below pins the two definitions rather
#: than #2583's literals — and #3019 moved the two heads again (to 2317 and 713),
#: which is that pin earning its keep: the numbers below are re-pointed by the
#: round that moved them, never by a reader guessing which move a number is from).
#: The node below asks the second question: is line N inside
#: something the file *defines*.
#:
#: The tolerance is a span. The rule reports an anchor that lands on prose, a
#: comment, or a blank line between two definitions; and since #3047 it also
#: reports an anchor that lands in the WRONG definition — when the citing
#: sentence names a symbol in the backticked-identifier shape immediately before
#: the number, the anchor is graded against that symbol's span, so a number that
#: drifted into a neighbouring function fails instead of reading as graded.
#: That is the half #2583 proposed, shipped in its narrow form: it asks nothing
#: of a sentence that names no symbol, which is why `architecture/threat-model.md`'s
#: table cells — prose that cites a file path and never an identifier, the case
#: triage ruled a name window would refuse — are graded by the span alone and
#: stay green. The pairing is only as wide as the doc's own typography; an anchor
#: the sentence gives no name for remains measurable by containment only.
#:
#: What is graded: a citation whose file resolves under one of the roots and
#: parses as Python. Non-Python targets, a file that does not parse, and a
#: citation with no anchor stay with the resolution node above — this node adds
#: a question, it does not take one away.

#: A `.py:NNN` spelling seen without the extractor, used only to ask a doc that
#: has anchors whether the extractor graded any of them. Deliberately not
#: `_CITATION`: an assertion that reads the same regex as the extraction it
#: audits proves nothing about that extraction.
#:
#: and the same question asked of the continuation form — `:NNNN` as its own code
#: span, which `bare_anchor_citations` attaches to the path the sentence named just
#: before it and the span rule therefore grades (22 graded citations are spelled that
#: way today, almost all of them review-log re-points: "… is `:1043`"). The two are
#: probes of two different spellings and each one only ever answers for its own graded
#: count: #3292's first attempt summed them into one `probe >= graded`, and since the
#: continuation form carries a far larger surplus (108 spellings against 22 graded,
#: versus 196 against 189), the sum could report a shortfall in either family as a
#: pass. A probe that can pay for the other family's deficit is not an independent
#: check of it.
#:
#: Both counts dropped when #3292 retired the spellings this corpus used to pad
#: them with: 35 distinct `path.ext:N-M` ranges in 18 docs, and 43 distinct numbers
#: on a bare basename in 16. Neither survives — the node that refuses them is
#: `test_the_corpus_writes_no_line_citation_a_rail_cannot_read`. What does survive is
#: a third unreadable spelling the probe above cannot see either: a CONTINUATION
#: range, `` `:68-71` ``, which this pattern misses (a closing backtick must follow
#: the digits) and `bare_anchor_citations` misses for the same reason — its group is
#: `(?P<line>\\d+)`. Eight sit in the corpus, each on a line that names no source
#: file, and they are named doc by doc and measured form by form in that node's
#: docstring rather than being quietly counted as clean by this one.
_ANCHORISH_PY = re.compile(r"[\w./$~#-]+\.py:\d+")
_ANCHORISH_CONTINUATION = re.compile(r"`:\d+`")

#: How many `.py:NNN` anchors the corpus-wide sweep has to grade to be a sweep.
#: Measured at shipping, over the corpus this diff re-pointed: 140 anchors into
#: parseable Python (the pre-fix scan counted 143; three of the 18 it reported
#: became name citations with no number left to grade). The floor is well below
#: the count and above nothing: a corpus whose anchors all went unresolvable — a
#: moved `ROOT`, a renamed package — would grade a handful, and a node grading a
#: handful of 140 is not reading the corpus.
ANCHOR_GRADED_FLOOR = 100


def definition_spans(py: Path) -> list[tuple[int, int, str]] | None:
    """Every span in a Python file a line anchor may land in, or None to skip.

    A *definition* is any `def`/`async def`/`class` at any nesting, with its
    decorator lines, because those lines are part of what the definition is
    (`@property` above a getter is the line a reader looks for). Beside them, the
    module's own bindings — `X = …` and `X: T = …` at column zero, which is what
    "module-level assignment" means in the clause. A multi-line `X = (…)` is one
    span, so an anchor anywhere inside a table written as a module constant is
    inside a binding.

    Anything else is not a span, and that is the whole rule: a comment, a
    docstring, the blank line between two statements, an `import`'s continuation
    line, a bare module-level call, a `try:` arm. Each of those is something the
    file *says* or something that happens once at import, not a thing the module
    defines — and every one of them is an anchor that moves on its own without
    the sentence about it changing. The corpus's 18 reported anchors were all in
    that set: `app/paths.py:100` and `app/harness/protected_paths.py:119` land on
    comment lines above the constant they name (`EVAL_BASELINES_DIR` is 21 lines
    below its own citation, `PROTECTED_WRITE_ROOTS` 32);
    `app/harness/microcompact.py:11` and `agent_mcp/egress.py:10` land on module
    docstrings, which state policy and decide none of it.

    What a doc does instead when the thing it means is a module-level call or a
    fallback arm is name it: "`eval/run_eval.py`'s `os.environ.setdefault
    ("LLOYD_DJEV_SHADOW", "0")`" outlives any insertion above it, which is the
    line number's only advantage, and it is what three of the re-points in this
    diff do.

    None means "ask me something else": the file does not parse, so its spans are
    not knowable. That skip is not free — `unparsable_py_citations` below counts
    exactly those citations and the sweep node pins the count to zero, so a file
    that stops parsing is a red node naming it, not a silent pass.
    """
    try:
        tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return None
    spans: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.end_lineno is not None):
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            spans.append((start, node.end_lineno, node.name))
    for node in tree.body:                             # module level only
        target = (node.targets[0] if isinstance(node, ast.Assign)
                  else getattr(node, "target", None))
        if isinstance(target, ast.Name) and node.end_lineno is not None:
            spans.append((node.lineno, node.end_lineno, target.id))
    return spans


def py_anchor_citations(text: str) -> list[tuple[str, Path, int]]:
    """The citations the span rule owns: `path:NNN` spans whose file resolves and is Python.

    Resolution is `resolve_citation`, so a citation into the vault or the data
    root is read where it lives rather than where the checkout guesses. A `.py`
    that does not parse is still one of these — it lands in
    `unparsable_py_citations` instead of `definition_spans`, and the per-doc
    identity and the sweep's zero-count both have to account for it.
    """
    out: list[tuple[str, Path, int]] = []
    for span, path, line in cited_citations(text):
        if line is None:
            continue
        hit = resolve_citation(path)
        if hit is not None and hit.suffix == ".py":
            out.append((span, hit, line))
    return out


def unparsable_py_citations(text: str) -> list[tuple[str, Path, int]]:
    """The `.py` citations this rule cannot grade because their file will not parse.

    The one exit `definition_spans` has, spelled out so it can be counted: the
    sweep pins this list empty over the corpus, which is what stops "a file that
    does not parse is skipped" from being a way for a broken or renamed target to
    pass quietly. An anchor whose file no longer parses is not an anchor either.
    """
    return [(span, hit, line) for span, hit, line in py_anchor_citations(text)
            if definition_spans(hit) is None]


#: What may sit between a backticked identifier and the `path:NNN` anchor that
#: follows it and still count as *that identifier's* anchor: connective
#: punctuation and at most one short word (`(check_bash_command` at `x.py:372`,
#: `` `_parse_frontmatter` (`agent_mcp/skills.py:42`) ``). Measured over the corpus:
#: every citation inside this window names the symbol it means, and the four that
#: land outside that symbol's span are the drift this widening exists to catch.
#: Admitting prose past the window starts accusing historical quotes: a Review-log
#: line writing "(`app/autonomy.py:1999`) had drifted into `_dependency_refusal`"
#: is REPORTING a drift, and #2583's own node has to keep reading that quote.
_SYMBOL_GAP = re.compile(r"[^\w]{0,6}(?:at|in|of|is|the)?[^\w]{0,3}\Z")
_BACKTICK = re.compile(r"`([A-Za-z_][\w.]*)`")

#: The source extensions whose definitions the span rule can read.
SOURCE_EXT = (".py", ".sh", ".ts", ".tsx", ".js", ".mjs", ".sql")

#: A `:NNN` code span is a line anchor only where the line is not talking about an
#: endpoint. Over the corpus's 92 bare spans, every port reading (`:8080`, `:8010`,
#: `:2312`, `:8765`, `:8092`) sits on a line carrying endpoint vocabulary — a URL
#: scheme, a loopback host, the word "port", an HTTP/API endpoint, or a unit or
#: config filename beside it — while each continuation reading (`:433` after
#: `_common.py:427`, `:1028` after `pool.py:1023`) sits on a line whose nearest
#: preceding source token is a numbered citation of that same file. This veto
#: applies to the one branch that has to guess, and it can only ever REMOVE a
#: candidate, which is what the ~40 ports in the corpus require: no reading of it
#: can invent an anchor.
_ENDPOINT_HINT = re.compile(
    r"://|localhost|127\.0\.0\.1|0\.0\.0\.0|\bports?\b|\bhttps?\b|\bapis?\b|"
    r"websocket|unix:|\bendpoints?\b|\blisten\b|\bv?llm\b|"
    r"\.(?:service|timer|socket|mount|conf|db|json|ya?ml|sqlite3?|log)\b", re.I)

#: The source-file token a bare `:NNN` continues from. Dotted modules resolve
#: (`agent_mcp.skills` -> `agent_mcp/skills.py`); `workers.db` and
#: `thunderbird.service` are not sources, which is part of what keeps ports out.
_SOURCE_TOKEN = re.compile(r"`([\w./-]+\.(?:py|sh|ts|tsx|js|mjs|sql))(?::(\d+))?`")


def resolve_source(token: str) -> Path | None:
    """A source file named in prose, by repo path or by dotted module name."""
    direct = ROOT / token
    if direct.exists():
        return direct
    as_path = token.replace(".", "/")
    for ext in SOURCE_EXT:
        hit = ROOT / (as_path + ext)
        if hit.exists():
            return hit
    return None


def _occurrences(text: str, span: str) -> list[int]:
    """Every offset where `span` appears, so a repeated citation is judged in place."""
    out, i = [], text.find(span)
    while i >= 0:
        out.append(i)
        i = text.find(span, i + 1)
    return out


def _symbol_before(prefix: str) -> str | None:
    """The identifier the prose immediately before an anchor names, if any.

    Searched only through a gap connective punctuation could occupy. None is a
    result, not a shrug: the anchor then keeps exactly the shipped rule instead of
    being graded against a guess.
    """
    hits = list(_BACKTICK.finditer(prefix))
    if not hits:
        return None
    return (hits[-1].group(1).split(".")[-1]
            if _SYMBOL_GAP.match(prefix[hits[-1].end():]) else None)


def named_symbol(text: str, span: str) -> str | None:
    """The symbol a citation names anywhere it is cited, or None if none ever does.

    The public form of `_symbol_before`, for a caller holding a citation string
    rather than the prose: a span quoted twice in one doc is named by whichever
    citation names it, which is what makes a seeded case testable.
    """
    for i in _occurrences(text, span):
        name = _symbol_before(text[max(0, i - 90):i])
        if name is not None:
            return name
    return None


def bare_anchor_citations(text: str) -> list[tuple[str, Path, int, str]]:
    """The `:NNN` code spans this rule owns, each with the prose that precedes it.

    #2971 banned the `workers/queue.py:<n>` spelling corpus-wide; this is the other
    half of that spelling — a number whose file was named earlier on the same line
    (`(`workers/pool.py:1031`, body `:1036`)`) — and the extractor never saw it,
    because `_CITATION` requires a slash-bearing path before the colon. Owning it is
    the cheaper call: measured at #3047's head, 17 corpus spans resolve this way and
    exactly one of them was wrong — `architecture/guard-coverage.md:93`'s `:412`, one
    line below the `def` it meant, which this diff re-points to `:413` — so banning
    the spelling would rewrite the corpus to earn nothing while owning it catches the
    drift for free.

    Two shapes, in trust order. (a) CONTINUATION: the nearest preceding source token
    on the line is itself a numbered citation of a source file, so the bare number is
    that file's next anchor. (b) SAME-LINE FILE: the line names a source file with no
    number. Branch (b) is the one that can mistake a port for a line number, but the
    endpoint veto runs over both: the prefix of a line that has already said
    `http://localhost` or `vllm:` or the word "port" is not evidence about a number,
    whichever shape that number is, and grading a continuation on such a line has
    produced exactly one false anchor in measurement versus none lost. A bare span
    with neither shape is not a citation: `:8010` alone in djev's port table has no
    file to be wrong about.
    """
    out: list[tuple[str, Path, int, str]] = []
    for line in text.splitlines():
        for m in re.finditer(r"`:(\d+)`", line):
            before = line[:m.start()]
            toks = list(_SOURCE_TOKEN.finditer(before))
            numbered = [t for t in toks if t.group(2)]
            if _ENDPOINT_HINT.search(before):
                continue
            if numbered:
                token = numbered[-1].group(1)
            elif toks:
                token = toks[-1].group(1)
            else:
                continue
            hit = resolve_source(token)
            if hit is not None and hit.suffix == ".py":
                out.append((m.group(0), hit, int(m.group(1)), before))
    return out


def _span_verdict(spans: list[tuple[int, int, str]], line: int,
                  name: str | None) -> bool:
    """False when the anchor is mis-anchored: named symbol first, else any definition."""
    named = [s for s in spans if s[2] == name] if name else []
    return any(lo <= line <= hi for lo, hi, _n in (named or spans))


def anchor_span_report(text: str) -> tuple[list[tuple[str, Path, int]], list[str]]:
    """`(graded, mis_anchored)` for one doc: what the span rule read, and what it objects to.

    `mis_anchored` carries the span as the doc wrote it, which is the only
    spelling a reader can go and find.

    Two questions, in order. If the citing prose names a symbol that resolves to a
    definition in that file, the anchor must fall inside THAT symbol's span: the
    shipped rule only ever asked whether the number fell inside some definition,
    which is how a citation drifting from `_row_task_id` (5249-5261) into
    `_dependency_refusal` (1991-2119) stayed green — 1999 is inside *a* definition,
    just not the one its sentence named. A symbol the file no longer defines, and an
    anchor whose prose names no symbol, both keep the shipped question unchanged, so
    widening drops no case #2583 caught. Bare `:NNN` spans then join the graded set
    under the same two questions.
    """
    graded: list[tuple[str, Path, int]] = []
    bad: list[str] = []
    for span, hit, line in py_anchor_citations(text):
        spans = definition_spans(hit)
        if spans is None:
            continue
        graded.append((span, hit, line))
        # Judged per occurrence: the same span can be cited by two sentences and
        # only one of them may name a symbol, so all must agree.
        if not all(_span_verdict(spans, line, _symbol_before(text[max(0, i - 90):i]))
                   for i in _occurrences(text, span)):
            bad.append(span)
    for span, hit, line, prefix in bare_anchor_citations(text):
        spans = definition_spans(hit)
        if spans is None:
            continue
        graded.append((span, hit, line))
        if not _span_verdict(spans, line, _symbol_before(prefix)):
            bad.append(span)
    return graded, bad


#: The docs whose line anchors must each be graded against a symbol their own
#: citing sentence names, rather than against "inside SOME definition". Opt-in by
#: design: 192 anchors in 23 of the 36 architecture docs pass on the containment
#: fallback (#3580), so a corpus-wide rule is a 23-doc prose sweep and not a
#: guard — and the one doc that has already carried two drifted numbers through a
#: green suite is the one that starts paying for it. Extending the list stays the
#: scope call owed on #3580; #3652 settled only that the population the opt-in
#: leaves ungraded may not grow, which is `NAMED_SYMBOL_UNNAMED_CEILING` below.
NAMED_SYMBOL_RAIL_DOCS = ("measurement.md",)

#: No anchor in a rail doc may rest on the fallback. A non-zero value here would
#: mean the rail was opened with its own doc non-compliant.
NAMED_SYMBOL_UNNAMED_FLOOR = 0

#: #3652: a non-growth bound on the anchors the rail does NOT cover. Every doc
#: outside the rail is still graded by containment alone until #3580's scope call
#: is made, but the population that leaves ungraded is now counted, so a new bare
#: `path:NNN` citation reddens the suite instead of widening the pile. Measured
#: 2026-11-11 at 0309f72f: 188 `fallback_decision` rows whose `mode` is not
#: `"named"` — 163 distinct `path:NNN` spans across 23 of the 36 docs; the remaining
#: 13 contribute none, the rail doc `measurement.md` among them. Per doc, descending:
#:
#:   threat-model.md 39, autonomy-jobs.md 19, context-window.md 18,
#:   workers-jobs.md 18, guard-coverage.md 14, skills.md 13, djev.md 10,
#:   tools.md 10, autonomy.md 9, ambient-context-injection.md 7,
#:   background-runs.md 4, memory.md 4, research-pipeline.md 4, vllm.md 4,
#:   arch-review.md 2, authority-surfaces.md 2, automod.md 2, qmd.md 2,
#:   retrieval.md 2, testing.md 2, browser-side-panel.md 1, mission-control.md 1
#:
#: Re-measured 2026-11-15 at c180665f for the line below, and that census is what the
#: 187 is made of: 22 docs, not 23 — `editing-safeguards.md`'s 3 are gone and
#: `autonomy.md` is 6 -> 9, both moved by other rounds' doc edits since 2026-11-11, and
#: `skills.md` 14 -> 13. The per-doc list above is prose and no node grades it; the
#: total is what the ceiling and the slack rail below compare against.
#:
#: The bound is one-way in what can move it — re-typing an anchor so its sentence names
#: the enclosing definition is the only way the population falls — but what to do about
#: the gap that leaves is ADVICE, not a requirement. This block used to say the
#: opposite, and #4266 deleted the equality arm that made that sentence a check: forcing
#: the constant down alongside every cleared anchor meant a document's own accuracy pass
#: had to edit THIS file to get cheaper, which no review of a document is allowed to do.
#: So a ceiling standing above the population is now the point, not an oversight: it is
#: what lets an accuracy pass land on its own. Looseness is advisory up to a rung and a
#: finding past it, and `test_the_fallback_ceiling_slack_stays_inside_its_bounded_rung`
#: is what forces the shrink — at `CEILING_SLACK_RUNG` of slack it reddens, and tells the
#: reader to clear the gap in a maintenance commit of its own rather than fold it into
#: whoever's doc review opened it.
#: `test_the_fallback_anchor_ceiling_is_shown_able_to_bite` is what re-measures it.
#: #4045 is the first commit to move it from the 2026-11-02 measurement: three
#: `threat-model.md` anchors that pointed at xdist worker sizing and at a lock
#: release now name `check_scope`, `run` and `rung_review`, which is 42 -> 39 for
#: that doc and 191 -> 188 for the corpus.
#: #4136 is the second commit to move it, and by exactly one: `architecture/index.md`
#: cited the desktop tools' non-chat refusal as `agent_mcp/main.py:553` with no symbol
#: beside it, and the sentence now reads `call_tool` at `agent_mcp/main.py:553` — the
#: enclosing `async def call_tool` opens at 489 — so the anchor is graded by that
#: definition's own span rather than by "inside SOME definition", and `index.md` is back
#: to contributing none. Measured in the tree this commit is in, not in the worktree it
#: was drafted in: `c180665f` gives 188, and `c180665f` with only this commit's
#: `architecture/index.md` applied gives 187, so the shrink is this edit's and not a
#: population that happened to move underneath it. That distinction is the point:
#: `test_the_fallback_anchor_ceiling_is_shown_able_to_bite` measures whatever tree it
#: runs in, so a number carried in from a draft tree is a guess about the promoted one.
NAMED_SYMBOL_UNNAMED_CEILING = 187


def fallback_decision(text: str) -> list[dict]:
    """Each graded anchor in `text` whose verdict the containment fallback decided.

    `anchor_span_report` is the shipped guard, and #3047 gave it the right rule
    (`_span_verdict` checks the named symbol's own span) but left its fallback
    open: `named_symbol` returns None unless an identifier sits within six
    non-word characters of the citation, and with no name the verdict degrades to
    "the line falls inside SOME definition". #3580's two drifts passed exactly
    that way — `eval/run_eval.py:2134` lands inside `print_failures`, and
    `scripts/automod/gate.py:1590` is the `def` line of `_green_full_tests_data`,
    which the doc never mentions — so a citation pointing at an unrelated
    function inside a long file was graded as fine by both nodes.

    One row per graded anchor, with how it was decided:

      * `mode` "named"    — the sentence named a symbol the file defines, and
        that symbol's own span decided the anchor (the strong verdict).
      * `mode` "mispicked" — it named something the file defines too, but not a
        definition enclosing the line; containment decided, which is the weaker
        verdict wearing the stronger one's label.
      * `mode` "unnamed"  — it named nothing, or nothing the file defines, so
        containment alone decided.

    A rail doc may contain none of the latter two. The docs outside the rail are
    what `NAMED_SYMBOL_UNNAMED_CEILING` bounds: `unnamed_anchor_rows` sums these
    rows corpus-wide and that sum is graded, while no doc outside the rail is
    graded anchor by anchor until #3580's scope call is made.
    """
    rows: list[dict] = []
    for span, hit, line in anchor_span_report(text)[0]:
        spans = definition_spans(hit) or []
        enc = sorted({n for lo, hi, n in spans if lo <= line <= hi})
        defs = {n for _lo, _hi, n in spans}
        named = {_symbol_before(text[max(0, i - 90):i])
                 for i in _occurrences(text, span)} - {None}
        picked = sorted(named & defs)
        rows.append({"span": span, "file": str(hit.relative_to(ROOT)), "line": line,
                     "enclosing": enc, "named": sorted(named), "named_defs": picked,
                     "mode": ("named" if picked and set(picked) <= set(enc) else
                              ("mispicked" if picked else "unnamed"))})
    return rows


#: The negative control's seam: a slug listed here is read as this text instead of
#: the bytes on disk. It exists because the corpus the ceiling grades is 36 files
#: under `architecture/`, which no test may write — so the one way to show a bound
#: refusing a corpus it does not hold is to hand the bound a corpus it does. The
#: control that uses it deletes its entry in a `finally`, the way
#: `test_the_rot_bound_is_shown_able_to_bite` removes its injected exemption, and
#: nothing else reads this dict.
_CEILING_SEEDED_DOCS: dict[str, str] = {}


def corpus_doc_texts() -> dict[str, str]:
    """Every architecture doc's text keyed by slug: the corpus the ceiling reads.

    Re-read through `_text` on every call, so the bound never prices a cached copy
    of a doc that has since moved. `_CEILING_SEEDED_DOCS` is the only seam, and a
    seed replaces one real doc's text rather than adding a doc of its own — the
    corpus's shape is `PATH_DOC_SLUGS`, and a phantom slug would be a second
    surface the shipped guards have never seen.
    """
    docs = {slug: _text(slug) for slug in PATH_DOC_SLUGS}
    extra = sorted(set(_CEILING_SEEDED_DOCS) - set(docs))
    assert not extra, (
        f"{extra} seeded into a corpus with no such doc: a seed may only replace a "
        "doc the ceiling already reads, never invent one")
    docs.update(_CEILING_SEEDED_DOCS)
    return docs


def unnamed_anchor_rows(docs: dict[str, str] | None = None) -> list[tuple[str, dict]]:
    """`(slug, row)` for every architecture-doc line anchor the fallback decided.

    One entry per graded anchor whose `fallback_decision` mode is not `"named"` —
    the `unnamed` and `mispicked` halves together, since both reached their verdict
    by containment and both are what #3580's two drifts passed on. The slug travels
    with the row because a corpus total that cannot say which doc grew cannot tell
    an author where to fix it. `docs` defaults to the corpus on disk
    (`corpus_doc_texts()`); the argument is the seam the negative control uses.
    """
    if docs is None:
        docs = corpus_doc_texts()
    return [(slug, row)
            for slug in sorted(docs)
            for row in fallback_decision(docs[slug])
            if row["mode"] != "named"]


def unnamed_anchor_ceiling_report(rows: list[tuple[str, dict]]) -> str:
    """The text the ceiling raises: the three numbers, every offender, then the fix.

    Shaped on `test_the_stale_population_is_at_or_under_its_bound_and_names_every_offender`:
    the count against the bound, one line per doc in descending order with each span
    spelled as the doc wrote it, then what to write instead, then what to do about the
    gap. Every doc is listed rather than only the one that tipped the total, because
    nothing here knows which doc was edited — an author told "193 against 192" with no
    span has to go and re-measure the corpus themselves.

    #4424 added the second line, the one that states population, ceiling and slack
    together. The headline sentence was always the population and the bound, so on a
    corpus under the ceiling the one number a reader could not get from this text was
    HOW LOOSE it is — and looseness is exactly what #4266 set free when it deleted the
    equality arm, while this function stayed reachable only from a failing assert's
    message, so a bound 40 anchors above the corpus printed nothing anywhere. The
    slack line is what `test_the_ceiling_report_states_its_three_numbers_when_green`
    reads on the green path, and what the slack rail pastes in
    when it reddens, so the reader of that failure never has to count anything.

    The closing instruction is advice, not an order, for the reason the constant's own
    comment now gives: #4266 removed the check that made a doc edit owe a change to this
    file, so the shrink is recorded by the slack line and compelled by the rung, not by
    whoever happens to be clearing an anchor.
    """
    by_doc: dict[str, list[dict]] = {}
    for slug, row in rows:
        by_doc.setdefault(slug, []).append(row)
    body = "".join(
        f"  {slug} — {len(entries)} anchors, {len(spans)} distinct: "
        + ", ".join(f"`{s}`" for s in spans) + "\n"
        for slug, entries in sorted(by_doc.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        for spans in [sorted({e["span"] for e in entries})])
    slack = NAMED_SYMBOL_UNNAMED_CEILING - len(rows)
    return (
        f"{len(rows)} architecture-doc line anchors rest on the containment "
        f"fallback against a ceiling of {NAMED_SYMBOL_UNNAMED_CEILING}:\n"
        f"population {len(rows)}, ceiling {NAMED_SYMBOL_UNNAMED_CEILING}, slack {slack}.\n"
        + body
        + "Each anchor above cites a line with no symbol beside it, so the only "
        "verdict that could be reached was \"the line falls inside SOME definition\" "
        "— which is how both of #3580's drifts stayed green. Write the enclosing "
        "definition's name beside the citation (`main` at `eval/run_eval.py:2947`, "
        "not the bare span) so that symbol's own span grades it. That re-typing is "
        "the whole of a clear, and the slack line above is what records it: lowering "
        "NAMED_SYMBOL_UNNAMED_CEILING as you clear is advice about keeping the bound "
        "honest, not a requirement of this commit — "
        "`test_the_fallback_ceiling_slack_stays_inside_its_bounded_rung` is what compels "
        "the shrink, in a maintenance commit of its own, once the gap passes "
        f"{CEILING_SLACK_RUNG}.")


@pytest.mark.parametrize("slug", PATH_DOC_SLUGS)
def test_every_line_anchor_in_an_architecture_doc_lands_inside_a_definition(slug):
    """Clause 1 and clause 4 (#2583): a line anchor is graded on its span, over
    the whole corpus.

    Parameterized over `PATH_DOC_SLUGS` — the same `ARCH.glob("*.md")` the
    command sweep and the resolution node read, with `ARCH_DOC_SURFACE` as its
    vacuity guard — and not over `NEW_DOCS`: #2583's own two instances were in
    the threat model, but the defect is a citation written anywhere, and the
    sweep that found the corpus's other mis-anchors ran over the glob while the
    resolution node's own widening (#2582) had already made the glob the path
    surface. A doc written tomorrow is graded the moment it lands.
    """
    text = _text(slug)
    owned = py_anchor_citations(text)
    graded, bad = anchor_span_report(text)
    assert graded or not owned, (
        f"{slug} cites {owned} — `path:NNN` spans whose files are present and "
        "Python — and the span rule graded none of them. An extraction that "
        "matched nothing would pass this node for free, which is the failure "
        "every extractor-proof in this file exists to prevent")
    # The one skip the rule takes, bounded per doc. The first gate refused the
    # `graded + unparsable == owned` version of this: partitioning the same list
    # two ways cannot fail, so it graded nothing while reading like a check. This
    # one can: a cited file that stops parsing (moved, renamed, or turned into a
    # template) lands here rather than passing through `anchor_span_report`'s
    # `continue`.
    unparsable = unparsable_py_citations(text)
    assert not unparsable, (
        f"{slug} cites {[s for s, _p, _l in unparsable]}, which resolve to `.py` "
        "files that do not parse, so no span of theirs is knowable and the rule "
        "graded none of them")
    assert not bad, (
        f"{slug} anchors {len(graded)} citations into parseable Python and "
        f"{len(bad)} of them fail the span rule — outside every definition in "
        f"the file, or outside the definition their own sentence names: "
        f"{sorted(bad)}. A line number smaller than the file's line count is "
        "not an anchor — it is a pointer into whatever comment, docstring or "
        "blank line happens to be at that offset, and the next edit to the file "
        "moves the thing the sentence meant without moving the number.")


def test_the_anchor_span_sweep_grades_the_corpus_not_a_named_few():
    """Clause 4's own proof: the surface the sweep reads is the glob, the glob
    has a size, and the anchors it grades are a surface, not an accident.

    A parametrize over a glob collects no id at all when the glob finds nothing,
    so the sweep needs a count beside it — the same reason `ARCH_DOC_SURFACE`
    exists for the command half and `test_the_path_surface_is_the_whole_corpus_the_vacuity_number_holds`
    exists for the resolution half. This node re-reads the glob rather than
    trusting that the other node ran.
    """
    on_disk = [p.name for p in sorted(ARCH.glob("*.md"))]
    assert on_disk == PATH_DOC_SLUGS and len(on_disk) == ARCH_DOC_SURFACE, (
        f"the span sweep reads {PATH_DOC_SLUGS} while the glob has {on_disk} and "
        f"the pinned surface is {ARCH_DOC_SURFACE}")
    graded, per_doc = [], {}
    for slug in PATH_DOC_SLUGS:
        g, _bad = anchor_span_report(_text(slug))
        graded += g
        per_doc[slug] = len(g)
    assert len(graded) >= ANCHOR_GRADED_FLOOR, (
        f"the sweep graded only {len(graded)} line anchors "
        f"({per_doc}); the corpus measured 140 when this rule shipped, so this is "
        "anchors going unread — a path that stopped resolving, or a rename — not "
        "a clean corpus")
    read_by = {slug for slug, n in per_doc.items() if n}
    assert len(read_by) >= 15, (
        f"only {sorted(read_by)} contribute graded anchors: a sweep that reads "
        "one doc's anchors and skips the rest is the #1699 shape #2582 was filed "
        "against")
    # One-directional on purpose. `_CITATION` sees a subset of what a plain regex
    # does — it refuses a bare `entity_naming.py:871` for want of a directory and
    # a citation into a tree this box cannot read — so the surplus is the
    # extractor's known silence, recorded on the item, not this node's subject.
    # What the comparison does catch is the extractor inventing an anchor no doc
    # spelled, which would make the sweep grade a sentence nobody wrote.
    #
    # TWO legs, never one sum. The sweep grades two spellings, and one
    # `probe >= graded` over both lets a surplus in one family pay for a deficit in
    # the other: this round's first attempt added the continuation count to the same
    # sum, and measured at the head the review graded (`f5bf5e7a`) `_ANCHORISH_PY`
    # alone saw 196 spellings against 189 graded path anchors while the continuation
    # term supplied 106 against 20 — so the combined 302 >= 209 passed on the term the
    # same diff had just added, which is the masking the review caught. Each family is
    # now covered only by a probe of that family, so neither borrows the other's
    # surplus. (Both counts have moved since that head: converting two continuation
    # ranges below made them 196/189 and 108/22, and the sum 304 >= 211.)
    #
    # The two families are the extractor's own shapes, not a split I chose:
    # `cited_citations` returns the span stripped of its backticks and
    # `bare_anchor_citations` returns the `:NNN` code span WITH them, so a leading
    # backtick is the discriminator the two functions ship with — and the
    # classification itself is asserted below, so mislabelling a span cannot
    # quietly move a graded anchor from the short leg to the long one.
    docs = [_text(slug) for slug in PATH_DOC_SLUGS]
    spelled = [g for g in graded if not g[0].startswith("`")]
    continued = [g for g in graded if g[0].startswith("`")]
    mislabeled = [g[0] for g in continued if not re.fullmatch(r"`:\d+`", g[0])]
    assert not mislabeled, (
        f"{mislabeled} was classified as a continuation without being a bare "
        "`:NNN` code span, so the two legs below grade families the extractor does "
        "not actually return")
    py_probe = sum(len(_ANCHORISH_PY.findall(t)) for t in docs)
    cont_probe = sum(len(_ANCHORISH_CONTINUATION.findall(t)) for t in docs)
    assert py_probe >= len(spelled), (
        f"the independent probe counts {py_probe} `.py:NNN` spellings in the corpus "
        f"while the extractor graded {len(spelled)} path-anchored citations of them")
    # This leg is not the mislabel assertion above in another form, and the
    # difference is what it is for. `bare_anchor_citations` walks the `:NNN` spans a
    # doc spells and appends AT MOST ONE entry per span, breaking on the first path
    # the sentence named — so the day that `break` moves outside the inner loop, or a
    # refactor appends per candidate, the graded list outgrows the spelled list while
    # every entry is still a well-formed `` `:N` ``. The format check cannot see that;
    # a count against a probe of the same spelling can, and 22 graded continuations
    # against 108 spelled spans is the slack it is measuring.
    assert cont_probe >= len(continued), (
        f"the independent probe counts {cont_probe} `:NNNN` code spans in the "
        f"corpus while the extractor graded {len(continued)} of them — the sweep is "
        "grading an anchor more times than any doc spelled it")
    # The skip `definition_spans` is allowed, bounded. The per-doc identity makes
    # an unparsable citation visible; this makes it a failure, because an anchor
    # into a file that no longer parses is an anchor into nothing — the same loss
    # #2582 was filed over when a whole root went unread. Zero was measured when
    # the rule shipped, over all 140 owned anchors.
    unparsable = [f"{slug}:{span}" for slug in PATH_DOC_SLUGS
                  for span, _p, _l in unparsable_py_citations(_text(slug))]
    assert not unparsable, (
        f"these `.py` citations resolve but do not parse, so nobody grades them: "
        f"{unparsable}. Either the target moved, was renamed, or became a "
        "template that never parses — re-point it or say so here in words.")


#: Three anchors the corpus really carried, each paired with the line this round
#: re-pointed its sentence to. These are the fixture for the two nodes below: a
#: pair invented for the occasion proves the rule fires on the invention, which
#: is not a claim about the corpus.
#:
#:   * `agent_mcp/facts.py:104` — the comment block above `_OPPOSING_PAIRS`,
#:     cited by `memory.md` for `_detect_contradictions_sync`, which is at `:430`.
#:   * `app/paths.py:100` — a comment line, cited by `measurement.md` for
#:     `EVAL_BASELINES_DIR`, which is at `:121`.
#:   * `tests/test_backlog_dedupe.py:58` — the blank line above the `EXISTING`
#:     fixture tuple, which the `dedupe`-row claim in `djev.md` is about.
REAL_WRONG_ANCHORS = (
    ("agent_mcp/facts.py", 104, 430),
    ("app/paths.py", 100, 121),
    ("tests/test_backlog_dedupe.py", 58, 59),
)


def test_the_span_rule_is_shown_able_to_fail_on_anchors_the_corpus_wrote():
    """Clause 2: the rule is shown able to fail, on anchors the corpus actually
    wrote, and each pair is first asserted on the AST.

    The order matters. A pair asserted only through the report could be green
    because the rule works or because the file moved under it and both numbers
    now sit where the rule likes them; so the wrong line is checked to be
    outside every span and the right line inside the span of the symbol the
    citing sentence names, and only then does the report get asked. And the
    #2583 repro is asserted here too, from the other side: the resolution node's
    own predicate (`n_lines >= line`) passes every one of these numbers, which is
    exactly why this second question had to be added.
    """
    for rel, wrong, right in REAL_WRONG_ANCHORS:
        spans = definition_spans(ROOT / rel)
        assert spans is not None, f"{rel} stopped parsing; the pair is ungradeable"
        inside = [(lo, hi, name) for lo, hi, name in spans if lo <= wrong <= hi]
        assert inside == [], f"{rel}:{wrong} is now inside {inside}, not a fixture"
        assert any(lo <= right <= hi for lo, hi, _ in spans), (
            f"{rel}:{right} is outside every definition, so the 'good' half of "
            "this pair proves nothing")
        n_lines = len((ROOT / rel).read_text(encoding="utf-8").splitlines())
        assert wrong < n_lines and right < n_lines, (
            f"{rel} has {n_lines} lines; the resolution node would report one of "
            f"{wrong}/{right} and the comparison below is not the one #2583 made")

        bad_text = f"the decision is at `{rel}:{wrong}`\n"
        graded, bad = anchor_span_report(bad_text)
        assert graded, f"`{rel}:{wrong}` was never graded, so it cannot be reported"
        assert bad == [f"{rel}:{wrong}"], (
            f"the corpus wrote `{rel}:{wrong}` and the span rule passed it: {bad}")

        good_text = f"the decision is at `{rel}:{right}`\n"
        graded_ok, bad_ok = anchor_span_report(good_text)
        assert graded_ok and bad_ok == [], (
            f"the re-pointed `{rel}:{right}` is reported ({bad_ok}), so the rule "
            "is not reading spans")


def test_the_span_rule_stops_short_of_a_wrong_anchor_that_lands_on_a_definition():
    """The boundary of this rule, pinned rather than left to be rediscovered.

    #2583's two founding instances are NOT anchors this rule can catch, and a
    green corpus must not be read as if it were: `guardian.py:2147` was the head
    of `def main()` and `:689` the head of `evaluate_liveness`, so each number
    sat inside a definition and the span rule was silent on it. #2846 then added
    lines above both, which is exactly the drift the assertions below exist to
    notice. Same
    for `app/desktop_lease.py:89` (`grant`, the human's side) against `:123`
    (`agent_may_act`, the decision a turn crosses). Telling one `def` from the
    one a threat row means is the name-proximity half of the item, which triage
    ruled unsatisfiable as written — a threat-table cell is prose that never
    names a symbol, so that rule would refuse `architecture/threat-model.md`'s
    own corrected cells — and which #3047 shipped narrowly: the named-symbol
    comparison applies only where the sentence's own typography supplies a
    backticked identifier, so a table cell naming a path and nothing else is
    still graded by containment alone.

    So this node asserts the silence. It pins the same four DEFINITIONS #2583
    was filed with, read out of the tree rather than remembered, and it is what
    a later reader needs to know before trusting "every anchor is graded". The
    guardian half carries a doc cite too: `architecture/threat-model.md`'s T-26
    cell points at `evaluate_liveness`, so moving that head moves the row.
    """
    guardian, lease = ("agent-services/guardian/guardian.py", "app/desktop_lease.py")
    heads: dict[str, dict[str, int]] = {}
    for rel in (guardian, lease):
        spans = definition_spans(ROOT / rel)
        assert spans is not None, f"{rel} stopped parsing; the boundary is ungradeable"
        heads[rel] = {name: lo for lo, _hi, name in spans}
    # Both heads re-pointed by #3019, which added a reconciliation method to
    # `Guardian` and two module constants above it: 2179 → 2317 and 702 → 713.
    # Re-pointed again by #3109, which added the module-level `_shadow_alert_body`
    # (50 lines, above `evaluate_liveness`) and the data-root leg of
    # `_runtime_data_incident` (55 more, between the two): 2317 → 2422 and 713 → 763.
    # And again by #3106, which added the two tripwire title constants and the
    # `_tripwire_still_open` comment (both above `evaluate_liveness`: 763 → 789) and
    # the tripwire clear-condition predicates, `_seal_measured_incident` and the
    # retraction the tripwires' own ticks call (all below it, above `main`:
    # 2422 → 2610, net of the 20-line tail `_seal_measured_incident` took out of
    # `reconcile_stranded_alert`). And again by #3132, which added the
    # `VAULT_SNAPSHOT_ALERT_TITLE` constant with its 6-line comment and the
    # `_vault_snapshots_checked_at` counter with its 3-line one (both above
    # `evaluate_liveness`: 789 → 800, and `architecture/threat-model.md`'s T-26 cell
    # re-pointed with it) and the 70-line `_vault_snapshot_stream` method plus the
    # two docstring lines plus the call it gained (73 more, between the two):
    # 2610 → 2694. Nothing else moved them, which is the point of
    # pinning a definition head at all — a change that shifts a cited line has to say
    # so here first.
    # 2694 → 2763, and `evaluate_liveness` 800 → 846 with it (#3124). Three blocks of
    # prose and constants, no code moved: +46 lines at :159 (the shadow-only title and the
    # set the all-clear walks — above the method, which is why THAT one moves too), +13 at
    # :1800 (the title chosen at the one raise site) and +10 at :1880 (the walk itself). So
    # 800 + 46 = 846, and 2694 + 46 + 13 + 10 = 2763. Re-check against the tree rather than
    # against this arithmetic: `git diff <base> <head> -- agent-services/guardian/guardian.py
    # | grep '^@@'` must show exactly those three hunks, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # must print 846 and the current `main` head below.
    # 2763 → 2782 was #3149 (one hunk inside `_vault_snapshot_stream`); 2782 → 2802 is
    # #3154: one hunk, +20 lines at :2032 inside `_pause_workers` — the owner check and
    # the resolved sink — which is again below `evaluate_liveness` and above `main`, so
    # again only `main` moves. Same re-check as above: `git diff <base> <head> --
    # agent-services/guardian/guardian.py | grep '^@@'` shows that one hunk and nothing
    # else.
    # 2802 → 2825 AND 846 → 869 is #3171: two hunks, `@@ -658,7 +658,10 @@` (+3, the
    # comment on the state that now also carries the age bound) and
    # `@@ -711,13 +714,33 @@` (+20, the `REPLAY_AGED` branch and its docstring), both
    # inside `_recover_infra` / `_recovery_body` — above `evaluate_liveness`, so BOTH
    # heads move by the same +23, which is why this node is the one that notices.
    # `architecture/threat-model.md`'s T-26 cell moved with the second of them.
    # 2825 → 2829 is #3184: one hunk, `@@ -1684,8 +1684,12 @@` (+4, the alert body
    # naming the beat file beside the commit as the evidence it weighed), inside
    # `_vault_snapshot_stream` — below `evaluate_liveness` and above `main`, so
    # only `main` moves. Re-check as before: `git diff <base> <head> --
    # agent-services/guardian/guardian.py | grep '^@@'` shows that one hunk only.
    # 2829 → 2839 is #3208: two hunks, `@@ -1808,11 +1808,21 @@` (+10 — the comment block
    # explaining that the stray move's destination is now resolved for the tree that was
    # scanned instead of passed in as `policy.DATA_ROOT`, plus the refusal branch those
    # words describe) and `@@ -1821,7 +1831,7 @@` (+0, the same alert body re-worded to name
    # the resolved root), both inside `_runtime_data_incident`. Below `evaluate_liveness` and
    # above `main`, so again only `main` moves, by exactly +10. Same re-check: `git diff
    # <base> <head> -- agent-services/guardian/guardian.py | grep '^@@'` shows those two
    # hunks and nothing else, and `grep -n '^    def evaluate_liveness\|^def main'
    # agent-services/guardian/guardian.py` still prints 869 with 2839 below it.
    # 2839 → 2942 AND 869 → 879 is #3210: two hunks, `@@ -207,6 +207,16 @@` (+10, the
    # arrivals alert title and the comment on why it must not share the shadow heading) and
    # `@@ -1801,6 +1811,99 @@` (+93, the data-root arrivals measure/alert/retract block inside
    # `_runtime_data_incident`). The first is above `evaluate_liveness`, the second below it
    # and above `main`, so `evaluate_liveness` moves by +10 and `main` by the whole +103 —
    # which is why this node, and not a per-method one, is where a new hourly leg gets
    # noticed. `architecture/threat-model.md:145`'s T-26 cell cites the `evaluate_liveness`
    # head and moved in the same commit. Re-check as before: `git diff <base> <head> --
    # agent-services/guardian/guardian.py | grep '^@@'` shows those two hunks and nothing
    # else, and `grep -n '^    def evaluate_liveness\|^def main'
    # agent-services/guardian/guardian.py` prints 879 with 2942 below it.
    # 2942 → 2946 is `38a2599c` (the Services tab's GPU power switch): two hunks,
    # `@@ -877,6 +877,9 @@` (+3 — the `gpu_off = speak.gpu_off_programs(...)` read and
    # the two comment lines above it, INSIDE `evaluate_liveness` and below its `def`,
    # which is why that head stays at 879) and `@@ -938,8 +941,9 @@` (+1, the
    # `intentional_stop=` flag widened with `or program in gpu_off`, also inside
    # `evaluate_liveness`, whose span is 879-974). Both are above `main`, so only
    # `main` moves, by exactly +4. Re-check as before: `git diff
    # <base> <head> -- agent-services/guardian/guardian.py | grep '^@@'` shows those
    # two hunks and nothing else, and `grep -n '^    def evaluate_liveness\|^def main'
    # agent-services/guardian/guardian.py` prints 879 with 2946 below it.
    # 2946 → 2990 AND 879 → 923 is #3481: four hunks, every one of them ABOVE
    # `evaluate_liveness` — `@@ -182,8 +182,23 @@` (+15: the re-worded shadow heading with its
    # #3481 comment, and the new `RUNTIME_DATA_SHADOW_ALERT_TITLES_RETIRED` tuple),
    # `@@ -193,8 +208,8 @@` (+0, two comment lines re-worded to point at that tuple),
    # `@@ -205,7 +220,8 @@` (+1, one more comment line about the same tuple) and
    # `@@ -356,30 +372,58 @@` (+28, `_shadow_alert_body` printing the measured ROWS beside the
    # measured bytes, so an 81,920-byte zero-row file is never called 0 bytes). Nothing moved
    # between the two heads or below `main`, so BOTH heads move by the same +44: 879 + 44 =
    # 923 and 2946 + 44 = 2990 — which is again why this node, and not a per-method one, is
    # where a new hourly-leg heading gets noticed. `architecture/threat-model.md:145`'s T-26
    # cell cites the `evaluate_liveness` head and moves in the same commit. Re-check as
    # before: `git diff <base> <head> -- agent-services/guardian/guardian.py | grep '^@@'`
    # shows those four hunks and nothing else, and `grep -n
    # '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py` prints 923
    # with 2990 below it.
    # #3577 rewrote the shadow-alert paragraph in place, and the heads stayed at 923
    # and 2990 because the rewrite was written line-count neutral on purpose: the new
    # node below now checks the DOC's number against the file directly, so a future
    # round that nets lines here is caught by that node instead of by this chain.
    # 2990 → 3002 is #3603: ONE hunk, `@@ -2070,8 +2070,20 @@` (+12 — the comment block
    # on why the all-clear may claim only what the scan measured, plus the re-worded
    # `shadow_note` it replaces), inside `_runtime_data_incident`. Below
    # `evaluate_liveness` and above `main`, so only `main` moves, by exactly +12, and
    # `architecture/threat-model.md`'s T-26 cell — which cites the `evaluate_liveness`
    # head, still 923 — does not move. This is the case #3577's closing note pointed at:
    # the round that netted lines inside the shadow block is caught HERE, on this
    # literal, and `test_threat_model_t_26_cites_the_guardian_head_the_live_file_actually_has`
    # stayed green untouched because the head the doc cites did not move. Re-check as
    # before: `git diff <base> <head> -- agent-services/guardian/guardian.py | grep '^@@'`
    # shows that one hunk and nothing else, and `grep -n
    # '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py` prints
    # 923 with 3013 below it.
    # 3002 → 3013 is #3628: ONE hunk, `@@ -2017,12 +2017,23 @@` (+11 — the comment on why
    # the alert hands the daily-note writer the root it measured, plus the
    # `measured_root=shadow_root` keyword it replaces a line of), inside
    # `_runtime_data_incident`. The same shape as #3603 one round later: below
    # `evaluate_liveness` and above `main`, so only `main` moves, by exactly +11, and
    # `architecture/threat-model.md`'s T-26 cell — which cites the `evaluate_liveness`
    # head, still 923 — does not move with it.
    # 3013 → 3030 is #3502: the same shape a third time. Four hunks, all below
    # `evaluate_liveness` and above `main` — `@@ -475,7 +475,7 @@` (0), the two inside the
    # class that replace `_tripwire_is_clear`'s 58-line body with the wrappers delegating
    # to the module-level function (−58 +2, and +2 in the `_retract_tripwire_alert` call),
    # and `@@ -2944,6 +2888,79 @@` putting `tripwire_is_clear` itself (the 73 lines) between
    # the last method and `def count_kg_rows`. Net +17, so `main` alone moves and
    # `evaluate_liveness` holds :923 — which is the whole reason the lifted function sits
    # below the class and not in the imports, where #3502's first attempt put it at :430
    # and pushed this head off its own citation.
    # 3030 → 3154 is #3584: the same shape a fourth time, and the biggest of them, because
    # it puts TWO new report-only legs inside `_runtime_data_incident` (the departures half
    # of the arrivals journal, and the stray-quarantine ledger reconciliation) at
    # `@@ -1952,6 +1956,110 @@`, adds the `departed` accumulator at `@@ -1876,6 +1876,10 @@`,
    # takes the return value of the baseline write at `@@ -1912,8 +1916,8 @@`, and puts the
    # two new alert headings at module level at `@@ -2888,6 +2996,22 @@` — BELOW the class,
    # beside `tripwire_is_clear`, rather than beside their siblings at :170 and :234, which
    # is precisely #3502's lesson: a heading added above :923 would move the head T-26
    # cites. Four hunks, all between the two anchors, net +124 (126 added, 2 removed), and
    # `evaluate_liveness` holds :923 — the assert below is the one that would have caught it,
    # and `test_threat_model_t_26_cites_the_guardian_head_the_live_file_actually_has` stayed
    # green untouched. No document cites `main`'s number: `git grep -n ':3030'` across the
    # vault's knowledge tree answers nothing, so this literal is the only citation and this
    # comment is the whole re-point.
    # 3154 → 3294 AND 923 → 1021 is #3424: FOUR hunks, net +140, and the first of them
    # to move BOTH heads — which is why `architecture/threat-model.md`’s T-26 cell, citing
    # the `evaluate_liveness` head, is re-pointed in the same commit (clause 5).
    # 3154 → 3294 AND 923 → 1021 is #3424: FOUR hunks, net +140, and the first of them
    # to move BOTH heads — which is why `architecture/threat-model.md`'s T-26 cell, citing
    # the `evaluate_liveness` head, had to be re-pointed in the same commit (clause 5).
    # Two hunks are ABOVE `evaluate_liveness`: `@@ -31,6 +31,7 @@` (+1, `import hashlib` for
    # the set digest) and `@@ -233,6 +234,103 @@` (+97: `ARRIVALS_BOARD_NAME_CAP`,
    # `ARRIVALS_TITLE_DIGEST_CHARS` and the `arrivals_alert_title` builder that makes an
    # arrivals heading carry its finding names) — +98 between them, so 923 + 98 = 1021.
    # Unlike #3502 and #3584, which put their new material BELOW the class precisely to spare
    # this citation, #3424 cannot: its heading constants and their builder belong beside their
    # siblings at :234, so the T-26 row moves and is re-pointed in this commit.
    # Two more hunks are inside `_runtime_data_incident` — `@@ -1934,11 +2032,28 @@` (+17: the
    # heading is built from the findings before the alert, and the headings this incident may
    # be standing under are recorded) and `@@ -1949,12 +2064,37 @@` (+25: the all-clear walks
    # that list instead of the one constant, so a name-carrying heading reaches a cleared
    # line) — between the anchors, so `main` takes a further +42 on top of the +98:
    # 3154 + 140 = 3294. Re-check as before: `git diff <base> <head> -- agent-services/
    # guardian/guardian.py | grep '^@@'` shows those four hunks and nothing else, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # prints 1021 with 3294 below it.
    # The T-26 row moved with the second of those two numbers (`architecture/threat-model.md`
    # :145 cites :1021 now); its half of the pair is pinned by its own node below,
    # `test_threat_model_t_26_cites_the_guardian_head_the_live_file_actually_has`, so
    # re-pointing one and not the other fails that pair.
    # 3294 → 3304 is #3792: ONE hunk, `@@ -2367,8 +2367,18 @@` (11 added, 1 removed, net
    # +10) — the all-clear's `resolve` loop handing the daily-note writer the root it
    # measured, so a `cleared:` line can say which root it speaks for. The hunk sits inside
    # `_runtime_data_incident`, the same window #3584 and #3424 chose for exactly this
    # reason, so `evaluate_liveness` keeps :1021 and `architecture/threat-model.md`'s T-26
    # row does not move with it. Re-check: `git diff <base> <head> -- agent-services/
    # guardian/guardian.py | grep '^@@'` answers that one hunk and nothing else, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # prints 1021 with 3304 below it.
    # 3304 → 3315 is #3795: THREE hunks, `@@ -1761,7 +1761,11 @@` (+4) and
    # `@@ -1851,7 +1855,11 @@` (+4) and `@@ -2467,7 +2475,10 @@` (+3), 14 added and 3 removed
    # for a net +11 — each one replacing a published `/usr/bin/python3 <module file> <verb>`
    # line in an alert body with `policy.published_watchdog_script(...)` plus the comment
    # naming the dead command in `memory/2026-11-04.md` it replaces. They sit inside
    # `check_vault`, `_vault_snapshot_stream` and `check_data` — the window between the two
    # anchors, below `evaluate_liveness` and above `main` — so `evaluate_liveness` keeps
    # :1021, `architecture/threat-model.md`'s T-26 row does not move, and `main` takes the
    # whole +11. Re-check: `git diff <base> <head> -- agent-services/guardian/guardian.py |
    # grep '^@@'` answers those three hunks and nothing else, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # prints 1021 with 3315 below it.
    # 3315 → 3362 is #3882: FOUR hunks, net +47 (54 added, 7 removed), and the first of
    # them — `@@ -110,12 +110,12 @@`, the constant's comment rewritten to reverse #3132's
    # "the next fresh reading is simply quiet" — is the only one ABOVE `evaluate_liveness`
    # and it is 12 lines replacing 12, which is why `evaluate_liveness` keeps :1021 and
    # `architecture/threat-model.md`'s T-26 row does not move. The other three
    # (`@@ -1801,6 +1801,10 @@` +4, `@@ -1835,6 +1839,42 @@` +36, `@@ -1864,7 +1904,14 @@` +7)
    # are the docstring line, the fresh-reading `resolve` branch and the `coalesce=True`
    # keyword, all inside `_vault_snapshot_stream` — the window between the two anchors — so
    # `main` takes the whole +47. Re-check: `git diff <base> <head> -- agent-services/guardian/guardian.py |
    # grep '^@@'` answers those four hunks and nothing else, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # prints 1021 with 3362 below it.
    # 3362 → 3552 is the 2026-11 guardian review's fixes (F1-F5, F8): every hunk in
    # `agent-services/guardian/guardian.py` is below `evaluate_liveness` and above `main`
    # (the new class defaults and probe-streak helpers sit after `evaluate_liveness` on
    # purpose), so `evaluate_liveness` keeps :1021, the T-26 row does not move, and `main`
    # takes the whole +190. 3552 → 3650 is that review's second pass (refused-revert
    # settle, resume bookkeeping, flapping-settle warning), again all below
    # `evaluate_liveness`.
    # 3650 → 3785 AND 1021 → 1035 is #4360: FOUR hunks, net +135 (138 added, 3 removed).
    # Unlike the four above it, the FIRST one is above `evaluate_liveness` —
    # `@@ -118,6 +118,20 @@`, +14, the `DATA_TRIP_SNAPSHOT_AGE_TITLE` constant and its
    # comment landed between `VAULT_SNAPSHOT_ALERT_TITLE` and `RETIRED_ALERT_TITLES`
    # because that is the block every other alert title lives in — so this is the round
    # that moves the T-26 row: `evaluate_liveness` goes 1021 → 1035 and
    # `architecture/threat-model.md`'s T-26 cell is re-pointed in the same commit. The
    # other three (`@@ -2696,18 +2710,31 @@` +13, `@@ -2720,6 +2747,10 @@` +4,
    # `@@ -2772,6 +2803,110 @@` +107) are inside `check_data` and the two new methods after
    # it, so `main` takes +135 in total. Re-check: `git diff <the round's base> <its
    # landing commit> -- agent-services/guardian/guardian.py | grep '^@@'` answers those
    # four hunks and nothing else, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # prints 1035 with 3785 below it.
    # 3785 → 3791 is #4255: ONE hunk, `@@ -2796,10 +2796,16 @@`, 10 added and 4 removed
    # for a net +6 — the `check_data` alert body's clear line replaced by
    # `self.data.clear_command` plus the comment naming the two different commands one
    # 2026-11-18 trip had printed for the same incident (`…/bin/vaultwatch.py clear` in
    # the marker, `datawatch.py clear` in the body). The hunk is inside `check_data`, in
    # the window between the two anchors and below `evaluate_liveness`, so
    # `evaluate_liveness` keeps :1035, the T-26 row does not move, and `main` takes the
    # whole +6. Re-check: `git diff <base> <head> -- agent-services/guardian/guardian.py
    # | grep '^@@'` answers that one hunk and nothing else, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # printed 1035 with 3791 below it then; #4368 moved `main` again, below.
    # 3791 -> 3826 is #4368: TWO hunks in `check_vault` and TWO in `check_data`, net
    # +35 (the `TripSupersededByClear` arms at both trip sites, the widened second
    # `trip()` catch, and the #3154 holder-kind docstring line that claimed
    # `datawatch.py` prints no resume curl — it does now). `evaluate_liveness` is above
    # every hunk and keeps :1035, so the T-26 row in the vault threat model still points
    # at a real line and nothing in `knowledge/` needs re-pointing; this number is
    # re-derivable with the command in the docstring below, which printed 1035 with 3826
    # under it then; #4454 moved `main` again, below.
    # 3826 -> 3848 is #4454: TWO hunks, `@@ -1992,6 +1992,19 @@` +13 and
    # `@@ -2797,6 +2810,15 @@` +9, 22 added and 0 removed — the `vault_trip_abandoned` and
    # `data_trip_abandoned` ledger bookings, one in each trip site's
    # `TripSupersededByClear` arm (the arms #4368 put there). Both are inside `check_vault`
    # and `check_data`, so both sit below `evaluate_liveness` and above `main`:
    # `evaluate_liveness` keeps :1035, the T-26 row does not move, no `knowledge/` note needs
    # re-pointing, and `main` takes the whole +22. Re-check:
    # `git diff <base> <head> -- agent-services/guardian/guardian.py | grep '^@@'` answers
    # those two hunks and nothing else, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # prints 1035 with 3848 below it.
    # 3848 -> 4046 AND 1035 -> 1035 is #4569: FOUR hunks, 199 added and 1 removed for a
    # net +198, and the first is `@@ -39,7 +39,7 @@` — `datetime` gaining `timezone`, the
    # one line the leaf's notAfter is compared against — which replaces a line rather than
    # adding one, so it moves nothing. The other three are the round's own and all sit in
    # the window between the two anchors: `@@ -1857,6 +1857,151 @@` (+145, `check_cert_expiry`
    # and its two helpers, seated inside the class), `@@ -3218,6 +3363,14 @@` (+8, the call in
    # `tick` above the state early returns) and `@@ -3705,6 +3858,51 @@` (+45, the alert title,
    # the two-causes sentence and the journal readout). That last placement is deliberate and
    # is #3502's and #3584's lesson applied: those three constants would naturally belong
    # beside every other alert title at :133, and putting them there is the one edit in this
    # round that would move `evaluate_liveness` off :1035 and drag
    # `architecture/threat-model.md`'s T-26 cell with it — a published line number a human
    # reads, moved by a change that has nothing to do with the threat it describes. Below the
    # class, beside `RUNTIME_DATA_QUARANTINE_LEDGER_ALERT_TITLE`, the head holds and only
    # `main` pays: +145 + 8 + 45 = +198, and 3848 + 198 = 4046. Re-derive rather than trust
    # that sum — `git diff <base> <head> -- agent-services/guardian/guardian.py | grep
    # '^@@'` answers those four hunks and nothing else, and
    # `grep -n '^    def evaluate_liveness\|^def main' agent-services/guardian/guardian.py`
    # prints 1035 with 4046 below it.
    assert heads[guardian]["main"] == 4046, (
        f"`main` moved off :4046 ({heads[guardian]['main']}) — if it is gone "
        "altogether, this boundary may no longer be the one worth pinning")
    assert heads[guardian]["evaluate_liveness"] == 1035, (
        f"`evaluate_liveness` moved off :1035 "
        f"({heads[guardian]['evaluate_liveness']}) — `architecture/threat-model.md`'s "
        "T-26 cell cites this head, so that row moves with it")
    assert heads[lease]["grant"] == 89
    assert heads[lease]["agent_may_act"] == 123

    _g, bad = anchor_span_report(
        # The measured heads, not #2583's literals: the point is that an anchor
        # landing on a real `def` stays silent, and that is true of wherever this
        # file's own assertions say these two definitions now are.
        f"| T-26 | ships a crash loop | "
        f"`{guardian}:{heads[guardian]['main']}` |\n"
        f"| T-35 | acted on with no lease | "
        f"`{lease}:{heads[lease]['grant']}` |\n")
    assert bad == [], (
        f"the span rule is now reporting anchors that land on a real `def` "
        f"({bad}) — the named-symbol half shipped in #3047, and neither cell "
        "names an identifier, so only a move of these two lines can explain it")


def test_threat_model_t_26_cites_the_guardian_head_the_live_file_actually_has():
    """#3577: the T-26 row's line cite, checked against the file rather than remembered.

    `architecture/threat-model.md`'s T-26 cell points at a LINE NUMBER, not at a
    symbol - `agent-services/guardian/guardian.py:999` as of #3424 (923 before it), the
    head of
    `def evaluate_liveness` - so any net line added above that definition moves the
    row with nothing in the diff touching the doc. That is how it has drifted before:
    #3019, #3109, #3106 and #2846 each moved it, and that re-point chain is the
    comment block inside
    `test_the_span_rule_stops_short_of_a_wrong_anchor_that_lands_on_a_definition`.

    That node pins the head against a literal in the test. This one closes the half
    nothing pinned before: it reads the number the DOC prints and asserts it equals
    the head measured from the file by the same rule the item names -
    a line-anchored grep of the two `def` prefixes, which prints 1000 today with 3132
    below it (#3424 moved BOTH, by +76 each, and #3603/#3628 before it each moved
    `main` alone; the
    chain of those moves is the comment block above). A round that nets lines above the
    head is exactly what
    #3577 risked, because the paragraph it rewrites sits in `_shadow_alert_body`,
    above both heads;
    such a round fails HERE, on the row a human reads, instead of shipping a stale
    number in a threat table.
    """
    rel = "agent-services/guardian/guardian.py"
    live: dict[str, int] = {}
    for n, line in enumerate((ROOT / rel).read_text(encoding="utf-8").split("\n"), 1):
        if line.startswith("    def evaluate_liveness"):
            live.setdefault("evaluate_liveness", n)
        elif line.startswith("def main"):
            live.setdefault("main", n)
    assert set(live) == {"evaluate_liveness", "main"}, (
        f"one of the two heads the T-26 row can cite is gone from {rel} ({live}); "
        "that row needs a different anchor, not a different number")

    row = next((ln for ln in (ARCH / "threat-model.md")
                .read_text(encoding="utf-8").split("\n")
                if ln.startswith("| T-26 |")), "")
    cited = re.findall(r"`" + re.escape(rel) + r":(\d+)`", row)
    assert len(cited) == 1, (
        f"the T-26 row must cite this file exactly once for the anchor to mean "
        f"anything; the row is: {row!r}")
    assert int(cited[0]) == live["evaluate_liveness"], (
        f"threat-model.md's T-26 cites {rel}:{cited[0]} but the live head of "
        f"`def evaluate_liveness` is :{live['evaluate_liveness']} — re-point the "
        "row in the same commit that moved it")
    assert live["evaluate_liveness"] < live["main"], (
        f"`evaluate_liveness` now sits at or below `main` ({live}); the pair this "
        "row and #2583 were built on has been reordered")


def test_a_drifted_anchor_is_reported_though_it_lands_inside_a_definition():
    """#3047 clauses 1 and 2, on one seeded pair that cannot go stale.

    `agent_mcp/skills.py` is seeded here because it is small, parses, and holds
    two module-level defs with nothing else between them: `_config_skill_dirs`
    (41-61) and `_parse_frontmatter` (96-122). Line 42 is therefore inside a real
    definition — the shipped rule passed it — while being 54 lines away from the
    one the sentence names. Both numbers are measured from `definition_spans`
    below rather than typed, so this node survives the day someone inserts a line
    into that module, which is exactly the event it is written to detect.
    """
    spans = definition_spans(ROOT / "agent_mcp/skills.py")
    assert spans is not None, "agent_mcp/skills.py stopped parsing"
    named = {lo: hi for lo, hi, name in spans if name == "_parse_frontmatter"}
    other = {lo: hi for lo, hi, name in spans if name == "_config_skill_dirs"}
    assert named and other, "the seeded pair is gone from agent_mcp/skills.py"
    drift = min(other) + 1                       # inside _config_skill_dirs
    inside = min(named) + 1                      # inside _parse_frontmatter
    assert drift not in named, "the seed stopped being a drift"

    citing = lambda line: (
        "`_parse_frontmatter` (`agent_mcp/skills.py:%d`) splits the block.\n" % line)

    # Clause 1: drifted, yet inside some definition — the shipped rule's blind spot.
    graded, bad = anchor_span_report(citing(drift))
    assert len(graded) == 1, "the seeded citation was not graded at all"
    assert bad == ["agent_mcp/skills.py:%d" % drift], (
        "an anchor inside the WRONG definition reads as graded: the name beside "
        "it is the only thing that says otherwise")

    # Clause 2: the same sentence passes once the number is the symbol's.
    graded_ok, bad_ok = anchor_span_report(citing(inside))
    assert len(graded_ok) == 1 and bad_ok == [], (
        f"the rule reported a correct anchor ({bad_ok}) — it must be able to "
        "report drift without reporting the symbol")


def test_an_anchor_naming_no_symbol_keeps_the_shipped_span_rule():
    """#3047 clause 3: the widening subtracts nothing #2583 caught.

    Both sentences cite `agent_mcp/skills.py` with no backticked identifier in
    the ~28 characters before the span, so `named_symbol` returns None for them
    and they fall to the shipped rule unchanged: inside any definition passes,
    outside every definition is reported. `:63` is the blank line between two
    module defs; `:110` sits inside `_parse_frontmatter`, which the sentence says
    nothing about and the rule still cannot object to.
    """
    named_in_neither = "`agent_mcp/skills.py:%d` is cited with no name.\n"
    blank, inside = named_in_neither % 63, named_in_neither % 110
    assert named_symbol(blank, "`agent_mcp/skills.py:63`") is None, (
        "the seed now names a symbol, so it no longer tests the unnamed path")
    assert anchor_span_report(blank)[1] == ["agent_mcp/skills.py:63"], (
        "the widening lost the #2583 case: an anchor in the blank line between "
        "two definitions must still be reported")
    assert anchor_span_report(inside)[1] == [], (
        "an unnamed anchor inside SOME definition must still pass — the widened "
        "rule only constrains a citation that names a symbol")


def test_the_named_symbol_rail_reports_an_anchor_the_containment_fallback_decided():
    """Clause 1: in a rail doc, an anchor decided by containment is a finding.

    The node above pins the shipped rule's silence as its boundary; this is the
    rail that closes it where the corpus opted in. Three synthetic sentences over
    one real anchor, `eval/run_eval.py:2947` — the baseline write inside `main` —
    so the graded line itself never moves and cannot go stale:

      * named:      `main` at `eval/run_eval.py:2947` → the #3047 verdict decided
        it, which is what a rail doc must contain;
      * unnamed:    the bare path cite → nothing to grade against, so the
        containment fallback decided, and #3580's two drifts passed exactly here;
      * mispicked:  a name the file does define but whose definition does not hold
        the line (`print_failures` ends 620 lines above it) → `named_symbol`
        returned it, yet the shipped rule let containment decide, so this too is a
        finding. It is the quieter half: the sentence reads as though its own
        symbol graded the anchor when nothing of the sort happened;
      * misnamed:   a name the cited file never defines (`EVAL_BASELINES_DIR` is
        imported here, not assigned) → the sentence looks named and is not, so
        containment decided this one too.
    """
    named = "the record is written by `main` at `eval/run_eval.py:2947`.\n"
    unnamed = "it goes to `eval/run_eval.py:2947`, beside the script.\n"
    mispicked = "`print_failures` at `eval/run_eval.py:2947` writes it.\n"
    misnamed = "`EVAL_BASELINES_DIR` at `eval/run_eval.py:2947` writes it.\n"
    for text, want in ((named, "named"), (unnamed, "unnamed"),
                       (mispicked, "mispicked"), (misnamed, "unnamed")):
        rows = fallback_decision(text)
        assert len(rows) == 1, f"{text!r} graded {len(rows)} anchors, want 1"
        assert rows[0]["mode"] == want, (
            f"the rail graded `{rows[0]['span']}` as {rows[0]['mode']}, want {want}: "
            f"enclosing={rows[0]['enclosing']} named={rows[0]['named_defs']}")
    assert [r["mode"] for r in fallback_decision(unnamed)] != ["named"], (
        "the fallback case now reads as a named verdict, so the rail below is "
        "grading nothing")
    assert "EVAL_BASELINES_DIR" not in {
        n for _lo, _hi, n in definition_spans(ROOT / "eval/run_eval.py")}, (
        "eval/run_eval.py now assigns EVAL_BASELINES_DIR, so the misnamed seed is "
        "a defined name and the fourth case above proves nothing")


def test_the_named_symbol_rail_holds_measurement_md_to_a_named_symbol():
    """Clauses 2, 3 and 4: the rail over the one doc that opted in.

    `NAMED_SYMBOL_RAIL_DOCS` is the opt-in, and it holds exactly `measurement.md`
    — the other 35 architecture docs are left graded by containment alone, and 23
    of them carry fallback-decided anchors: 192 occurrences, 166 distinct
    `path:NNN` spans, heaviest `threat-model.md` at 42 (measured 2026-11-02 at
    372d0aad). This rail does not touch them, and whether it should is #3580's owed
    scope call, not a slip in this node; what prices them meanwhile is
    `NAMED_SYMBOL_UNNAMED_CEILING`, in
    `test_the_corpus_fallback_decided_anchors_are_at_or_under_their_ceiling`.

    The doc must then carry no fallback-decided anchor at all. All six of its
    graded spans are re-typed to satisfy that — the five the item names
    (`app/paths.py:121`, `eval/run_eval.py:2947` — the number the doc carried until
    #4399's `skills_search` arm moved that write to 3097, which is what the doc cites
    and what the seed below replaces — `scripts/automod/gate.py:3435`,
    and the stale pair) plus `eval/run_tool_choice_eval.py:498`, which the item's
    count missed because it appears twice and named nothing either time.
    `EVAL_BASELINES_DIR`, `main` and `rung_prompt_surface` now stand beside their
    lines, and the Review log's stale pair became prose — "line 2055 of
    `eval/run_eval.py`" — because a number recorded as *drifted* cannot be graded
    as a live anchor by either node. That is the same move the path-citation rail
    already makes for such cites with its `historical` kind (the four admitted
    kinds are generated, historical, other-tree, stale).

    The `gate.py` anchor is 3435, and it has moved four times since this rail was
    written: 3043→3287 when #3770 inserted the chrome-bundle provenance node into
    `gate.py` above this rung, 3287→3352 when #3868 inserted the
    `prose_consumers` rung directly behind `rung_pyright`, and 3352→3414 when #3930
    inserted the `recovery` rung directly behind `rung_code_rules`, and 3414→3435 when
    preflight gained its clean-worktree check. Each move is the rail
    doing its job rather than a correction to it — the
    `label = f"item{…}" or f"gate-{…}"` assignment slid down by the inserted
    length, and the stale citation landed inside a rung the sentence does not name
    while the sentence still named `rung_prompt_surface`: the exact mispick #3580
    was filed for, caught here instead of surviving a month on containment. A
    round that inserts lines into `gate.py` above `rung_prompt_surface` has to
    re-point this anchor in the same commit, HERE and in
    `architecture/measurement.md` together;
    `test_a_round_that_shifts_prompt_surface_shifts_the_anchors_too` is the leg
    that reddens when the doc is not re-pointed, and the seed below is the leg
    that reddens when only the doc is.

    Then the failure the rail exists for: seed the two real drifts back in, in the
    same symbol-naming sentences, and both must be reported. Their numbers sit
    inside definitions — `print_failures` and the head of
    `_green_full_tests_data` — which is why containment passed them for a month,
    but naming the symbol is what lets the drift be seen at all.
    """
    assert NAMED_SYMBOL_RAIL_DOCS == ("measurement.md",), (
        f"the rail covers {NAMED_SYMBOL_RAIL_DOCS}; extending it is the owed scope "
        "call on #3580 and needs each doc's anchors re-typed first")
    text = _text("measurement.md")
    rows = fallback_decision(text)
    assert rows, (
        "measurement.md exposes no graded line anchor, so the rail asserts "
        "nothing — this is the #1699 shape #2582 was filed against")
    assert [r["span"] for r in rows if r["mode"] != "named"] == [], (
        f"these anchors rest on the containment fallback: "
        f"{[(r['span'], r['mode'], r['enclosing']) for r in rows if r['mode'] != 'named']}")
    assert {r["mode"] for r in rows} == {"named"}
    assert NAMED_SYMBOL_UNNAMED_FLOOR == 0

    # Clauses 1 and 3 of #2583 stay green with the re-typed sentences in place:
    # containment still grades the doc, and the rule is still shown able to fail.
    test_every_line_anchor_in_an_architecture_doc_lands_inside_a_definition(
        "measurement.md")
    test_the_span_rule_is_shown_able_to_fail_on_anchors_the_corpus_wrote()

    # The seed is the doc's OWN current number, so it ages every time the doc is
    # re-pointed: 2947 until #4399's `skills_search` nightly arm put 156 lines above
    # the baseline write and moved it to 3097 (`architecture/measurement.md` cites
    # that number now, and `tests/test_eval_ceiling_fields.py::CITED_PROSE_LINES`
    # carries the same pair). #4399's first round is why this comment exists: it
    # re-pointed the doc and this constant stayed, so `seeded != text` below held the
    # doc fixed at a number the doc no longer prints, and the node reddened on its own
    # seed rather than on the doc — which is exactly what "the node asserts on itself"
    # was already warning about two lines down.
    seeded = text.replace("eval/run_eval.py:3097", "eval/run_eval.py:2134")
    # Every insertion above `rung_prompt_surface` ages this number: #4347 put it at
    # 3608, #4649's base-probe rewrite of `_base_failures` moved the labelled line to
    # 3661, and #4678's predating wiring puts 180 lines above it — the `predating as PR`
    # import, the module's published caps, `_predating_baseline`, `_predating_ledger_tail`
    # and `_predating_floor` — which is where the doc's 3841 comes from. Seeding a value
    # the doc no longer prints replaces nothing, and the node then reddens on its own
    # seed instead of on the doc.
    seeded = seeded.replace("scripts/automod/gate.py:3841", "scripts/automod/gate.py:1590")
    assert seeded != text, "the seed found nothing to replace — the doc was re-typed"
    flagged = [r["span"] for r in fallback_decision(seeded) if r["mode"] != "named"]
    assert sorted(flagged) == ["eval/run_eval.py:2134", "scripts/automod/gate.py:1590"], (
        f"the two drifts #3580 was filed with came back {flagged}; the rail is not "
        "reading the names these sentences now carry")
    assert sorted(anchor_span_report(seeded)[1]) == sorted(flagged), (
        "the rail flagged anchors the shipped rule does not, so the two guards "
        "have drifted apart")
    assert anchor_span_report(text)[1] == [], (
        "the doc as written is reported by the shipped rule, so the rail above is "
        "grading a tree this node's re-typing does not describe")


#: The line `architecture/measurement.md` cited for the prompt-surface label before
#: #3770 inserted the chrome-bundle provenance node into `gate.py` above that rung.
#: Kept as a constant because the negative control needs the *previous* number, not a
#: number invented for the control: it is the one value the rail refused for real.
#: 3043 then; 3064 since preflight's clean-worktree check moved `rung_pyright` down 21;
#: 3140 since #4074's `pre_replay` loader moved the whole file below line 330 down 76;
#: 3170 since #4082's scratch rehearsal grew `rung_recovery` and moved `rung_pyright`
#: down another 30 — the control has to be re-measured every time, which is the whole
#: reason it is a constant with this lineage attached rather than a number inline;
#: 3187 since #4347's canary-reuse guard and missing-canary refusal moved everything
#: below `Gate.run` down 17, so line 3170 fell out of `rung_pyright` (3182-3274) into
#: `rung_static`; 3244 since #4483, whose pinned-contract readers AND the two keys'
#: event allowlist sit ABOVE `Gate.run` and moved `rung_recovery` 3073→3130 and
#: `rung_pyright` 3182→3239 — so 3187 fell out of `rung_pyright` and now sits inside
#: `rung_recovery`, the same drift one rung earlier, and all +57 of it is this round's
#: own insertion above the rung, not main's; 3340 since #4649, whose base-probe rewrite
#: of `_base_failures` and its sidecar helper sit above `Gate.run` and moved
#: `rung_static` 3196->3242 and `rung_pyright` 3239->3285, so 3244 — five lines into
#: `rung_pyright` when #4483 measured it — became `rung_static`+2 and the control
#: reddened reading `['Gate', 'rung_static']`. 3340 is 55 lines into `rung_pyright` and
#: 38 clear of the next definition, which is what keeps it outside the +/-slack window
#: around a def line. Measured again 2026-11-28 (#4678): this round's loss-floor readers
#: and `quarantined_*` keys sit above `class Gate` and moved `rung_recovery` down out
#: from under it, so 3340 is now 51 lines into `Gate.rung_code_rules` — still a real
#: definition other than the one the seeded sentence names, which is the only property
#: the control needs, and the node asserts THAT rather than the rung's name.
_PRE_3770_PROMPT_SURFACE_ANCHOR = 3340


def test_a_round_that_shifts_prompt_surface_shifts_the_anchors_too():
    """#3770 clause 5: the doc's gate.py anchor is the label line, in THIS tree.

    The rail node above proves the anchor is graded by a named symbol and cannot
    prove the cited line is the line the sentence describes: containment is satisfied
    by any line inside `rung_prompt_surface`, and at 76 lines that rung has 75 other
    lines to land on. This node reads the bytes at the cited line and requires them
    to be the `label = f"item{…}" … f"gate-{…}"` assignment the doc is talking about,
    which is the only property that makes the doc's `gate.py` number the right number
    rather than a defensible one (3435 when #3770 filed this, 3541 before #4347, 3558,
    3608, and 3661 since #4649).

    Then the failure this round would have shipped. #3770 inserts the chrome-bundle
    provenance node into `gate.py` above this rung, the assignment slides down by the
    inserted length, and the stale number is then graded against a DIFFERENT
    definition — the rung that happens to swallow it. Seeding `_PRE_3770_PROMPT_SURFACE_
    ANCHOR` — a line inside `rung_pyright` whose value every round that shifts the file
    re-measures, and whose lineage is that constant's comment — back into the same
    sentence must yield a non-`named` row whose enclosing definitions are `Gate` and
    `rung_pyright`, and the shipped text must not be that text. That is the leg which reddens for the next round that inserts lines above
    `rung_prompt_surface` and forgets to re-point, and it names the number to point at.
    """
    text = _text("measurement.md")
    cited = [(span, hit, line) for span, hit, line in py_anchor_citations(text)
             if span.startswith("scripts/automod/gate.py:")]
    assert len(cited) == 1, (
        f"measurement.md is supposed to carry exactly one `gate.py` anchor (the label "
        f"line), got {[c[0] for c in cited]} — a second one needs its own sentence and "
        "its own name beside it before this node can hold either to a line")
    span, hit, line = cited[0]

    line_text = hit.read_text(encoding="utf-8", errors="replace").splitlines()[line - 1]
    assert line_text.strip().startswith("label ="), (
        f"`{span}` cites line {line}, which reads {line_text.strip()!r} — the sentence "
        f"that cites it says the rung 'labels the run `item<id>` or `gate-<round_id>`', "
        "so the anchor has to be the label assignment itself")
    assert "item{" in line_text and "gate-{" in line_text, (
        f"`{span}` is the label line but not the one the doc means: {line_text.strip()!r}")
    assert line_text in (
        '        label = f"item{self.item_id}" if self.item_id else f"gate-{self.round_id}"'), (
        f"`{span}` is a label line but not the one whose two arms the doc names, so "
        "either the rung was rewritten or this node's quote is stale: "
        f"{line_text!r}")

    rows = {r["span"]: r for r in fallback_decision(text)}
    assert span in rows, f"`{span}` is not graded at all, so nothing below is graded"
    assert "rung_prompt_surface" in rows[span]["enclosing"], (
        f"`{span}` lands in {rows[span]['enclosing']}, not in the rung the sentence "
        "names — re-point the anchor to the current label line")
    assert rows[span]["mode"] == "named", (
        f"`{span}` was decided by {rows[span]['mode']}: the sentence names "
        f"{rows[span]['named']} and the line's own definitions are "
        f"{rows[span]['enclosing']}")

    stale = f"scripts/automod/gate.py:{_PRE_3770_PROMPT_SURFACE_ANCHOR}"
    seeded = text.replace(span, stale)
    assert seeded != text, (
        f"the seed found no `{span}` to replace, so this node is grading a doc that "
        "was re-typed again — update `_PRE_3770_PROMPT_SURFACE_ANCHOR` or the quote")
    srows = [r for r in fallback_decision(seeded) if r["span"] == stale]
    assert srows, (
        f"the seeded stale anchor `{stale}` was not graded at all, so the rail cannot "
        "be shown refusing it")
    assert srows[0]["mode"] != "named", (
        f"`{stale}` reads as `named` in this tree, so the drift this node exists for "
        "has become invisible again")
    # Re-measured 2026-11-28 (#4678), as the message this assert carries instructs. The
    # control's number used to land inside `Gate.rung_pyright`; #4548 added ~2,200 lines
    # to `gate.py`, which moved every definition below its mid-point down by ~99, so the
    # stale line fell inside `Gate.rung_recovery`; and this round's predating readers sit
    # above `class Gate`, moving `rung_recovery` down again, so 3340 is now 51 lines into
    # `Gate.rung_code_rules`. What the control is FOR never
    # mentioned pyright: a stale anchor is a control only while the number lands in some
    # OTHER real definition than the one the sentence names, because a number inside no
    # function at all makes the drift invisible instead of misnamed. So the name is
    # asserted, and asserted to differ from the sentence's own — which is the property.
    assert "rung_code_rules" in srows[0]["enclosing"], (
        f"the pre-#3770 number now lands in {srows[0]['enclosing']}, not "
        "`rung_code_rules`; the negative control's enclosing definition has moved — "
        "re-measure it rather than deleting the assert")
    assert "rung_prompt_surface" not in srows[0]["enclosing"], (
        f"the pre-#3770 number lands in {srows[0]['enclosing']}, the rung the sentence "
        "names, so the stale anchor has become the correct one again and seeding it "
        f"proves nothing — move `_PRE_3770_PROMPT_SURFACE_ANCHOR`")
    assert anchor_span_report(seeded)[1] == [stale], (
        "the shipped rule does not flag the anchor the rail flags, so the two guards "
        "have drifted apart")


def test_the_corpus_fallback_decided_anchors_are_at_or_under_their_ceiling():
    """#3652 clauses 1 to 3: the anchors the rail leaves ungraded are bounded, by name.

    `test_the_named_symbol_rail_holds_measurement_md_to_a_named_symbol` prices one
    doc; the other 35 stay graded by containment alone until #3580's scope call is
    made, and until this node nothing said that population may not grow. The bound is
    the measured count itself — `NAMED_SYMBOL_UNNAMED_CEILING`, whose comment carries
    the dated per-doc census — so the suite accepts the corpus exactly as it stands and
    reddens on one more bare `path:NNN` citation. That is the cheap half of a rule
    nobody will decide the expensive half of: the docs are not re-typed, but the pile
    stops growing.

    #4266 deleted the live count this docstring used to quote — "192 rows as counted
    2026-11-02 at 372d0aad", quoted as the bound itself, against a constant that three
    later commits lowered. Two other sentences here carry 192 as well, and both are
    dated narrative rather than a bound (#3580's "192 occurrences, 166 distinct
    `path:NNN` spans, heaviest `threat-model.md` at 42", and #4061's "a 192nd row
    against `NAMED_SYMBOL_UNNAMED_CEILING` (191)"), so they are history and stay. What
    all three have in common is that no assert reads any of them: the constant's own
    comment is the measurement of record, and a count copied out of it into prose is a
    number nobody re-measures — which is how three of them drifted apart from each other
    while the suite stayed green.

    The `> 0` arm is the #1699 vacuity shape #2582 was filed against: a ceiling over
    a population nothing measures is a comment. The rail's own copy of that arm is the
    assert beside `NAMED_SYMBOL_UNNAMED_FLOOR`.
    """
    rows = unnamed_anchor_rows()
    assert len(rows) > 0, (
        "no architecture-doc anchor rests on the containment fallback, so the ceiling "
        "below bounds nothing — the #1699 shape #2582 was filed against. Delete "
        "NAMED_SYMBOL_UNNAMED_CEILING along with the population it counts.")
    # Clause 5: this bound admits no doc into the rail. measurement.md is the slug
    # whose rows are all named, so it contributes none of what is counted here, and
    # every bounded anchor sits in a doc that has not opted in.
    assert NAMED_SYMBOL_RAIL_DOCS == ("measurement.md",), (
        f"the rail covers {NAMED_SYMBOL_RAIL_DOCS}; #3652 bounds the ungraded "
        "population and admits no doc — extending the rail is #3580's call, and each "
        "new rail doc has to carry a name beside every anchor first")
    assert [r["span"] for slug, r in rows if slug in NAMED_SYMBOL_RAIL_DOCS] == [], (
        "a rail doc contributed fallback-decided anchors to the bounded population, so "
        "the ceiling is absorbing anchors its own rail forbids")
    assert len(rows) <= NAMED_SYMBOL_UNNAMED_CEILING, unnamed_anchor_ceiling_report(rows)


#: The doc the ceiling's negative control seeds and the span it seeds there, named at
#: module scope because #4266 gave `_CEILING_SEEDED_DOCS` a second user —
#: `CEILING_SHRINK_SLUG` below — which calls this control while holding its own seed, so
#: the two controls must never pick the same doc.
CEILING_SEED_SLUG, CEILING_SEED_SPAN = "autonomy-jobs.md", "eval/run_eval.py:2947"


def test_the_fallback_anchor_ceiling_is_shown_able_to_bite():
    """#3652 clause 4: the bound is demonstrated, not asserted.

    Same shape as `test_the_rot_bound_is_shown_able_to_bite`: the corpus is green,
    unnamed anchors are seeded into a real doc's text through the seam
    `corpus_doc_texts` reads, the ceiling must refuse them by slug and span, the seed
    goes away in a `finally` so it cannot reach a second node, and the unseeded corpus
    is green again on the far side.

    #4266 replaced the arm that used to pin the corpus to the constant (`len(rows) ==
    NAMED_SYMBOL_UNNAMED_CEILING`) with a seed sized from the gap: `surplus` anchors,
    where `surplus = NAMED_SYMBOL_UNNAMED_CEILING - len(rows) + 1`. The equality made
    showing the bound bite cost MORE than leaving a stale citation in place — clearing
    one anchor dropped the population below the constant and reddened this node, so the
    only way a doc could get cheaper was to edit this test file in the same commit,
    which no review of a document is allowed to do (#4266, and `architecture/memory.md`
    §4 records the same incident from the writing side). Demonstrating a bound needs the
    `pytest.raises` leg, not the corpus parked on the number: that is why
    `test_the_rot_bound_is_shown_able_to_bite`, the node this one says it copies, injects
    its one surplus entry and says nothing about its population.

    What the equality arm was actually for is kept, and it is kept as an assert about the
    SEED rather than about the corpus: a control whose seed buys nothing is a control that
    reads as passing while pricing nothing, which is the #2795 failure. So the node now
    requires that the seeded corpus gained exactly the surplus it seeded, that every row
    it gained carries the seeded span with mode `unnamed`, and that the seeded total is
    over the bound before it asks for the raise.
    """
    slug, span = CEILING_SEED_SLUG, CEILING_SEED_SPAN
    assert slug in PATH_DOC_SLUGS, f"{slug} is not a doc the ceiling reads"
    assert span not in _text(slug), (
        f"{slug} now cites {span} itself, so a seeded occurrence would take its mode "
        "from the real sentence and price nothing")
    # Per-slug, not `not _CEILING_SEEDED_DOCS`: the dict is one seam shared by every
    # control that seeds a corpus, and the shrink node (#4266) deliberately calls THIS
    # node while holding a seed in a different doc. A dict-empty guard made that call
    # fail with "a seed survived an earlier control" for a seed that was not ours, which
    # is how the bound came to have a second reason a doc could not be edited alone.
    assert slug not in _CEILING_SEEDED_DOCS, (
        f"{slug} already holds a seed, so this node's own seeded rows could not be "
        "told apart from another control's")
    assert corpus_doc_texts()[slug] == _text(slug), (
        "the seam this control writes into is not the corpus the ceiling reads")

    rows = unnamed_anchor_rows()
    surplus = NAMED_SYMBOL_UNNAMED_CEILING - len(rows) + 1
    assert surplus >= 1, (
        f"the corpus already holds {len(rows)} fallback-decided anchors against a "
        f"ceiling of {NAMED_SYMBOL_UNNAMED_CEILING}, so it is already over the ceiling "
        "and the shipped node is red before any seed: this control cannot show a bound "
        "biting on a corpus the bound already refuses. Re-measure the constant.")
    # One sentence per seeded anchor, and one anchor per sentence: `fallback_decision`
    # yields a row per graded citation, so k identical citations appended to a real doc's
    # text are k rows (measured at k = 1, 2, 3 and 8 on this seed, each growing the
    # corpus by exactly k). The span is one the corpus already cites elsewhere, so no
    # invented path:NNN is needed to grow the population by any k the gap asks for.
    seed = "".join(f"\nThe ceiling's negative control cites `{span}` for the baseline "
                   "write.\n" for _ in range(surplus))
    seeded = corpus_doc_texts()
    seeded[slug] = _text(slug) + seed
    seeded_rows = unnamed_anchor_rows(seeded)
    gained = [(s, r) for s, r in seeded_rows if s == slug and r["span"] == span]
    assert len(gained) == surplus, (
        f"the {surplus} seeded citation(s) produced {len(gained)} fallback-decided "
        f"rows for `{slug}` / `{span}`: a seed that buys no row cannot bite, and the "
        "raise below would be reached by something other than this node's seed")
    assert all(r["mode"] == "unnamed" for _s, r in gained), (
        f"the seeded `{span}` citation was decided as "
        f"{sorted({r['mode'] for _s, r in gained})}, not `unnamed`: this bound counts "
        "fallback-decided anchors, so a seed that came back named priced nothing")
    assert len(seeded_rows) == len(rows) + surplus, (
        f"the seed took the corpus from {len(rows)} rows to {len(seeded_rows)}, not the "
        f"{surplus} it seeded: some other doc's population moved inside the seed, and a "
        "control whose corpus changes twice proves nothing about the seed")
    assert len(seeded_rows) > NAMED_SYMBOL_UNNAMED_CEILING, (
        f"the seeded corpus holds {len(seeded_rows)} rows against a ceiling of "
        f"{NAMED_SYMBOL_UNNAMED_CEILING}, which is not over the bound — the raise below "
        "would have nothing to raise for")
    seeded_total = len(seeded_rows)
    seeded_doc = sum(1 for s, _r in rows if s == slug) + surplus
    report = unnamed_anchor_ceiling_report(seeded_rows)

    test_the_corpus_fallback_decided_anchors_are_at_or_under_their_ceiling()

    _CEILING_SEEDED_DOCS[slug] = seeded[slug]
    try:
        with pytest.raises(AssertionError) as raised:
            test_the_corpus_fallback_decided_anchors_are_at_or_under_their_ceiling()
    finally:
        del _CEILING_SEEDED_DOCS[slug]

    msg = str(raised.value)
    assert (f"{seeded_total} architecture-doc line anchors rest on the containment "
            f"fallback against a ceiling of {NAMED_SYMBOL_UNNAMED_CEILING}") in msg, (
        msg[:300])
    assert f"{slug} — {seeded_doc} anchors" in msg, msg[:600]
    assert f"`{span}`" in msg, msg[:600]
    assert "Write the enclosing definition's name beside the citation" in msg, msg[:600]
    # Every line of the report must be in the message the node actually raised, so the
    # checks above cannot be satisfied by a message that lost a doc on the way out.
    # Compared line by line rather than as one substring because pytest re-indents a
    # multi-line assertion message when it builds the exception (`\n` becomes `\n    `),
    # and then appends its own `assert 193 <= 192` explanation — whose length depends on
    # `-v`, which is why the ending is pinned on `report` below and not on a tail of
    # `msg`: measured, a `msg[-400:]` check on these same bytes is green under `-q` and
    # red under the `-v` run `test_the_gate_selection_drops_nothing_and_the_named_node_passes`
    # makes, because the tail there is pytest's `where` clause, not this node's prose.
    missing = [ln for ln in report.splitlines() if ln.strip() and ln not in msg]
    assert missing == [], missing[:2]
    # #4424 clause 5: the tail is advice now, and this is the pin that says so. The
    # sentence it replaced told whoever cleared an anchor to re-type the constant here,
    # which is the paired edit #4266 deleted the equality arm to stop demanding. Pinned
    # against `CEILING_SLACK_RUNG` rather than a literal 12, so moving the rung moves
    # this line with it instead of leaving a second copy of the number behind.
    assert report.endswith(
        "`test_the_fallback_ceiling_slack_stays_inside_its_bounded_rung` is what compels "
        "the shrink, in a maintenance commit of its own, once the gap passes "
        f"{CEILING_SLACK_RUNG}."), report[-300:]
    assert "not a requirement of this commit" in msg, msg[-900:]
    test_the_corpus_fallback_decided_anchors_are_at_or_under_their_ceiling()


#: #4266: the second user of `_CEILING_SEEDED_DOCS`, and the opposite kind of seed. The
#: control above ADDS anchors to show the bound refusing a surplus; this one REMOVES the
#: one bare citation named below from a real doc's text — the exact edit an accuracy pass
#: on a document makes — to show that removing one now costs that doc nothing.
#: `app/routers/sessions.py:1413` is the measured shape from #4266's triage: the doc's
#: text with that span's number dropped (`app/routers/sessions.py:1413` ->
#: `app/routers/sessions.py`) takes the corpus from 187 rows to 186.
CEILING_SHRINK_SLUG = "ambient-context-injection.md"
CEILING_SHRINK_CITATION = "app/routers/sessions.py:1413"


def test_clearing_a_bare_citation_costs_the_doc_no_test_edit():
    """#4266: dropping one stale line number must not owe anyone a commit here.

    The tax this node prices is the one #4266 was filed for. The control above used to
    require the corpus to sit EXACTLY on `NAMED_SYMBOL_UNNAMED_CEILING`, so a doc that
    deleted a bare `path:NNN` citation — the cheapest possible accuracy fix, and the one
    a reviewer of a document is allowed to make alone — dropped the population under the
    constant and reddened that control with "the population shrank and the constant did
    not". Every correction pass therefore had two options, and one of them was a paired
    edit to this file: measured at `d601f230`, one such edit produced `1 failed, 1
    passed`, and `architecture/memory.md` §4 records what a review that could not edit a
    test file did instead — "Each wrong number is now the true one rather than gone",
    because "clearing an anchor requires lowering the constant in the same commit".

    So the seed below is the shrink, and the claim is that both ceiling nodes are green
    on the far side of it with `NAMED_SYMBOL_UNNAMED_CEILING` not touched: the strict
    `len(after) < NAMED_SYMBOL_UNNAMED_CEILING` assert is the evidence that the constant
    did not move with the population, since a constant that had been lowered to meet the
    shrink would leave the two equal instead. The shrink node calls the ceiling control
    as well as the shipped bound, which is the case that used to be impossible: the
    control's seed guard is per-doc, so holding a seed here no longer makes the control
    report somebody else's seed.
    """
    assert CEILING_SHRINK_SLUG != CEILING_SEED_SLUG, (
        "both controls seed through one dict; on the same doc this node's removal and "
        "the ceiling control's addition would cancel and neither could price anything")
    assert CEILING_SHRINK_SLUG in PATH_DOC_SLUGS, (
        f"{CEILING_SHRINK_SLUG} is not a doc the ceiling reads, so seeding it would "
        "prove nothing about the corpus the bound actually refuses")
    text = _text(CEILING_SHRINK_SLUG)
    assert text.count(CEILING_SHRINK_CITATION) == 1, (
        f"{CEILING_SHRINK_CITATION} occurs {text.count(CEILING_SHRINK_CITATION)} times "
        f"in {CEILING_SHRINK_SLUG}: the measured shrink drops exactly one citation, so "
        "re-point this node's span rather than widening the edit")

    rows = unnamed_anchor_rows()
    cite_rows = [(s, r["mode"]) for s, r in rows
                 if s == CEILING_SHRINK_SLUG and r["span"] == CEILING_SHRINK_CITATION]
    assert len(cite_rows) == 1 and cite_rows[0][1] != "named", (
        f"{CEILING_SHRINK_CITATION} contributes {cite_rows} to the bounded population "
        "here, so this is no longer the citation the shrink clears — the node below "
        "would be seeding an edit that changes nothing")

    shrunk = text.replace(CEILING_SHRINK_CITATION,
                          CEILING_SHRINK_CITATION.rsplit(":", 1)[0])
    _CEILING_SEEDED_DOCS[CEILING_SHRINK_SLUG] = shrunk
    try:
        after = unnamed_anchor_rows()
        assert not [1 for s, r in after
                    if s == CEILING_SHRINK_SLUG
                    and r["span"] == CEILING_SHRINK_CITATION], (
            "the seeded text still contributes the citation it dropped")
        assert len(after) == len(rows) - 1, (
            f"dropping one bare citation moved the corpus from {len(rows)} rows to "
            f"{len(after)}: this node measures one cleared anchor, and a shrink of any "
            "other size is a different edit than the one #4266 prices")
        assert len(after) < NAMED_SYMBOL_UNNAMED_CEILING, (
            f"{len(after)} rows against a ceiling of {NAMED_SYMBOL_UNNAMED_CEILING}: not "
            "strictly under it, so these two green calls would not show the constant "
            "standing while the population fell")
        # The two nodes a doc-only edit used to be unable to make. Called as the corpus
        # reader sees them — through the seam, with this node's seed in place — because
        # the bound reads `corpus_doc_texts()` and nothing else.
        test_the_corpus_fallback_decided_anchors_are_at_or_under_their_ceiling()
        test_the_fallback_anchor_ceiling_is_shown_able_to_bite()
    finally:
        del _CEILING_SEEDED_DOCS[CEILING_SHRINK_SLUG]

    assert unnamed_anchor_rows() == rows, (
        "the shrink seed outlived its `finally`, so every later reader of the corpus "
        "sees a doc this repo never wrote")


#: #4424: how far `NAMED_SYMBOL_UNNAMED_CEILING` may stand above the live population
#: before the gap stops being slack and becomes a finding. #4266 deleted the equality arm,
#: so after it nothing forced a shrink at all, and `unnamed_anchor_ceiling_report` printed
#: only inside a failing assert — a constant forty anchors over the corpus would have let
#: forty new bare `path:NNN` citations in without reddening anything, and said nothing
#: anywhere that it had. Twelve is the rung the owed-check ruled on when it filed #4424,
#: priced against the oscillation #4413 measured: 187/188/187/188/187/187/189 across seven
#: commits, four docs moving with no edit to themselves, so ordinary drift is one or two
#: anchors and never a dozen. Below the rung the looseness is the point — it is what lets a
#: document's accuracy pass land alone, which is what #4266 bought. Past it the constant is
#: a number nobody has re-measured, and this rail is the thing that says so out loud.
CEILING_SLACK_RUNG = 12

#: #4424: the third user of `_CEILING_SEEDED_DOCS`, and the third kind of seed.
#: `CEILING_SEED_SLUG` ADDS anchors to show the ceiling refusing a surplus,
#: `CEILING_SHRINK_SLUG` drops ONE to show a doc edit costing no test edit, and this one
#: drops thirteen to put the corpus past the slack rung. The three must never share a doc:
#: on one slug an addition and a shrink cancel and neither control prices anything.
#: `threat-model.md` pays a thirteen-anchor shrink in single-occurrence citations alone —
#: 39 fallback-decided anchors over 25 distinct spans at this round's base, 13 of those
#: spans cited exactly once — which the control below re-measures rather than assumes.
CEILING_SLACK_SEED_SLUG = "threat-model.md"


def test_the_ceiling_report_states_its_three_numbers_when_green():
    """#4424 clause 1: population, ceiling and slack, read off a corpus that is on-side.

    The report used to state the population and the bound and nothing else, which is the
    one reading where the missing number matters: at-or-under the ceiling, the count tells
    you nothing about how much room the bound is leaving, and that room is exactly what
    #4266 set free. So the numbers are pinned here from the live corpus — green, unseeded,
    no `pytest.raises` anywhere — because every other caller of this function reaches it
    through a failing assert, where the reader already knows something went wrong.

    The shipped bound is pinned in its own form at the bottom. #4266's ruling was that
    `<=` is the whole of the corpus-side obligation and a shrink is compelled elsewhere;
    this file has now had a node deleted over exactly which of those two an assert means,
    so the operator is written here as bytes, not paraphrased.
    """
    rows = unnamed_anchor_rows()
    assert len(rows) <= NAMED_SYMBOL_UNNAMED_CEILING, (
        "the corpus is past the ceiling, so this node would be reading the report out of "
        "a failing state and proving nothing about the green path #4424 asked for — the "
        "slack rail and `test_the_ceiling_s_own_comment_gives_advice_and_names_what_forces"
        "_a_shrink` are the nodes to answer to here")
    report = unnamed_anchor_ceiling_report(rows)
    slack = NAMED_SYMBOL_UNNAMED_CEILING - len(rows)
    assert f"{len(rows)} architecture-doc line anchors rest on the containment fallback " \
           f"against a ceiling of {NAMED_SYMBOL_UNNAMED_CEILING}:" in report, report[:300]
    line = next((ln for ln in report.splitlines() if ln.startswith("population ")), None)
    assert line == (f"population {len(rows)}, ceiling {NAMED_SYMBOL_UNNAMED_CEILING}, "
                    f"slack {slack}."), (
        f"the slack line reads {line!r}: all three numbers have to appear on it with their "
        "live values, or a reader of a green corpus still cannot see how loose the bound "
        "is — the whole of what #4424 clause 1 asks this function to carry")
    src = Path(__file__).read_text(encoding="utf-8")
    assert ("assert len(rows) <= NAMED_SYMBOL_UNNAMED_CEILING, "
            "unnamed_anchor_ceiling_report(rows)") in src, (
        "the shipped corpus bound is no longer the plain `<=` against the ceiling: #4266 "
        "ruled that this is the only obligation the corpus carries, and #4424 leaves it "
        "exactly where it is")


def test_the_fallback_ceiling_slack_stays_inside_its_bounded_rung():
    """#4424 clause 2: looseness is advisory up to a rung, and a finding past it.

    The gap #4266 opened is fine — that was the ruling — but an unbounded gap is the same
    hole at a different scale, and `NAMED_SYMBOL_UNNAMED_CEILING` only ever rejects growth,
    so nothing between here and a constant nobody has re-measured in a hundred commits says
    the bound has stopped meaning anything. This node is that say-so, and it is the only
    ceiling node that reads the population without being asked to: the population oscillates
    with the cited code, so the slack has an owner now even when no doc is being edited.

    What it does NOT do is tax a document. The remedy it prescribes is a maintenance commit
    touching this file alone, raised by the person who lowers the number, and it says in
    its own words not to fold that into the doc review that made the slack — because the
    paired-edit tax is precisely what #4266 was filed for and `architecture/memory.md` §4
    records from the writing side. Growth past the ceiling still reddens
    `test_the_corpus_fallback_decided_anchors_are_at_or_under_their_ceiling`, unchanged.
    """
    rows = unnamed_anchor_rows()
    slack = NAMED_SYMBOL_UNNAMED_CEILING - len(rows)
    assert slack <= CEILING_SLACK_RUNG, (
        f"NAMED_SYMBOL_UNNAMED_CEILING is {NAMED_SYMBOL_UNNAMED_CEILING} while the corpus "
        f"holds {len(rows)} fallback-decided anchors: {slack} anchors of slack, past the "
        f"rung of {CEILING_SLACK_RUNG}. That is how many new bare `path:NNN` citations the "
        "suite would now swallow without a word. Clear it as a MAINTENANCE COMMIT TOUCHING "
        "ONLY THIS FILE: re-measure `unnamed_anchor_rows()` and re-type the constant to "
        "that number with its dated census. Do NOT make it a paired edit inside the doc "
        "review that made the slack — #4266 exists because clearing an anchor once obliged "
        "a document's accuracy pass to edit this file, and a shrink smuggled into a doc "
        "review is that tax back. The population by doc:\n"
        + unnamed_anchor_ceiling_report(rows))


def test_the_ceiling_slack_rung_is_shown_able_to_bite_on_both_of_its_edges():
    """#4424 clause 3: the rung is demonstrated at 13 and at 12, both seeded from the live count.

    Same shape as the two controls above it — seed through `corpus_doc_texts`' seam, refuse
    or pass, restore in a `finally` — but the seed is a SHRINK, because the rail this one
    prices fires when the population falls away from the constant. And the seed sizes come
    out of `len(rows)`, never out of a literal: #4413 measured the corpus at
    187/188/187/188/187/187/189 across seven commits with four docs moving unedited, so on
    a commit already two under the ceiling a hard-coded 13 would seed 13 anchors and land 15
    under, reddening a control on a legal corpus. Priced against the live count, the control
    demonstrates the RUNG on whatever tree it runs in.

    Both edges matter and both are seeded: 13-under is the arm that must raise (a control
    that cannot fail is the #2795 shape), and 12-under is the arm that must not, because a
    rail that reddens at its own stated bound is a second tax on the same doc pass and the
    exact thing clause 2's message promises not to be.
    """
    slug = CEILING_SLACK_SEED_SLUG
    assert slug not in (CEILING_SEED_SLUG, CEILING_SHRINK_SLUG), (
        f"all three ceiling controls seed through one dict, and {slug} is already a seed "
        "target for another of them: on one slug an addition and a shrink cancel")
    assert slug in PATH_DOC_SLUGS, (
        f"{slug} is not a doc the ceiling reads, so seeding it would prove nothing about "
        "the corpus the rail actually refuses")
    assert slug not in _CEILING_SEEDED_DOCS, (
        f"{slug} already holds a seed, so this node's own seeded rows could not be told "
        "apart from another control's")
    assert corpus_doc_texts()[slug] == _text(slug), (
        "the seam this control writes into is not the corpus the ceiling reads")

    rows = unnamed_anchor_rows()
    text = _text(slug)
    # The item's own formulas: drop this many anchors and the corpus lands exactly `rung`
    # under the constant. 13-under always buys at least one anchor while the rail is green;
    # 12-under buys none exactly when the corpus already sits on the rung, and then the
    # pass arm is the real corpus, which is the honest reading and not a skipped check.
    drops = {rung: len(rows) - (NAMED_SYMBOL_UNNAMED_CEILING - rung)
             for rung in (CEILING_SLACK_RUNG + 1, CEILING_SLACK_RUNG)}
    assert drops[CEILING_SLACK_RUNG + 1] >= 1, (
        f"the corpus is already {NAMED_SYMBOL_UNNAMED_CEILING - len(rows)} anchors under a "
        f"ceiling of {NAMED_SYMBOL_UNNAMED_CEILING}, past the rung of "
        f"{CEILING_SLACK_RUNG}, so the rail is red before any seed and this control cannot "
        "show a bound biting on a corpus the bound already refuses — re-measure the "
        "constant, as a maintenance commit of its own")
    # Only a span the doc cites ONCE buys exactly one row: `fallback_decision` yields a row
    # per graded citation, so dropping the number off a span cited twice takes two rows and
    # lands the corpus past the target rather than on it.
    single = sorted({r["span"] for s, r in rows if s == slug
                     and text.count(r["span"]) == 1})
    assert len(single) >= max(drops.values()), (
        f"{slug} cites {len(single)} fallback-decided span(s) exactly once and the 13-under "
        f"seed needs to drop {max(drops.values())}: a span cited twice drops two rows and "
        "overshoots the target, so the pass arm would no longer be ON the rung. Re-point "
        f"CEILING_SLACK_SEED_SLUG at a doc that can pay the shrink in single citations — "
        "per-doc counts below — rather than widening this node's edit.\n"
        + unnamed_anchor_ceiling_report(rows))

    for rung, must_raise in ((CEILING_SLACK_RUNG + 1, True), (CEILING_SLACK_RUNG, False)):
        drop = drops[rung]
        seeded_text = text
        for span in single[:drop]:
            seeded_text = seeded_text.replace(span, span.rsplit(":", 1)[0])
        assert drop == 0 or seeded_text != text, (
            f"dropping the line number off {drop} span(s) left {slug} unchanged")
        if drop:
            _CEILING_SEEDED_DOCS[slug] = seeded_text
        try:
            after = unnamed_anchor_rows()
            assert len(after) == NAMED_SYMBOL_UNNAMED_CEILING - rung, (
                f"the seed left the corpus at {len(after)} rows against a ceiling of "
                f"{NAMED_SYMBOL_UNNAMED_CEILING} — "
                f"{NAMED_SYMBOL_UNNAMED_CEILING - len(after)} under, not exactly {rung}. "
                "A seed that overshoots leaves the raise reachable for the wrong reason and "
                "a seed that falls short leaves the pass arm proving nothing")
            if must_raise:
                with pytest.raises(AssertionError) as raised:
                    test_the_fallback_ceiling_slack_stays_inside_its_bounded_rung()
                msg = str(raised.value)
                assert (f"{rung} anchors of slack, past the rung of "
                        f"{CEILING_SLACK_RUNG}") in msg, msg[:400]
                assert "MAINTENANCE COMMIT TOUCHING ONLY THIS FILE" in msg, msg[:400]
                assert "Do NOT make it a paired edit inside the doc review that made the " \
                       "slack" in msg, (
                    "the remedy has to say out loud that it is not a doc-review edit — "
                    "that prohibition is the half of clause 2 #4266 was filed for")
                assert f"slack {rung}" in msg, (
                    "the rail's own failure message has to carry the report's slack line, "
                    f"or the reader of this red counts anchors by hand: {msg[-600:]}")
            else:
                test_the_fallback_ceiling_slack_stays_inside_its_bounded_rung()
        finally:
            if drop:
                del _CEILING_SEEDED_DOCS[slug]

    assert unnamed_anchor_rows() == rows, (
        "the slack seed outlived its `finally`, so every later reader of the corpus sees a "
        f"{slug} this repo never wrote")


def test_the_ceiling_s_own_comment_gives_advice_and_names_what_forces_a_shrink():
    """#4424 clause 4: the constant's comment may advise, and says what compels.

    `test_the_ceiling_s_ruling_is_recorded_in_its_own_comment` reads the block above
    `STALE_EXEMPTION_CEILING` and nothing else, so the block above
    `NAMED_SYMBOL_UNNAMED_CEILING` graded nothing: it could keep telling a reader to
    re-type the constant alongside every cleared anchor after #4266 deleted the arm that
    made that an obligation, and the suite would not notice. That is the shape #2982 was
    filed against one constant over — a comment stating a rule nobody enforces is a
    comment, and here it was a rule the repo had deliberately stopped enforcing.

    So the block is read out of this file's own bytes, whitespace-normalised the way that
    precedent does it so a reflow is not a retraction, and the claim it is pinned to is
    the live one: looseness is advice, the rung node is what forces a shrink, and the
    rung it names in prose is the rung some assert below actually compares `slack` to —
    checked against the parse rather than against a second copy of the sentence, because
    prose graded against prose is the vacuity this node exists to refuse.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    lines = src.splitlines()
    decl = next(i for i, ln in enumerate(lines)
                if ln.startswith("NAMED_SYMBOL_UNNAMED_CEILING ="))
    start = decl
    while start and lines[start - 1].startswith("#:"):
        start -= 1
    assert decl - start >= 30, (
        f"the block above the constant is {decl - start} lines: the census and the ruling "
        "went missing, and a two-line comment cannot carry both")
    block = re.sub(r"\s+", " ", " ".join(ln[3:] for ln in lines[start:decl]))

    assert "ADVICE, not a requirement" in block, block[:400]
    assert "test_the_fallback_ceiling_slack_stays_inside_its_bounded_rung" in block, (
        "the block has to name the rail that actually forces a shrink, not just say the "
        "old rule was retired")
    assert "CEILING_SLACK_RUNG" in block, block[:400]
    assert "maintenance commit" in block, (
        "the block says where a shrink belongs; #4266's whole point was that it is not "
        "inside the doc review that opened the gap")
    assert "in the same commit" not in block, (
        "the block is back to demanding a paired edit: #4266 deleted the equality arm "
        "precisely because that demand made a document's accuracy pass owe an edit to "
        "this file")

    rung_checks = [n for n in ast.walk(ast.parse(src))
                   if isinstance(n, ast.Assert) and isinstance(n.test, ast.Compare)
                   and isinstance(n.test.left, ast.Name) and n.test.left.id == "slack"
                   and isinstance(n.test.ops[0], ast.LtE)
                   and isinstance(n.test.comparators[0], ast.Name)
                   and n.test.comparators[0].id == "CEILING_SLACK_RUNG"]
    assert len(rung_checks) == 1, (
        f"{len(rung_checks)} assert(s) compare `slack` to `CEILING_SLACK_RUNG`; the block "
        "names that rail as what compels a shrink, so exactly one must exist, and it must "
        "be the one node #4424 clause 2 asks for")


#: The anchor #4061 re-typed out of the unreadable `gate.py:2584` spelling, and the
#: definition the rewritten sentence names beside it. 2584 until #4074 put the
#: `pre_replay` field and its loader into `gate.py` above `run` and moved it down 34;
#: 2685 until #4649's touched-file attribution sat its own insertions above `run`; 2731
#: until #4678's predating wiring landed the `predating as PR` import, the published caps,
#: `_predating_baseline`, `_predating_ledger_tail` and `_predating_floor` above `run` and
#: moved it down 180 — the number `architecture/automod.md` and the B11 row cite now.
GATE_LADDER_SPAN = "scripts/automod/gate.py:2911"
GATE_LADDER_SYMBOL = "run"


def test_the_re_typed_ladder_anchor_is_graded_by_the_symbol_it_names():
    """#4061: the re-pointed ladder number has to be READ, and read by its symbol.

    The 2026-11-11 `doc:automod` pass wrote the rung ladder's line as
    ``(`gate.py:2584`)``, and `cited_citations` drops any path with no directory to
    resolve — so that number read as checked and never was, which is the spelling
    `test_the_corpus_writes_no_line_citation_a_rail_cannot_read` refuses. Typing the
    directory in front of the basename is necessary and not enough: `_symbol_before`
    admits a named symbol only across `_SYMBOL_GAP`'s punctuation, so the wording the
    prose wanted one word away from it — "the `Gate.run` ladder
    (`scripts/automod/gate.py:2584`)" — leaves the anchor unnamed, the containment
    fallback decides it, and `unnamed_anchor_rows` gains a 192nd row against
    `NAMED_SYMBOL_UNNAMED_CEILING` (191): a fresh red node in the very file the fix
    was for. Both wordings were measured this round, and they come back
    `mode: "unnamed"` and `mode: "named"` respectively.

    So the doc's sentence has to carry the symbol, and no other node says so: the
    resolution node asks only that the file have that many lines, the span rule
    accepts any enclosing definition, and the ceiling counts the bounded population
    without naming which anchor joined it. All three claims are asked of the live doc
    here, and the failure mode is demonstrated on text this file writes.
    """
    text = _text("automod.md")
    graded, mis = anchor_span_report(text)
    assert GATE_LADDER_SPAN in [span for span, _hit, _line in graded], (
        f"{GATE_LADDER_SPAN} is not in the span rule's graded set — a line number "
        "the extractor never returns is one no reader can check (#4061)")
    assert GATE_LADDER_SPAN not in mis, (
        f"the span rule objects to {GATE_LADDER_SPAN}: the number no longer lands "
        f"inside `{GATE_LADDER_SYMBOL}`'s definition, so re-point it rather than "
        "drop the line")
    assert named_symbol(text, GATE_LADDER_SPAN) == GATE_LADDER_SYMBOL, (
        "the citing sentence stopped naming the definition its anchor points at, so "
        "the anchor falls back to containment and grows the bounded ungraded "
        f"population past {NAMED_SYMBOL_UNNAMED_CEILING}")
    rows = [r for r in fallback_decision(text) if r["span"] == GATE_LADDER_SPAN]
    assert len(rows) == 1 and rows[0]["mode"] == "named", rows

    spaced = f"the `Gate.run` ladder (`{GATE_LADDER_SPAN}`)"
    assert named_symbol(spaced, GATE_LADDER_SPAN) is None, (
        "_SYMBOL_GAP no longer refuses a word between the symbol and its anchor, so "
        "the spaced wording above is not the failure this node demonstrates")


#: #4045: the three `threat-model.md` anchors that were re-pointed at the definition
#: deciding the capability their row names, each with the symbol the cell must name.
THREAT_AUTOMOD_ANCHORS = (
    # 737 (#3646) -> 748 (#4037, then #4156) -> 766 (#4532). An entry in `ALLOWED_GLOBS`
    # sits above this definition, so any widening of that tuple moves the number the T-24
    # cell carries and owes this line and that cell the same re-point; the cell still names
    # `check_scope`, which is what this tuple grades. The move is arithmetic, and the two
    # rails that keep it honest are this file's
    # `test_the_two_automod_threat_rows_are_anchored_on_the_definitions_that_decide_them`
    # and `test_the_admission_changes_no_verdict_but_the_two_paths_it_grants` in
    # tests/test_automod_spec.py, which admits a re-pointed citation only when every file
    # it points into is in the same diff.
    # `rung_review` aged twice on the way here: 4529 until #4678's predating wiring
    # landed its import, constants and floor/ruling helpers above the second reader, and
    # 5052 until this round put the newly-forbidden node ids into `_predating_ruling`'s
    # blame, 9 lines higher. The T-24 and T-25 cells carry the same number this tuple
    # grades, so a move owes both the cells and this line in the same commit.
    ("scripts/automod/spec.py:766", "check_scope"),     # what classifies the diff
    (GATE_LADDER_SPAN, "run"),                          # the ladder itself (B11)
    ("scripts/automod/gate.py:5061", "rung_review"),    # the second reader
)

#: The numbers those rows carried, which sit in definitions unrelated to them.
STALE_THREAT_ANCHORS = ("scripts/automod/gate.py:3553", "scripts/automod/gate.py:2648")


def test_the_two_automod_threat_rows_are_anchored_on_the_definitions_that_decide_them():
    """#4045: T-24 and T-25 must cite what actually decides the capability.

    Both rows carried a `scripts/automod/gate.py` number that had drifted far from the
    mechanism in the row: T-24's `:3553` is a line inside `_test_workers`, which sizes
    pytest-xdist workers, and T-25's `:2648` is `self._canary_lock.release()` in
    `Gate.run`'s teardown. They graded green the whole time because a table cell names
    a path and never a symbol, so `fallback_decision` decided both by containment — and
    containment inside a 3,131-line `class Gate` is a verdict no line of it can fail. The boundary row B11 repeated T-24's number beside `spec.py::check_scope`.

    Re-pointing the numbers is necessary and not enough: containment is still green for
    a correct-looking wrong line, so each new cell names its definition inside
    `_SYMBOL_GAP`'s window and this node asks `fallback_decision` for
    `mode: "named"` on all three. That is the #3652 mechanism applied to three anchors,
    NOT the rail — `threat-model.md` stays off `NAMED_SYMBOL_RAIL_DOCS`, because #3580's
    2026-11-01 owed-check refused the corpus-wide rail, so the doc's other 39 anchors
    remain containment-graded and the corpus moves 191 -> 188 with these three.
    """
    text = _text("threat-model.md")
    for stale in STALE_THREAT_ANCHORS:
        assert stale not in text, (
            f"`{stale}` is cited again; that line belongs to "
            "an unrelated definition, which is what made both rows unreadable (#4045)")

    graded, mis = anchor_span_report(text)
    graded_spans = [span for span, _hit, _line in graded]
    rows = fallback_decision(text)
    for span, symbol in THREAT_AUTOMOD_ANCHORS:
        assert f"`{span}`" in text, (
            f"threat-model.md no longer cites `{span}`; the automod rows have to keep "
            "an anchor on the definition that decides the capability they name")
        # Per OCCURRENCE, not per span: `named_symbol` and `fallback_decision` union
        # `_symbol_before` across every citation of a span, and `gate.py:4244` is cited
        # by both automod rows — so a span-level read lets T-25 drop its symbol while
        # T-24 still names it and the row that drifted once drifts again green. Each
        # cell carries its own name, so each cell is asked for it.
        named_at = [_symbol_before(text[max(0, i - 90):i])
                    for i in _occurrences(text, span)]
        assert named_at and all(n == symbol for n in named_at), (
            f"{span} is cited {len(named_at)} time(s) naming {named_at}; every one of "
            f"them has to name `{symbol}` inside `_SYMBOL_GAP`'s window before the "
            "number, or that cell falls back to containment and can drift again the "
            "way T-24 did (#4045)")
        assert span in graded_spans, (
            f"{span} is not in the span rule's graded set — a line the extractor "
            "never returns is one no reader can check")
        assert span not in mis, (
            f"the span rule objects to {span}: the number no longer lands inside "
            f"`{symbol}`'s definition, so re-point it rather than drop the line")
        hit = [r for r in rows if r["span"] == span]
        assert hit and all(r["mode"] == "named" for r in hit), (
            f"{span} is decided by containment ({hit}), which is exactly the verdict "
            "that let a worker-sizing line stand in for a self-edit control")

    # Clause 3, mechanically: no anchor in the doc lands on a line of the code that
    # made the stale ones wrong — the xdist worker sizer, or the canary lock release.
    in_workers = [r["span"] for r in rows if "_test_workers" in r["enclosing"]]
    assert in_workers == [], (
        f"{in_workers} resolves inside `_test_workers`, the xdist worker sizer T-24 "
        "was pointing at")
    on_lock = []
    for r in rows:
        src = ROOT / r["file"]
        if not src.is_file():
            continue
        lines = src.read_text(errors="replace").splitlines()
        if r["line"] <= len(lines) and "_canary_lock" in lines[r["line"] - 1]:
            on_lock.append(r["span"])
    assert on_lock == [], (
        f"{on_lock} lands on a canary-lock line inside `Gate.run`'s teardown, the "
        "block T-25 was pointing at")


def test_a_bare_line_anchor_is_graded_and_a_port_never_is():
    """#3047 clause 5: the `:NNN` spelling is owned, and ownership costs no ports.

    Owning a spelling the extractor never matched means first deciding which
    `:NNN` spans are line numbers at all. The corpus's 92 bare spans split three
    ways, and all three are seeded here on one line so a rule that only handles
    one shape cannot pass it: a continuation after an anchored path (`:100`,
    inside `_parse_frontmatter`), a stale continuation (`:81`, in the gap between
    `SKILLS_DIRS` and `_QUARANTINE_STATUSES`), and two port spellings that a
    number-blind rule would grade as
    line 8080 and 5173 of a Python file — which would have invented anchors out
    of `localhost:8080` and `vllm:8080` on the day it shipped.
    """
    line = ("`agent_mcp/skills.py:97`, body `:100` and stale `:81`; vLLM at "
            "`http://localhost:8080`, djev at `vllm:8080`, MC on `:5173`\n")
    graded = bare_anchor_citations(line)
    assert [g[0] for g in graded] == ["`:100`", "`:81`"], (
        f"the continuation rule graded {[(g[0]) for g in graded]}; it must take "
        "the two spans that continue the source path on the line and no others")
    assert all("8080" not in g[0] and "5173" not in g[0] for g in graded), (
        "a port was read as a line number, which is how owning this spelling "
        "would have manufactured 40+ false anchors across the corpus")

    _g, bad = anchor_span_report(line)
    assert bad == ["`:81`"], (
        f"a bare span was mis-reported as {bad}: `:100` is inside the function "
        "line names, `:81` sits in the gap between `SKILLS_DIRS` and "
        "`_QUARANTINE_STATUSES`")


def test_the_span_rule_grades_the_file_the_resolver_pointed_at(tmp_path, monkeypatch):
    """The one process boundary this rule crosses, put across on purpose.

    #2582 was filed because the resolution node read one root when the corpus
    cites several; a span rule bolted on beside it inherits the same seam, so a
    citation into the runtime data root has to be graded against the file the
    resolver actually returned — not against a same-named file in the checkout,
    and not against `ROOT` guessed a second time. The two copies disagree
    deliberately, and the span rule's verdict follows the copy under the data
    root, which is the only proof that `definition_spans` was handed the
    resolved path rather than a re-derived one.
    """
    rel = "eval/span_rule_probe.py"
    assert not (ROOT / rel).exists(), f"{rel} exists in the checkout; pick another"
    # The module's own data-root binding, not `app.paths`: `_resolve` reads this
    # name, so pointing it at `tmp_path` is what makes the citation resolve to a
    # file that exists in no checkout.
    monkeypatch.setattr(sys.modules[__name__], "ENV_DATA_ROOT", tmp_path)
    (tmp_path / "eval").mkdir(parents=True, exist_ok=True)
    probe = tmp_path / rel
    probe.write_text(
        "def data_root_copy():\n    return 2\n\n\n# a comment, no definition\n",
        encoding="utf-8")
    text = f"cites `$LLOYD_DATA/{rel}:4`, a comment in the data-root copy\n"
    graded = py_anchor_citations(text)
    assert len(graded) == 1, (
        f"the citation did not resolve to exactly one file: {graded}. It must "
        "exist ONLY under the data root — `resolve_citation` takes the first hit, "
        "so a checkout copy would be the honest answer and prove nothing")
    _span, target, line = graded[0]
    assert target == probe, f"resolved to {target}, not the file outside the tree"
    assert line == 4 and anchor_span_report(text)[1] == [f"$LLOYD_DATA/{rel}:4"], (
        "the anchor was not graded against the file the resolver pointed at: the "
        "copy outside the checkout has a bare comment at line 4 and has to be "
        "reported for that, which reading the checkout could not show")


def test_the_span_rule_sees_an_anchor_inside_a_table_cell():
    """Clause 3's extractor proof, on the form the corpus's anchors are written
    in. `architecture/threat-model.md` is a table of control citations, and so
    is every threat table that will follow it; an extractor whose `_CODE_SPAN`
    happened to need a line start would grade none of them and report a clean
    corpus.
    """
    row = "| T-99 | x | E | a threat that reads plausibly | `app/paths.py:100` |\n"
    graded, bad = anchor_span_report(row)
    assert graded, "an anchor inside a table cell was not extracted at all"
    assert bad == ["app/paths.py:100"], (
        f"app/paths.py:100 is a comment above `FAILURE_LEDGER_DB`, so the cell "
        f"has to be reported; got {bad}")
    clean = "| T-99 | x | E | a threat that reads plausibly | `app/paths.py:103` |\n"
    assert anchor_span_report(clean)[1] == [], (
        "app/paths.py:103 is the `FAILURE_LEDGER_DB` binding itself, so the rule "
        "has no tolerance for an anchor that is merely one line out")


ARCHIVE_DIR = ARCH / ".archive"

#: The sentence as it stood before #2582, kept as the fixture this node has to
#: catch. It told a reader that a doc describing something gone "is moved to
#: `architecture/.archive/` (gitignored)", present tense, in the page every new
#: author reads first.
ARCHIVE_CLAIM = "`architecture/.archive/` (gitignored)"

#: What the corrected sentence has to keep saying, and the commit the pre-fix
#: sentence is read from — this round's base, which stays an ancestor of `main`
#: however many docs land on top of it. `HEAD` is deliberately not the control:
#: the moment this fix is committed, `HEAD` is the page that passes.
ABSENT_CLAIM = "no `architecture/.archive/` directory is present"
PRE_FIX_INDEX = "828ce7a5"


def _live_preamble(text: str) -> str:
    """The part of `index.md` that speaks in the present tense: everything before
    the dated Review log. A log line is a record of what somebody believed on a
    date and stays as written; a preamble sentence is an instruction, and the two
    are not graded by the same rule — see the same split in
    `test_arch_review_states_the_archive_directory_is_absent_here`.
    """
    cut = text.find("## Review log")
    assert cut > 0, ("index.md lost its Review log section, so the split this "
                     "node grades by is no longer there")
    return text[:cut]


def test_index_md_sends_a_reader_to_history_rather_than_the_absent_archive():
    """Clause 4: the index's own archive sentence, and a node that reads it.

    Three facts, each checked rather than quoted:

    * `architecture/.archive/` is **not in this checkout** — `ls -d` on it is a
      `No such file`, which is why a present-tense "is moved to" there sent a
      reader to a path that is not there;
    * `.gitignore:192` carries `/architecture/.archive/`, and that pattern
      matches the *trailing-slash* spelling only — `git check-ignore
      architecture/.archive` returns rc=1. So "(gitignored)" was true of a rule
      and false of the box, and it was uncatchable by the git-ignore exemption in
      `unresolved_citations`, which asks the bare spelling;
    * retirements in this corpus are `git rm`'d and read back with `git show`,
      which is what `## Retired (in git history alone)` on the same page already
      does for one doc.

    So the fix is the sentence, and the check is this node rather than a reader:
    the preamble may not claim the archive is where a doc goes, must say the
    directory is absent, and must still name git history as where a retirement
    lives. The control runs the same predicate over the pre-fix page from git, so
    the node is shown to catch the sentence it exists for.

    The rule's *number* is pinned in this node too, below the two `check-ignore`
    calls. Those calls read only the return code and discard the line number
    `check-ignore -v` prints, so a hand commit inserting a line anywhere above the
    rule moved `.gitignore:192` — the number this node cites twice — and left the
    suite green. `328783f9` (#2115) inserted 7 lines into `.gitignore` above this
    rule, which is why the pin reads the file's bytes instead of trusting the
    citation. It pins that one line and nothing else: `architecture/index.md`'s
    Review log names a range ending at 192, and the other lines of that range
    belong to the `DENIED_GLOBS[0]` block this node must not assert on, so no pin
    here can cover them. To re-check that the pin bites: from a throwaway worktree
    (`conftest.py` refuses the production tree) prepend one blank line to
    `.gitignore` and run this file with `-k index_md_sends_a_reader` — it fails
    naming `.gitignore:192`, and exits 0 again once the file is restored.
    """
    text = _text("index.md")
    pre = _live_preamble(text)
    assert not ARCHIVE_DIR.exists(), (
        f"{ARCHIVE_DIR} exists again, so this node's premise moved — check whether "
        "retired docs are being kept there and re-read the sentence it pins")
    assert ARCHIVE_CLAIM not in pre, (
        "the index again tells a reader a retired doc is moved to a directory this "
        "checkout does not have")
    assert ABSENT_CLAIM in pre, (
        "the corrected sentence no longer says out loud that the archive directory "
        "is absent here, which is the half a new author needs")
    assert "git history" in pre, (
        "the corrected sentence no longer says where a retirement actually goes")
    assert "## Retired (in git history alone)" in text, (
        "the section the preamble points at is gone, so the pointer is the new "
        "version of the old bug")

    # The git rule the sentence mistook for a fact.
    probe = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-v",
                            "architecture/.archive"], capture_output=True, text=True)
    assert probe.returncode == 1, (
        f"`git check-ignore architecture/.archive` now says {probe.stdout.strip()!r}; "
        "the bare spelling the exemption asks about is the one that was never "
        "ignored, and this node's reading of the incident has to be re-checked")
    slashed = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-v",
                             "architecture/.archive/"], capture_output=True, text=True)
    assert slashed.returncode == 0, (
        "the trailing-slash spelling stopped matching a .gitignore pattern, so the "
        "word \"gitignored\" is now false in a different way — see .gitignore:192")

    # The rule's NUMBER, pinned to the file's own bytes. `check-ignore -v` prints
    # that number to stdout and the two asserts above throw it away, so until this
    # assertion the two `.gitignore:192` citations above — the docstring bullet and
    # the trailing-slash message — were unverifiable claims: an insertion anywhere
    # above the rule moved the number and left them both mis-pointing with the
    # suite green. .gitignore is DENIED_GLOBS[0] (scripts/automod/spec.py), so no
    # round can repair a red run here — the hand commit that moves the rule
    # re-points this index and those two citations with it.
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert len(gitignore.splitlines()) >= 192, (
        f"{ROOT / '.gitignore'} has {len(gitignore.splitlines())} lines, so "
        ".gitignore:192 — the line the two citations above name — is past the end "
        "of the file. Re-point them and this assertion in the hand commit that "
        "shortened the file.")
    assert gitignore.splitlines()[191] == "/architecture/.archive/", (
        ".gitignore:192 is no longer '/architecture/.archive/': line 192 of "
        f"{len(gitignore.splitlines())} reads {gitignore.splitlines()[191]!r}, so "
        "the rule has moved and the two citations in this node moved with it — the "
        "docstring bullet reading \".gitignore:192 carries "
        "`/architecture/.archive/`\", and the trailing-slash assert just above, "
        "whose message ends \"see .gitignore:192\". `git check-ignore -v` prints "
        "the real number and those asserts read only the return code, so this is "
        "the only rail over the live file's numbering. Re-point this assertion and "
        "both citations in the same hand commit that inserted the lines — "
        ".gitignore is DENIED_GLOBS[0] (scripts/automod/spec.py), so a round cannot "
        "fix it here.")

    before = subprocess.run(["git", "-C", str(ROOT), "show",
                            f"{PRE_FIX_INDEX}:architecture/index.md"],
                            capture_output=True, text=True)
    assert before.returncode == 0, before.stderr
    assert ARCHIVE_CLAIM in _live_preamble(before.stdout), (
        f"the control lost its bite: {PRE_FIX_INDEX}'s index.md no longer carries "
        "the sentence this node was written to catch, so the node is green with "
        "nothing left for it to catch")


def test_each_new_doc_is_linked_from_the_index_as_its_own_row():
    """Clause 2's positive half, pinned in the file this diff adds.

    `tests/test_architecture_index_parity.py` owns set equality over the whole
    corpus in both directions, and its link-names-a-doc node is red at this
    round's base for an unrelated reason: `4a6cdd54` removed
    `architecture/recall-research-2026-09-24.md` from git and left its
    `index.md` row standing, which item #1704 owns. This node asserts only what
    THIS diff contributes — each new slug is a cell in an index table row, so a
    reader reaches a new area by following the index rather than by knowing the
    filename. A table row and not any old mention: `index.md`'s own preamble
    tells a reader to go to a table rather than add a list item.
    """
    index = (ARCH / "index.md").read_text(encoding="utf-8")
    cells = {c.strip("[]() ")
             for line in index.splitlines() if line.startswith("|")
             for c in line.split("|") if c.strip()}
    for slug in (s[:-3] for s in NEW_DOCS):
        assert slug in cells, (
            f"[[{slug}]] is not a cell in an index.md table row — the doc is on "
            "disk but nothing routes to it, so it stays unreviewed in practice")


_WIKILINK = re.compile(r"\[\[([a-z0-9-]+)(?:\|[^\]]*)?\]\]")


@pytest.mark.parametrize("slug", NEW_DOCS)
def test_every_wikilink_in_a_new_doc_names_a_top_level_architecture_doc(slug):
    links = _WIKILINK.findall(_text(slug))
    assert links, f"{slug} wikilinks nothing, so it is unreachable from its neighbours"
    dangling = [s for s in set(links) if not (ARCH / f"{s}.md").exists()]
    assert not dangling, f"{slug} links [[slug]]s with no architecture/<slug>.md: {dangling}"


# --------------------------------------------------------------------------- #
# The #1699 docs, as review units
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("slug", NEW_DOCS)
def test_each_new_doc_says_what_it_does_not_cover(slug):
    """Clause 3: an inventory is not a verdict. `architecture/arch-review.md`
    opens with the failure mode of a doc that reads like an all-clear, and a
    section that exists but is empty is the same failure wearing a heading."""
    raw = _section(_text(slug), NOT_COVERED)
    body = " ".join(raw.split())
    bullets = [ln for ln in raw.splitlines() if ln.startswith("- ")]
    assert len(bullets) >= 4, (
        f"{slug} §{NOT_COVERED} names {len(bullets)} boundary as bullets. The "
        "boundary of an area is a list of what the NEXT reader has to go "
        "elsewhere for — every doc in `NEW_DOCS` carries at least 4, so a section trimmed to "
        "one line is boilerplate wearing the heading, not a boundary")
    assert len(body) >= 400, (
        f"{slug} §{NOT_COVERED} has {len(body)} chars of prose, under the 400 "
        "floor — a heading with a stub under it reads as an all-clear, which is "
        "the failure this section exists to prevent")


@pytest.mark.parametrize("slug", NEW_DOCS)
def test_each_new_doc_is_a_review_unit_the_moment_it_lands(slug):
    """The whole reason for the #1699 docs: `doc_slugs` globs the directory, so
    landing one is what makes the cadence able to read it. Pinned here rather
    than watched later because the glob is the mechanism, and a rename or a
    move into a subdirectory would quietly un-make the unit."""
    from workers.sources.arch_review import doc_slugs
    assert (ARCH / slug).exists()
    assert slug.removesuffix(".md") in set(doc_slugs(ROOT))


# ── #1763: the citation that left main red, and the green it could buy by erasure ──


def test_the_identity_file_is_still_cited_and_lands_outside_the_repo():
    """Row 1 of `authority-surfaces.md` is the vault identity file, and the only
    spelling of it this resolver can resolve is the one rooted at the vault.

    `_resolve` has three branches (line 138): `$LLOYD_DATA/` to the data root, `~/`
    to the home directory, everything else to the source tree. The file header says
    why the second exists — a repo-rooted check calls the moved store absent — and
    These architecture docs spell vault paths with that prefix (`measurement.md`,
    `vault-protection.md`, `workers-jobs.md` all cite `~/obsidian/lloyd/bench`).
    Row 1 spelled the identity file `lloyd/SOUL.md`: no prefix, contains a slash, so
    `_resolve` took the default branch and asked the source tree for
    `<repo>/lloyd/SOUL.md`, which exists nowhere — `git ls-files lloyd/` is empty,
    and the deny-set entry the row is describing is spelled
    `~/obsidian/lloyd/SOUL.md` in the code (`app/harness/protected_paths.py:154`).
    That is main's red node, and the fix is the row's root, not a checker that stops
    looking.

    Asserted in three parts, because deleting the citation is the other way to get
    a green here and a doc that cites nothing is an all-clear:

    - the row still names the file;
    - `cited_paths` — the same extraction the graded check runs — lands a path under
      the home directory for it, and none under the source tree;
    - the gate's prompt-surface trigger really does key on the bare name, which is
      the half of the row that needs no root and so is not a claim about paths.
    """
    text = _text("authority-surfaces.md")
    assert "SOUL.md" in text, (
        "row 1 no longer cites the identity file at all: the checker is green "
        "because it has nothing left to check")

    cited = cited_paths(text)
    # The account home, not `$HOME`: inside a gate the two differ, and the docs
    # spell `~/obsidian/…` meaning the account's — the farm there carries the vault
    # only as a symlink, so asserting against `$HOME` pins whichever spelling the
    # process happened to expand, which is not the claim this row makes.
    rooted = ACCOUNT_HOME / "obsidian" / "lloyd" / "SOUL.md"
    hits = [p for p, _line in cited if p.name == "SOUL.md"]
    assert hits == [rooted], (
        f"the identity-file citation resolves to {[str(h) for h in hits]}, not to "
        f"{rooted} — a repo-relative spelling is what left main red")
    assert rooted.exists(), (
        f"{rooted} is not on disk, so the graded check would be red again for a "
        "reason this node's own assertion cannot tell apart from the old one")

    # The control that says the checker still rejects an unrooted vault path, so
    # this node cannot be satisfied by a resolver that stopped caring.
    unrooted = cited_paths("see `lloyd/SOUL.md` for the classes")
    assert unrooted == [(ROOT / "lloyd" / "SOUL.md", None)], unrooted
    assert not unrooted[0][0].exists(), (
        "the repo-relative spelling resolved, so the red node this item files "
        "would no longer be red — the positive control has stopped controlling")

    from scripts.automod.gate import Gate
    assert "SOUL.md" in Gate.PROMPT_SURFACE_VAULT, Gate.PROMPT_SURFACE_VAULT


# ── #1763 clause 2: green by fixing, not by hiding ─────────────────────────────
#
# The named node failed at base `eb889136`, and a red node stops being red three
# ways without anything being fixed: mark it out of the gate's mark expression,
# mark it `skip`/`skipif`/`xfail`, or delete it. This file's graded check is the one
# an author can defuse from inside the file, so clause 2 is pinned over the seam the
# gate actually crosses — `scripts/automod/gate.py` builds an argv and a child
# interpreter runs it (`TESTS_MARK_EXPR` at `scripts/automod/gate.py:326`) — rather
# than by reading decorators off the source.

THIS_FILE = Path(__file__).resolve().relative_to(ROOT).as_posix()

#: The node #1763 files, spelled with its parametrisation. Named exactly, because
#: "the check is green" is equally true of a check that is no longer collected.
NAMED_NODE = ("test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree"
              "[authority-surfaces.md]")

#: Anchored to a decorator at the start of a line, or to a call of the runtime
#: form. A substring scan over the source is not a check: it matches this file's
#: own prose about the markers it forbids, which is exactly what an author who
#: wanted to hide a node would write.
_HIDE_RE = re.compile(
    r"^\s*@pytest\.mark\.(?:live_vault|fault_injection|skip|skipif|xfail)\b"
    r"|\bpytest\.(?:skip|skipif|xfail)\s*\("
    r"|\bpytest\.param\s*\("
    r"|\bskip(?:if)?\s*=\s*[\"']",
    re.M)

#: The one node this file is allowed to hold off the gate's hard rung (#4260
#: clause 3), and why it earns it: its assertion counts `^- entity:` rows in
#: `$DATA_ROOT/_pipeline/vault-derived/facts/QMD/`, a store nightly re-extraction
#: rewrites between rounds — `QMD-state.md` and `QMD-event.md` were both rewritten at
#: 16:55 on 2026-11-18 — which is exactly the case `pytest.ini`'s `live_vault` rule
#: exists for. The exemption is spelled as a node id, not as "any marked node": the
#: selection asserts in #1763's node name it, and the scan below refuses any OTHER
#: node that grows a mark or a runtime skip, so the ban #1763 wrote keeps its teeth.
HUB_REMEASURE_NODE = "test_memory_doc_hub_fraction_matches_the_live_fact_store"


def _hide_markers_outside_the_hub_node(src: str) -> list[str]:
    """Every hide marker in this file that sits OUTSIDE `HUB_REMEASURE_NODE`.

    #1763 clause 2 asked for `_HIDE_RE.findall(src) == []` — the whole file clean of
    markers. #4260 clause 3 requires one marker, `@pytest.mark.live_vault`, on one
    named node, so the ban moves from "none anywhere" to "none outside the one the
    acceptance names", and it moves by name rather than by loosening the pattern: the
    exempt span is located by parsing the file (decorators included, since the
    decorator is the marker), so a mark on any other function, a `pytest.mark.skipif`
    at module level, or a `skip=` keyword inside a parametrize all fall outside it and
    still fail. Both nodes that enforce this (#1763's and #2625's) read this one
    measurement, so the two cannot disagree about what is exempt.

    (And the prose above is itself graded by this scan: `_HIDE_RE` reads source text,
    not code, so writing the pattern out as a quoted literal in a docstring is matched
    by it like any other occurrence — which is the right outcome for a ban that has to
    survive a reader who only skims.)
    """
    fn = [n for n in ast.parse(src).body
          if isinstance(n, ast.FunctionDef) and n.name == HUB_REMEASURE_NODE]
    assert len(fn) == 1, (
        f"{HUB_REMEASURE_NODE} is {len(fn)} top-level functions in this file, not 1, "
        "so the file's one exemption has no single span to be checked against — the "
        "exemption is a name, and a name that does not resolve is not an exemption")
    lines = src.splitlines(keepends=True)
    first = min([fn[0].lineno] + [d.lineno for d in fn[0].decorator_list])
    last = max([fn[0].end_lineno] + [getattr(d, "end_lineno", d.lineno)
                                     for d in fn[0].decorator_list])
    lo = sum(len(line) for line in lines[:first - 1])
    hi = sum(len(line) for line in lines[:last])
    # `_HIDE_RE` begins with `\s*`, so a decorator's match starts on the blank lines
    # above it and would otherwise fall outside a window that begins at the decorator.
    # Back the edge up over whitespace only — never over another statement's text.
    while lo > 0 and src[lo - 1] in " \t\r\n":
        lo -= 1
    return [m.group(0) for m in _HIDE_RE.finditer(src) if not lo <= m.start() < hi]


def _pytest(extra: list[str]) -> subprocess.CompletedProcess:
    """Run pytest in a child interpreter, the way the gate's rung does."""
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *extra],
        cwd=ROOT, capture_output=True, text=True, timeout=300)


def test_the_gate_selection_drops_nothing_and_the_named_node_passes():
    """Clause 2, across the process boundary: pytest's own selection and pytest's
    own per-node verdicts, not a reading of the source.

    One `-v` run under the gate's mark expression answers every half:

    - `--collect-only` with and without `-m "not live_vault and not
      fault_injection"` collect the same nodes **except the one node this file names
      out of hand** (`HUB_REMEASURE_NODE`, #4260 clause 3), so nothing in this file
      was moved out of the gate's reach by an author with a red check;
    - the run reports one **PASSED line** per node collected less this one, so a
      skipped or xfailed node cannot hide inside a passing exit code;
    - the node #1763 files — `test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree`
      `[authority-surfaces.md]` — is among them and is reported PASSED **by
      name**, which is the verdict this item was filed for;
    - exit code 0, and no `skipped`/`xfailed` anywhere in the output.

    This node is the one exclusion, and it is a recursion guard, not a dodge: a node
    that runs its own file runs itself again — measured at 298 live pytest processes
    before it was bounded. The arithmetic carries that honestly, and every count
    below is derived from collection rather than quoted from a triage — the numbers
    this paragraph used to carry (23 collected, 22 reported) had been stale since
    #1792 added to the file, and a stale count here is a count nobody can use to
    notice a node going missing. This node's own verdict is what the gate's
    full-suite run records with no exclusion in it.
    """
    from scripts.automod.gate import TESTS_MARK_EXPR

    unfiltered = [ln for ln in (_pytest(["--collect-only", "-q", THIS_FILE]).stdout
                                .splitlines()) if "::" in ln]
    gated = [ln for ln in (_pytest(["--collect-only", "-q", "-m", TESTS_MARK_EXPR,
                                    THIS_FILE]).stdout.splitlines()) if "::" in ln]
    dropped = sorted(set(unfiltered) - set(gated))
    assert dropped == [f"{THIS_FILE}::{HUB_REMEASURE_NODE}"], (
        f"the gate's selection ({TESTS_MARK_EXPR!r}) deselected {dropped}. This file "
        f"holds exactly one node off the hard rung — {HUB_REMEASURE_NODE}, which "
        "#4260 clause 3 requires to be `live_vault` because it counts rows in a fact "
        "store that nightly re-extraction rewrites. Anything else moved out of the "
        "gate's reach is the #1763 failure this node was written for, and an empty "
        "list here means the exempt node was deleted rather than marked")
    assert unfiltered, "collection found no nodes at all — the check is empty"
    assert any(HUB_REMEASURE_NODE in node for node in unfiltered), (
        f"{HUB_REMEASURE_NODE} is not collected even unfiltered, so the file's one "
        "exemption is a mark on nothing — the deletion half of #1763's three ways")
    assert any(NAMED_NODE in node for node in gated), (
        f"{NAMED_NODE} is no longer collected: the red node was removed rather "
        "than fixed")

    src = (ROOT / THIS_FILE).read_text(encoding="utf-8")
    hidden = _hide_markers_outside_the_hub_node(src)
    assert hidden == [], (
        "this file carries a marker that takes a node off the hard rung, outside the "
        f"one node #4260 names: {hidden}")

    this_node = (f"{THIS_FILE}::"
                 "test_the_gate_selection_drops_nothing_and_the_named_node_passes")
    ran = _pytest(["-v", "-m", TESTS_MARK_EXPR, "--deselect", this_node, THIS_FILE])
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, out[-1500:]
    low = out.lower()
    assert "skipped" not in low and "xfail" not in low, out[-1500:]
    assert f"{len(gated) - 1} passed" in out, out[-400:]

    passed = [ln for ln in out.splitlines() if " PASSED" in ln]
    assert len(passed) == len(gated) - 1, (
        f"{len(gated)} nodes collected, {len(gated) - 1} run, only {len(passed)} "
        f"report PASSED — a verdict is missing, not passing: "
        + "\n".join(ln for ln in out.splitlines()
                    if "::" in ln and " PASSED" not in ln))
    named = [ln for ln in passed if NAMED_NODE in ln]
    assert len(named) == 1, (
        f"{NAMED_NODE} is not reported PASSED by name, so the node this item was "
        f"filed for has no recorded verdict: {named}")


#: The node #2645 was filed against, spelled with its parametrisation, for the
#: same reason `NAMED_NODE` above is: "the check is green" is equally true of a
#: check that no longer runs. This one is the red node the item names; the node
#: above is the one #1763 filed.
FILED_NODE = ("test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree"
              "[voice.md]")


def test_a_home_prefixed_citation_resolves_under_the_gate_s_nested_home(tmp_path,
                                                                        monkeypatch):
    """Clause 1's mechanism, over two directories this node builds itself.

    The gate's `tests` rung runs candidate code with `HOME=<round>/home` and
    `LLOYD_DATA=<round>/home/lloyd-data` (`scripts/automod/gate.py::_child_env`).
    That home is a farm that by design carries neither `lloyd` nor `lloyd-data`
    (`scripts/automod/worktree.py::HOME_LINK_SKIP`), and it sits INSIDE the account
    home. Both facts are load-bearing here, so the fixture reproduces both: an
    account home holding the one real file, and a round home nested three levels
    below it holding nothing.

    Two defects compounded, and the node below fails on each of them separately.
    `_resolve` expanded `~/` against `Path.home()`, so a doc's `~/lloyd-data/…`
    pointed at the empty farm; and `_rel_within` tried `ACCOUNT_HOME` before
    `HOME`, which is true of anything under the account home — the farm included —
    so the recovered relative name carried the whole nesting and no root could
    re-find it. The result was a citation that is true of this box reported as a
    missing file, on nine architecture docs, in rounds that had changed none of
    them: `base_probe: probed 4 file(s) at base 5592e75c in a fresh data root: 16
    already failing` (`~/.local/state/lloyd-automod/rounds/SM_20261013_060835/gate.json`).
    """
    mod = sys.modules[__name__]
    account = tmp_path / "account"
    (account / "lloyd-data").mkdir(parents=True)
    real_file = account / "lloyd-data" / "workers.db"
    real_file.write_text("not really sqlite", encoding="utf-8")
    round_home = account / "lloyd-work" / "R_ONE" / "home"
    round_home.mkdir(parents=True)
    vault, data = account / "obsidian", account / "lloyd-data"
    for name, value in (("HOME", round_home), ("ACCOUNT_HOME", account),
                        ("DATA_ROOT", data), ("VAULT_ROOT", vault),
                        ("ENV_DATA_ROOT", tmp_path / "round-data")):
        monkeypatch.setattr(mod, name, value)
    monkeypatch.setattr(mod, "CITATION_ROOTS",
                        (("checkout", ROOT), ("vault", vault),
                         ("data", data), ("home", account)))

    m = _CITATION.match("~/lloyd-data/workers.db")
    assert m and m.group("pre") == "~/", (
        "the extractor no longer reads `~/lloyd-data/workers.db` as a home-prefixed "
        f"citation, so everything below answers a question nobody asked: {m}")

    resolved = _resolve(m.group("pre"), m.group("path"))
    assert resolved == real_file, (
        f"`~/` expanded against the moved home rather than the account home, which is "
        f"exactly how a true citation goes missing at the gate: {resolved}")
    assert resolve_citation(resolved) == real_file, (
        "a citation pointing at a file that exists came back unresolved")

    # The second defect, which the fix above would hide on its own: a path that
    # lands under the round home by some other route — a `$LLOYD_DATA/` citation,
    # or any caller handing `citation_roots` a path it built elsewhere — has to
    # give back the spelling the doc wrote, not the nesting it was found under.
    inside_farm = round_home / "lloyd-data" / "workers.db"
    assert _rel_within(inside_farm) == Path("lloyd-data/workers.db"), (
        "the account home swallowed a path under the round home, so the relative "
        f"name came back carrying the nesting: {_rel_within(inside_farm)}")
    assert resolve_citation(inside_farm) == real_file, (
        "the same file resolved through one spelling and not the other, which is the "
        "half that makes the guard depend on which root won the first match")


def test_the_filed_node_passes_with_home_and_the_data_root_redirected():
    """Clause 1 across the process boundary the gate actually crosses.

    `_pytest` above inherits this process's environment, and that is why the tree
    could read green locally for a day while every gate round carried seven red
    nodes: the failure needed the pair `Gate._child_env` sets, `HOME` and
    `LLOYD_DATA`, moved together. This node rebuilds that pair in a child
    interpreter and asks pytest — not this file — for the verdict on the node #2645
    names.

    The farm mirrors `worktree.py::ensure_round_home` instead of inventing a smaller
    one, because `~/.local/state/lloyd-automod/…` and `~/.config/…` citations in the
    corpus resolve *through* those symlinks: a home without them would fail here for
    a condition the gate never produces, which is the false alarm this suite has
    been paying for all round. `lloyd` is the checkout and `lloyd-data` is the
    round's own empty one, the two entries the farm withholds from the account.

    It is built UNDER the account home — `<ACCOUNT_HOME>/lloyd-work/<name>/home`,
    the layout `round_home` and `round_data_root` produce — and not under
    `tmp_path`, because the nesting IS the condition: a farm standing outside the
    account home can never be swallowed by it, so a `/tmp` layout would leave the
    `_rel_within` order unexercised and let a regression pass on a layout the gate
    does not build. Scope, said plainly: what this node pins across the child
    boundary is the `~` expansion; the ordering defect is pinned by the node above,
    where both homes are fixtures this file controls.
    """
    import shutil

    from scripts.automod.gate import TESTS_MARK_EXPR
    from scripts.automod.worktree import HOME_LINK_SKIP

    nesting = ACCOUNT_HOME / "lloyd-work" / f"check-2645-{os.getpid()}"
    home = nesting / "home"
    home.mkdir(parents=True)
    data = home / "lloyd-data"          # the round's own: real, and empty
    data.mkdir()
    try:
        for entry in sorted(Path.home().iterdir()):
            if entry.name in HOME_LINK_SKIP:
                continue
            try:
                (home / entry.name).symlink_to(entry)
            except OSError:
                pass
        (home / "lloyd").symlink_to(ROOT)
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--no-header", "-p",
             "no:cacheprovider", "-m", TESTS_MARK_EXPR, f"{THIS_FILE}::{FILED_NODE}"],
            cwd=ROOT, env=dict(os.environ, HOME=str(home), LLOYD_DATA=str(data)),
            capture_output=True, text=True, timeout=300)
    finally:
        # What lives under here is symlinks plus two empty directories, and
        # `rmtree` descends the link tree without following it, so nothing of the
        # account's own is in reach; the `finally` keeps a failure from leaving a
        # stray farm behind for the next round to trip over.
        shutil.rmtree(nesting, ignore_errors=True)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-2000:]
    assert "1 passed" in out, (
        "the child run recorded no passing verdict: an unmatched or deselected node id "
        f"also exits 0, and would read here as the fix working: {out[-600:]}")


# ── #2625 clause 2: those three nodes green because the page was re-measured ───
#
# The two reds #2625 filed were prose drift on `ambient-context-injection.md` — a
# line anchor `840bb0e8` left pointing at a `#:` comment when the function it names
# moved below it, and a collected count `14333737` left at 17 when it added the
# node that made it 18 — so the fix is a doc edit and the only enforcement that
# these three verdicts are green *by passing* is this: the ids still collected under
# the gate's own selection, and reported PASSED by a child pytest.

#: Two of the three nodes #2625 files, spelled as pytest spells them — the
#: parametrised one with its id, because an id that is no longer collected is
#: exactly the failure this guard exists for.
RED_NODES_2625 = (
    "test_the_ambient_page_states_the_command_its_collected_counts_came_from",
    "test_every_line_anchor_in_an_architecture_doc_lands_inside_a_definition"
    "[ambient-context-injection.md]",
)

#: The third node the item names. Its verdict cannot be read from a run this file
#: starts: it runs the file, so running it from here would run this node inside it.
SELF_RUNNER_2625 = "test_the_gate_selection_drops_nothing_and_the_named_node_passes"


def test_the_nodes_2625_files_are_green_with_nothing_hidden():
    """#2625 clause 2: the three nodes that item names are green because the page
    was re-measured, not because any of them came off the rung.

    The three ways a red node stops reading red with nothing fixed — moved out of
    the gate's mark expression, marked `skip`/`skipif`/`xfail`, or deleted — are the
    ones #1763 lists above, and they are graded here over the ids #2625 files rather
    than over the file in general. A child pytest asked with
    `scripts.automod.gate.TESTS_MARK_EXPR` still collects all three of them, the
    source carries no marker over them that could have taken one out, and the two
    that a node here may run report **PASSED by name** with no `skipped` or
    `xfailed` line in that run. None of the three is the file's single #4260
    exemption, so the marker scan below reads the same exemption-aware measurement
    #1763's node reads.

    The third is this file's own selection node, and the bargain it makes about
    itself applies unchanged to it: excluded by id, which is visible in the argv
    below, never by a mark, which is what the collection assert above would catch.
    Its verdict is the one the gate's full-suite run records with no exclusion in
    it, and its half here is collection plus the marker scan.
    """
    from scripts.automod.gate import TESTS_MARK_EXPR

    gated = [ln for ln in (_pytest(["--collect-only", "-q", "-m", TESTS_MARK_EXPR,
                                    THIS_FILE]).stdout.splitlines()) if "::" in ln]
    missing = [n for n in RED_NODES_2625 + (SELF_RUNNER_2625,)
               if not any(n in ln for ln in gated)]
    assert missing == [], (
        f"{missing} is no longer collected under the gate's selection "
        f"({TESTS_MARK_EXPR!r}): the node #2625 names was deleted or marked out of "
        f"the hard rung rather than fixed. {len(gated)} nodes are collected here")

    src = (ROOT / THIS_FILE).read_text(encoding="utf-8")
    # #4260 clause 3 put one `live_vault` mark in this file, on a node none of the
    # three ids named here is; the scan is the same one #1763's node reads, so both
    # enforce one exemption list and neither can be widened on its own.
    hidden = _hide_markers_outside_the_hub_node(src)
    assert hidden == [], (
        "this file carries a marker that takes a node off the hard rung, outside the "
        f"one node #4260 names: {hidden}")

    ran = _pytest(["-v", "-m", TESTS_MARK_EXPR]
                  + [f"{THIS_FILE}::{n}" for n in RED_NODES_2625])
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, out[-1500:]
    low = out.lower()
    assert "skipped" not in low and "xfailed" not in low, out[-1500:]
    for node in RED_NODES_2625:
        named = [ln for ln in out.splitlines() if node in ln and " PASSED" in ln]
        assert len(named) == 1, (
            f"{node} has no single PASSED line, so a node #2625 was filed for has "
            f"no recorded verdict: {named}")


# ── #1760 clause 4: the deny-set rows cite symbols, not moved line numbers ────
#
# Row 3 of `authority-surfaces.md` pinned `PROTECTED_WRITE_ROOTS` to
# `app/harness/protected_paths.py:148` and `write_deny_reason` to
# `app/harness/protected_paths.py:195`, and the "Protected." bullet pinned the
# vault-root agreement to `app/paths.py:109`. All three of those numbers were
# already wrong or were going to be: the two in row 3 sat a constant-definition
# away from their real lines, and the `app/paths.py` one had been copied there
# from a comment in the very module it describes, which is how a rotting pointer
# reaches the doc layer — `app/paths.py:11` was the number the code's own comment
# carried, and line 11 is prose about `HOME=<round>/home`. A symbol citation cannot
# drift that quietly: `app.paths.VAULT_ROOT` is either in the module or it is not.
#
# Scope is deliberate and is asserted, not assumed. The doc still cites line
# numbers elsewhere (`app/harness/safety.py:417`, `agent_mcp/builtin_fs.py:238`,
# `agent_mcp/vault.py:1608`), and this guard must leave them alone — a doc-wide
# ban would be a different rule than the one clause 4 states, and would be
# satisfied by deleting citations rather than replacing them.

#: Matches `app/paths.py:<n>` and `<…>protected_paths.py:<n>` alike, which is
#: exactly the set clause 4 names: the vault-root pointer, and the two pointers
#: that stand in for `PROTECTED_WRITE_ROOTS` and `write_deny_reason`.
PATHS_LINE_CITATION = re.compile(r"paths\.py:\d+")

#: Any line citation at all, for the control that the doc still cites lines.
ANY_LINE_CITATION = re.compile(r"[\w/.-]+\.py:\d+")

#: The three citations as they stood at base `a820d20b`, kept as the fixture the
#: reader has to catch.
STALE_ROW3_CITATIONS = (
    "`PROTECTED_WRITE_ROOTS` at `app/harness/protected_paths.py:148`, "
    "`write_deny_reason` at `app/harness/protected_paths.py:195`")
STALE_VAULT_CITATION = "`app/paths.py:109` is where `VAULT_ROOT` agrees with it."


def _row3_and_protected_bullets(text: str) -> str:
    """Row 3 of the ladder table plus the "Protected." bullet — the two places
    clause 4 names, extracted so the assertion is about them and not about an
    incidental line elsewhere in the file."""
    row = re.search(r"^\| 3 \|.*$", text, re.MULTILINE)
    bullet = re.search(r"^- \*\*\"Protected\.\"\*\*.*?(?=^- \*\*|\n## )",
                       text, re.MULTILINE | re.DOTALL)
    assert row and bullet, (
        "row 3 or the \"Protected.\" bullet is missing or renamed, so the section "
        "clause 4 governs is no longer there to be checked")
    return row.group(0) + "\n" + bullet.group(0)


def test_authority_surfaces_cites_the_denied_paths_by_symbol_not_line():
    """Clause 4: no `paths.py:<line>` citation survives in the doc, and the two
    sections that carried the three still name all three symbols.

    The second half is what stops "no citations" being won by deletion: row 3 and
    the bullet have to keep saying `PROTECTED_WRITE_ROOTS`, `write_deny_reason` and
    `app.paths.VAULT_ROOT`, so the only green is one that still tells the reader
    which module decides. The reader is then shown to catch each pre-fix spelling,
    and to leave the doc's other line citations alone — the scope of the clause,
    not an accident of the pattern.
    """
    text = _text("authority-surfaces.md")
    assert PATHS_LINE_CITATION.findall(text) == [], PATHS_LINE_CITATION.findall(text)

    scope = _row3_and_protected_bullets(text)
    for symbol in ("PROTECTED_WRITE_ROOTS", "write_deny_reason", "app.paths.VAULT_ROOT"):
        assert symbol in scope, (
            f"{symbol} is no longer named where clause 4 says it must be cited by "
            "symbol — a doc that cites nothing is an all-clear, not a fix")

    stale = STALE_ROW3_CITATIONS + " … " + STALE_VAULT_CITATION
    assert PATHS_LINE_CITATION.findall(stale) == ["paths.py:148", "paths.py:195",
                                                  "paths.py:109"], (
        "the reader does not see the citations this round removed, so the assertion "
        "above is an empty pattern over an empty corpus")
    others = [c for c in ANY_LINE_CITATION.findall(text)
              if not c.endswith("paths.py:" + c.split(":")[-1])]
    assert len(others) >= 3, (
        f"the doc cites no other line numbers ({others}), so this guard could not "
        "tell a scoped rule from a doc-wide ban")
    assert any("safety.py:" in c for c in others) and any("vault.py:" in c for c in others), (
        f"the untouched citations this round left alone are missing: {others}")


#: The fixture the exemption exists for: a path `.gitignore` keeps out of every
#: tree, which docs cite as real on this box. It was the extension's
#: `manifest.json` until #1701 tracked it; `data/tool_overrides.yaml` is the same
#: shape (ignored by its own rule, cited by `architecture/data-home.md` and
#: others, present only in the live checkout).
IGNORED_CITATION = ROOT / "data/tool_overrides.yaml"
FICTION_CITATION = ROOT / "app/paths/no_such_module_really.py"
OUTSIDE_CITATION = HOME / "lloyd-data/eval/nope"


def test_an_ignored_citation_is_exempt_and_a_fictional_one_is_not():
    """The exemption control, in both directions, because an always-empty
    `unresolved_citations` and a correctly-empty one look identical in the report.

    Three citations, three verdicts: the git-ignored runtime file is exempt, a
    fabricated module under no ignore pattern is reported, and a path outside the
    repo (`$LLOYD_DATA`-style, which is what the extractor resolves against home)
    is reported rather than silently skipped — the exemption is about git's
    coverage of *this* tree, not about paths it cannot see. Then the two
    preconditions of the exemption are themselves asserted, so the node cannot
    rot into a no-op: if `.gitignore` stops matching that file, or starts
    matching the fabricated path, the exemption is no longer what is making the
    main node green and this node says so.
    """
    cited = [(IGNORED_CITATION, None), (FICTION_CITATION, None), (OUTSIDE_CITATION, None)]
    unresolved = [Path(p) for p in unresolved_citations(cited)]
    assert IGNORED_CITATION not in unresolved, (
        "the git-ignored citation was still reported, so a doc that tells "
        "the truth about an untracked file cannot pass from a worktree")
    assert FICTION_CITATION in unresolved, "a fabricated repo path slipped through"
    assert OUTSIDE_CITATION in unresolved, (
        "a path outside the repo was exempted; the exemption is for git's blind "
        "spots inside the tree, not for paths git never addresses")
    assert IGNORED_CITATION in git_ignored([IGNORED_CITATION]), (
        f"{IGNORED_CITATION} is no longer git-ignored, so the exemption is dead code "
        "and the main node is passing for the wrong reason")
    assert FICTION_CITATION not in git_ignored([FICTION_CITATION]), (
        "the fabricated path is git-ignored, which makes it a useless negative control")


# ── #1787: the compaction-recall runner, the presets its flag takes, and the
# ── second sense of "arm" they live in ──────────────────────────────────────
#
# `architecture/context-window.md` delegated two "ships off until compared"
# `compaction` flags to `architecture/measurement.md` as the doc that owned the
# comparison, and measurement.md named none of them: at base `d00f56d0` greps for
# `summary_persisted`, `memory_flush`, `persist_summary` and `summary_legacy` over
# it returned 0 hits, and the only "compact" line in the file was the tracked
# baseline-filename list under §Two roots — a pin, not an arm. What made the
# pointer worse than empty was that measurement.md's own §The arms defines an arm
# as "a directory under `eval/`" and holds that table set-equal to `eval/*`, while
# `summary_persisted` and `memory_flush` are `--arms` values of one runner. So the
# row the item first suggested is the one shape that cannot work: the set-equality
# node above would grade it as named-but-absent. The content had to be its own
# `## ` section, and these nodes are what stop that section from being a paragraph
# nobody can falsify — the preset list is read off the runner's `ARMS` dict, and
# the compared column off the baseline artifacts it writes.
#
# One thing the measurement changed about the contract. Clause 2 asked for the two
# flags to be recorded as "the uncompared pair", and they are not:
# `eval/baselines/compaction-summary-arms-2026-09-25.json` carries twelve kept rows
# per preset and a `paired_vs_summary_legacy` block, and
# `eval/measurements/compaction-summary-arms-2026-09-25.md` rules both flags stay
# off. Writing "uncompared" would have made this doc the third place a stale claim
# is copied to, so the section says what was measured and what is still unmeasured
# (D2's cross-turn reuse question, which no preset in `ARMS` can ask). The numbers
# below are what makes that reading re-measurable rather than a nicer sentence.

#: The runner whose `--arms` values the new section inventories. Cited in
#: backticks, never as a wikilink: `[[compaction-recall]]` would have to be a
#: top-level architecture doc for
#: `test_every_wikilink_in_a_new_doc_names_a_top_level_architecture_doc` to
#: tolerate it, and it is not a doc at all.
RUNNER_REL = "eval/run_compaction_recall_eval.py"

#: Where the runner is read from. `RUNNER_REL` does double duty — it is the string the
#: doc cites and the path the dict is read at — so the two are split: a control that wants
#: to point the READ somewhere else has to patch this and leave the citation alone, or it
#: silently changes what the section is required to quote (#3639 clause 4).
RUNNER_PATH = ROOT / RUNNER_REL

#: The config-table cell #1787 rewrote, kept verbatim from base `d00f56d0` so the
#: node that forbids it is known to match something.
OLD_CONTEXT_WINDOW_ROW = (
    "| `compaction.persist_summary` | false | fold vs regenerate, one or the "
    "other. Off until the `summary_persisted` arm of "
    "`eval/run_compaction_recall_eval.py` is compared |")

#: The disclosure clause 5 removes, as it stood at base `d00f56d0`. Compared
#: whitespace-flattened, because the doc wrapped it over three lines.
OLD_DISCLOSURE = ("Neither is named in [[measurement]], which is filed #1787; "
                  "until that lands, the runner is the only place the "
                  "comparison is defined.")

#: The three summary presets, in the order the doc scores them.
SUMMARY_PRESETS = ("summary_legacy", "summary_persisted", "memory_flush")

#: The run that answered the two flags, and its write-up. Both are tracked, and
#: both are cited by the section, so a reader gets the artifact from the prose.
SUMMARY_RUN = EVAL / "baselines/compaction-summary-arms-2026-09-25.json"
SUMMARY_WRITEUP = EVAL / "measurements/compaction-summary-arms-2026-09-25.md"

_H2 = re.compile(r"^## (.+)$", re.M)

#: A row of the preset table: first cell a preset in backticks, second cell the
#: compared marker plus the kept-row count the doc claims for it.
#:
#: The first-cell charset is `_ARMS_ROW`'s (`[a-z0-9._-]`) and not a narrower one.
#: A name this pattern cannot parse does not fail: it yields no row at all, and both
#: preset nodes reach the table only through `preset_rows()`, so an unparsed row is
#: invisible to the set-equality that exists to refuse it. The tree's real `--arms`
#: values carry hyphens (`enforce-off`, `shadow-gold-sample`), so the spelling that
#: went unseen was the ordinary one, not an edge case (#3587).
_PRESET_ROW = re.compile(r"^\|\s*`([a-z0-9._-]+)`\s*\|\s*(yes|no)"
                         r"(?:\s*\((\d+)(?: of (\d+))? kept\))?\s*\|", re.M)

#: `[[measurement]] §Section`, as the two delegates spell it. The capture stops at
#: a colon so a reference may name a section with a sub-clause in its heading; the
#: heading match is by unique prefix, which is what a hand-written §-ref is.
_MEASUREMENT_REF = re.compile(r"\[\[measurement\]\] §([A-Za-z][^,.;)\n]*)")


def _flat(text: str) -> str:
    """Text with every run of whitespace collapsed to one space. The doc is
    hand-wrapped at ~78 columns, so any sentence long enough to matter contains a
    newline, and a fixture asserted against the raw bytes fails for where the
    author broke the line."""
    return " ".join(text.split())


def _h2_sections(text: str) -> dict[str, str]:
    """Every top-level `## ` section of a doc, in file order. `### ` is not a
    boundary here, which is the whole reason #1787's content could not be a `### `
    child of §The arms: `_section()`'s window, and so the graded table's window,
    runs to the next `## `."""
    hits = list(_H2.finditer(text))
    return {m.group(1).strip():
            text[m.end(): (hits[i + 1].start() if i + 1 < len(hits) else len(text))]
            for i, m in enumerate(hits)}


def recall_section(text: str) -> tuple[str, str]:
    """The one `## ` section that cites the runner — the section #1787 added."""
    hits = [(head, body) for head, body in _h2_sections(text).items()
            if f"`{RUNNER_REL}`" in body]
    assert len(hits) == 1, (
        f"{RUNNER_REL} is cited by {len(hits)} `## ` sections of measurement.md; "
        "the nodes below need exactly one to grade (a second citation belongs in "
        "the section that already has it)")
    return hits[0]


def runner_presets() -> list[str]:
    """The keys of the runner's `ARMS` dict, read by executing the module: what
    `--arms` actually accepts, so the doc is checked against the parser and not
    against a transcription of the list in prose.

    `RUNNER_PATH` is read at CALL time, which is the only reason a control can aim this at
    a scratch copy of the runner and have the node above count a dict it did not write
    (#3639 clause 4). Anything bound at import — a default argument, or a closure over the
    path — would make that patch a no-op and the control would grade the real runner while
    reporting that it graded the copy, which is the worse failure: it stays green.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_arms_probe", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    # Registered before exec: the module builds `@dataclass` types at import and
    # `dataclasses` resolves the declaring module through `sys.modules`. Without
    # this line the probe dies on `AttributeError: 'NoneType' object has no
    # attribute '__dict__'` and says nothing about the presets.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        return list(module.ARMS)
    finally:
        sys.modules.pop(spec.name, None)


def baseline_rows() -> dict[str, tuple[int, int]]:
    """`preset -> (rows, kept)` over every tracked `compaction*.json`. This is the
    same definition the artifacts use for themselves: a row counts when its
    `status` is `ok`, which is what the per-arm `kept` in their own `summary`
    block adds up to."""
    rows: collections.Counter = collections.Counter()
    kept: collections.Counter = collections.Counter()
    for path in sorted((EVAL / "baselines").glob("compaction*.json")):
        for row in json.loads(path.read_text(encoding="utf-8")).get("rows", []):
            rows[row["arm"]] += 1
            if (row.get("status") or "ok") == "ok" and not row.get("dropped"):
                kept[row["arm"]] += 1
    return {arm: (rows[arm], kept[arm]) for arm in rows}


def preset_rows(body: str) -> dict[str, tuple[str, int | None, int | None]]:
    """The preset table as `name -> (yes|no, kept count, row count)`."""
    return {name: (mark, int(kept) if kept else None, int(total) if total else None)
            for name, mark, kept, total in _PRESET_ROW.findall(body)}


def preset_set_difference(rows, presets) -> tuple[set[str], set[str]]:
    """Both sides of the ONE comparison the preset table is graded by: `(doc_only,
    dict_only)` over the row names and the `ARMS` keys.

    One function because the comparison lived inline twice, and the second copy is the
    control that exists to prove the first (`arms_flag_declarers`'s shape of reasoning,
    applied to itself). The injection node computed `set(rows) - presets` and
    `presets - set(rows)` on its own line, so the two could say different things about
    one pair of sets — the control green against a graded node that no longer compares
    anything — and the drift the reviewer note is guarding is exactly that, not the
    arithmetic (#3638 note 3). Sharing the helper is what makes "the control bites" mean
    "the node bites": whatever this returns for the injected table is the same pair
    `test_the_runner_presets_are_a_section_of_their_own_and_match_the_dict` asserts empty.

    Both sides are returned rather than one, because the two directions are different
    failures — a row naming no preset, and a preset no reader can find in the doc — and
    a helper that folded them into one set would let a pair that cancels read as empty.
    """
    doc, declared = set(rows), set(presets)
    return doc - declared, declared - doc


#: The section's preset count, anchored on its verb. Unanchored, `r'\b(\d+|[a-z]+)
#: presets\b'` matches THREE places in this one window — `configuration presets` in the
#: disclosure two paragraphs up, `holds sixteen presets`, and `the other two summary
#: presets` in the baseline paragraph below — and `_word_to_int('configuration')` dies
#: with "cannot read a row count out of 'configuration'", which reads to whoever finds it
#: as a broken count-node rather than as what it is: a pattern that matched the wrong
#: sentence (#3639's triage trap on its own clause 1). `holds` is the verb the sentence
#: uses and the one no other sentence in the window uses with `presets`.
PRESET_COUNT_PHRASE = re.compile(r"\bholds (\d+|[a-z]+) presets\b")


def stated_preset_count(flat_window: str) -> str:
    """The count-word §Arms that are flag values states for the runner's `ARMS` dict.

    An `assert` on both shapes of absence, never a skip or an early return: a rewritten
    sentence that drops "holds sixteen presets" would otherwise take the comparison with
    it and leave the section free to state any number in any other form (#3639 clause 2 —
    the shape `test_the_flag_value_section_states_the_declarer_count_the_tree_has` uses for
    the declarer count one paragraph above, where the same silence is what let "six"
    survive into #3582's false premise).

    `flat_window` is the caller's flattened section, not read here: the scratch-copy
    control passes text too, and a helper that reached for the doc itself could not be
    pointed at a sentence that is not on disk.
    """
    hits = PRESET_COUNT_PHRASE.findall(flat_window)
    assert hits, (
        "the section no longer states its preset count in the form 'holds <count> "
        "presets', so there is nothing here to compare with the runner's `ARMS` dict: the "
        "count is transcribed prose again, which is what this node exists to refuse")
    assert len(hits) == 1, (
        f"{len(hits)} sentences in the window match 'holds <count> presets' ({hits}); the "
        "count-word has to have exactly one home or the node is comparing whichever one "
        "the regex found first")
    return hits[0]


def check_preset_count(word: str, derived: int, source: str = RUNNER_REL) -> None:
    """Refuse unless the section's count-word reads as `derived`, the preset count read
    off the runner.

    One message for the live comparison and for the scratch-copy control that proves it
    can bite, because a control that formats its own complaint names numbers its own way
    and the thing under test is whether the real node's message would tell a reader which
    of the two counts moved (#3639 clause 4: the failure names BOTH).
    """
    stated = _word_to_int(word)
    assert stated == derived, (
        f"the section states that the dict holds {word!r} presets ({stated}) while "
        f"{source}'s `ARMS` dict has {derived}. The count-word is prose and the dict is "
        "the fact: either the sentence needs the new number or the preset was never meant "
        "to be reachable by `--arms`.")


#: The two roots §Arms that are flag values says the `--arms` flag is declared
#: across: "a flag nine runner scripts under `eval/` and `scripts/` declare".
ARMS_FLAG_ROOTS = ("eval", "scripts")

#: The runner whose `ARM_ON`/`ARM_OFF` pair the section's egress example quotes.
CANARY_REL = "eval/run_injection_canary.py"

#: The egress disclosure §Arms that are flag values carried until #3587, VERBATIM as
#: `architecture/measurement.md` held it at `ada21245~1`, where it ran over three
#: wrapped lines. Compared whitespace-flattened, like `OLD_DISCLOSURE` above.
#:
#: Verbatim is the substance of the note, not a preference (#3638 note 4). This node
#: controlled its own predicate with a hand-written string, and that string was a
#: paraphrase: it read "graded against one runner's `ARMS` dict, so the other eight's
#: values (`off`/`enforce` in `eval/egress_arms.py`)", dropping both the runner's own
#: path — `` `eval/run_compaction_recall_eval.py`'s `ARMS` dict alone — one of the nine ``
#: — and the `` surface names in `eval/cross_engine_disagreement.py` `` half of the
#: disclosure. So it refused a sentence the doc never carried, which is a control that
#: proves nothing about the text it is named for: a paraphrase can drop anything, and
#: what it drops is exactly what would have made the difference visible.
#: `test_the_retired_egress_disclosure_is_the_sentence_measurement_md_carried_before_ada21245`
#: is what pins the word "verbatim" down to that revision rather than to this constant.
OLD_EGRESS_DISCLOSURE = (
    "The preset table below is graded against "
    "`eval/run_compaction_recall_eval.py`'s `ARMS` dict alone — one of the nine — so "
    "the other eight's values (`off`/`enforce` in `eval/egress_arms.py`, surface names "
    "in `eval/cross_engine_disagreement.py`) are outside the guard (#3582).")


def arms_flag_scan(base: Path = ROOT,
                   roots: tuple[str, ...] = ARMS_FLAG_ROOTS) -> dict:
    """One recursive walk of every `--arms` root, returning what the count rests on.

    `{"declarers": {path}, "unparseable": {path}, "nested": {root: int},
    "files": {root: int}}`, paths relative to `base`. `base` and `roots` are
    caller-supplied so a node can point the walk at a scratch tree: the hole the notes
    describe is a walk that reads the live tree correctly and nothing else, and only a
    tree the author built can show what a walk misses.

    `rglob` for BOTH roots, which is reviewer note 1 on #3587, applied by #3638. The
    walk used to be `base.glob("*.py") if root == "eval" else base.rglob("*.py")`, and
    the sentence it grades names both roots and counts scripts, so a tenth declarer at
    `eval/sub/x.py` would have sat outside the enumeration while the node kept agreeing
    with the doc's number — a count that quietly reads a smaller tree than the prose.
    Nothing under `eval/` declares the flag today (the 25 nested `eval/**/*.py` files
    hold no declarer), so this closes a latent hole: on the live tree the returned set is
    the same nine paths.

    `nested` is what turns that from a hope into a check. The count's existing
    dead-walk guard refuses a root that contributed no declarer, and a root that
    contributed eight of ten files passes it. `nested[root] == 0` is the same failure one
    remove over: a flattened walk of a root that has 101 `.py` files and enumerates 76 of
    them still finds its eight declarers, and only the absent sub-directory path says the
    walk was not the recursion the sentence describes.

    `unparseable` is note 2. A bare `ast.parse` inside the loop raises `SyntaxError`
    naming the parser's line and never the file, and a node that dies that way reads to a
    reader as a broken test module rather than as one unreadable script among 341. One
    such file is therefore collected, named by path in an assertion, and never skipped
    into a count that looks measured.
    """
    declarers: set[str] = set()
    unparseable: set[str] = set()
    nested: dict[str, int] = {}
    files: dict[str, int] = {}
    for root in roots:
        base_dir = base / root
        count = depth = 0
        for py in sorted(base_dir.rglob("*.py")):
            count += 1
            if len(py.relative_to(base_dir).parts) > 1:
                depth += 1
            try:
                tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
            except (SyntaxError, ValueError):
                unparseable.add(str(py.relative_to(base)))
                continue
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "add_argument"
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value == "--arms"):
                    declarers.add(str(py.relative_to(base)))
                    break
        nested[root] = depth
        files[root] = count
    return {"declarers": declarers, "unparseable": unparseable,
            "nested": nested, "files": files}


def arms_flag_declarers(base: Path = ROOT,
                        roots: tuple[str, ...] = ARMS_FLAG_ROOTS) -> set[str]:
    """Repo-relative paths of the scripts that declare an `--arms` flag.

    AST over every root in `ARMS_FLAG_ROOTS` recursively, for two reasons. A grep counts
    the flag's name inside a help string or a comment as a declaration, and a doc node
    that dies on an unrelated import reads the same as one that dies on the doc
    (the standing rule behind `_declared_sources`). Files, not `add_argument` sites:
    `eval/run_memory_eval.py` declares the flag twice for two parser builds, and the
    sentence counts runner scripts, so a site count would push the prose to a number
    that is not what the sentence is about.

    The two guards here are what make the returned count a measurement of the tree and
    not of the walk: an unreadable file is named rather than dropped, and a root whose
    enumeration holds no sub-directory path is refused even when it found declarers. See
    `arms_flag_scan` for why each is the failure the sentence is exposed to.
    """
    seen = arms_flag_scan(base, roots)
    assert not seen["unparseable"], (
        f"the declarer scan could not parse {len(seen['unparseable'])} file(s) under "
        f"{list(roots)} and so cannot count them: {sorted(seen['unparseable'])} — a "
        "skipped file makes the count below a count of the files that happened to "
        "parse, which is the number the doc's sentence is not about")
    for root in roots:
        assert seen["nested"][root] > 0, (
            f"{root}/ contributed no sub-directory path among the "
            f"{seen['files'][root]} files the walk enumerated, so the enumeration is "
            f"flat while §Arms that are flag values counts scripts under `{root}/` at "
            "any depth: a flattened root still returns its depth-1 declarers and reads "
            "as agreement with the section")
    return seen["declarers"]


def module_string_constants(rel: str, *names: str) -> dict[str, str]:
    """Module-level `NAME = "value"` assignments, read by AST rather than imported."""
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    out: dict[str, str] = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in names
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            out[node.targets[0].id] = node.value.value
    missing = [n for n in names if n not in out]
    assert not missing, f"{rel} declares no string constant named {missing}"
    return out


def _names_backticked(text: str, values: set[str]) -> bool:
    """Every value present as a backtick-quoted token, not as a loose substring."""
    return all(f"`{v}`" in text for v in values)


def _heading_for(ref: str, headings: set[str]) -> str:
    """The one heading a `§ref` points at — matched by unique prefix, since the
    delegates write the short form of a heading that carries a sub-clause."""
    hits = sorted(h for h in headings if h == ref or h.startswith(ref))
    assert len(hits) == 1, (
        f"§{ref!r} matches {len(hits)} headings of measurement.md "
        f"({hits}); a delegate that could mean two sections means neither")
    return hits[0]


def test_the_runner_presets_are_a_section_of_their_own_and_match_the_dict():
    """Clauses 1 and 4: the presets live in a `## ` section that is not §The arms,
    they are exactly what `--arms` accepts, and adding them did not touch the
    directory table.

    The set-equality against `runner_presets()` is what makes the section a
    document and not a guess: add a preset to `ARMS` without a row, or a row
    without a preset, and this node names the difference — the same hold the arms
    table has on directories. The directory table is then re-graded inside its own
    §window rather than trusted, because this diff is the one that put a second
    backtick-first table into the file. Note which window: `_section()` ends at the
    next `## `, which is why the comparison below is scoped to it. Whole-doc
    `arms_named_by()` now also sees the preset rows, so it is the wrong denominator
    for a doc that carries both senses, and `COVERED` does not list
    `measurement.md` for that reason.
    """
    text = _text("measurement.md")
    head, body = recall_section(text)
    assert head != "The arms" and "`--arms`" in body
    assert f"`{RUNNER_REL}`" in body

    rows = preset_rows(body)
    assert rows, "no preset rows parsed — the table stopped being parseable"
    # `preset_set_difference` and not a local set expression: this is the comparison the
    # injection node controls, and a copy of it here is a control that could go green
    # against a node that stopped comparing (#3638 note 3).
    doc_only, dict_only = preset_set_difference(rows, runner_presets())
    assert not (doc_only or dict_only), (
        f"measurement.md's preset table and {RUNNER_REL}'s ARMS dict disagree: "
        f"doc-only {sorted(doc_only)}, dict-only {sorted(dict_only)}")
    for preset in SUMMARY_PRESETS:
        assert preset in rows, f"{preset} has no row in the preset table"

    # Clause 4: the graded inventory, in its own window, still names exactly the
    # directories — no row leaked into it, and none was edited.
    # `_ARMS_ROW` over the window, not `arms_named_by()`: that helper takes a
    # whole doc and re-parses §The arms out of it itself (`arms_named_by`
    # line ~89), which is right for its own node and wrong for a doc that now
    # carries a second backtick-first table.
    window = _section(text, "The arms")
    named = set(_ARMS_ROW.findall(window))
    assert f"`{RUNNER_REL}`" not in window, (
        "the runner citation moved inside §The arms, so the window the graded "
        "node parses is no longer only the directory table")
    assert named == eval_arms_on_disk()
    assert not (set(rows) & named), (
        "a preset name also reads as an eval/ directory arm, so the two senses "
        f"have collided: {sorted(set(rows) & named)}")


def test_the_compared_column_is_the_baselines_and_the_quoted_numbers_are_theirs():
    """Clause 2, measured twice: the yes/no column against every tracked
    `compaction*.json`, and each figure the section quotes against the artifact it
    came from.

    Re-deriving the numbers rather than the sentence is the point, because this is
    where the item and the tree disagreed. The clause described `summary_persisted`
    and `memory_flush` as "the uncompared pair"; the artifacts give both twelve
    kept rows and a paired comparison against `summary_legacy`, and the write-up
    ruled both flags stay off. So the section states the comparison and the ruling,
    and this node is what makes a later reader re-measure it instead of re-copying
    either claim — including the claim in this docstring.
    """
    _, body = recall_section(_text("measurement.md"))
    flat = _flat(body)
    rows = preset_rows(body)
    measured = baseline_rows()
    assert measured, "no compaction baselines on disk to compare the column with"
    for preset, (mark, kept, total) in sorted(rows.items()):
        have_rows, have_kept = measured.get(preset, (0, 0))
        assert mark == ("yes" if have_kept else "no"), (
            f"{preset}: the doc says {mark!r}, the tracked baselines kept "
            f"{have_kept} of {have_rows} rows")
        if mark == "yes":
            assert kept == have_kept, (
                f"{preset}: the doc quotes {kept} kept rows, the artifacts have "
                f"{have_kept}")
            if total is not None:
                assert total == have_rows, (
                    f"{preset}: the doc says {total} rows, the artifacts have "
                    f"{have_rows}")
    # `sidecar` sat in this set from 2026-10-07 (#2349 built the arm and could
    # not run it: the figure it exists to produce needs the real primary engine)
    # until #2682 ran the `tool_clear,sidecar` pair on 2026-10-14. It is no
    # longer never-run, so the set is the seven presets that still have no row
    # in any tracked artifact — and `sidecar` being absent here is now the rail
    # that refuses a doc which puts the arm back in the never-run column while
    # `compaction-recall-sidecar-pair-pass*-2026-10-14.json` hold its twenty-four
    # rows each (the `compaction-recall-` prefix is what makes those two files
    # committable at all — see SIDECAR_PAIR_PASS1).
    # The rail above re-derives every `no` from the tracked artifacts, so this
    # literal is the only thing that can be stale here.
    assert {name for name, (mark, _k, _t) in rows.items() if mark == "no"} == {
        "self_record", "observation", "production_self_record",
        "production_observation", "rung4", "rung4_lossy", "rung4_self_record"}, (
        "the never-run set changed shape; the doc's not-yet-run column and the "
        "baselines have to be read together again")

    # What is scored against what — the thing clause 2 asks a reader to be able
    # to tell — named in the prose and present in the artifact.
    assert SUMMARY_PRESETS[0] in flat and "baseline" in flat.lower()
    assert "`paired_vs_summary_legacy`" in body, (
        "the section no longer names the block that says what is scored against "
        "what")
    run = json.loads(SUMMARY_RUN.read_text(encoding="utf-8"))
    paired = run["paired_vs_summary_legacy"]
    assert set(paired) == set(SUMMARY_PRESETS[1:]), (
        "the artifact no longer pairs exactly the two summary presets against "
        f"summary_legacy: {sorted(paired)}")
    for arm, want in {"summary_legacy": (11, 12), "summary_persisted": (8, 12),
                      "memory_flush": (12, 12)}.items():
        s = run["summary"][arm]
        assert (s["distinctive"]["k"], s["distinctive"]["n"], s["kept"],
                s["dropped"], s["errors"]) == (*want, want[1], 0, 0), (arm, s)
    assert ("twelve kept rows per summary preset, no drops, no errors,"
            " paired against `summary_legacy`") in flat, flat[:400]

    # The figures the prose quotes, each against the field it came from.
    persist = paired["summary_persisted"]
    assert round(persist["distinctive_hit"]["diff"], 2) == -0.25, persist["distinctive_hit"]
    assert "-0.25" in flat and not persist["distinctive_hit"]["significant"]
    assert not persist["distinctive_hit"]["significant"], persist["distinctive_hit"]
    stall = persist["turn_start_wall_s"]
    assert round(stall["diff"]) == 42 and stall["significant"], stall
    assert (round(stall["lo"]), round(stall["hi"])) == (30, 53), stall
    assert "+42 s" in flat and "+30 to +53" in flat
    medians = {a: run["summary"][a]["median_ttft_first_s"] for a in SUMMARY_PRESETS}
    assert round(medians["summary_persisted"], 1) == 11.7, medians
    assert round(medians["summary_legacy"], 1) == 4.1, medians
    assert "11.7 s against legacy's 4.1 s" in flat, medians
    flush_pair = paired["memory_flush"]
    assert round(flush_pair["distinctive_hit"]["diff"], 2) == 0.08, flush_pair
    assert "+0.08" in flat
    rows_ = run["rows"]
    saw = sum(1 for r in rows_ if r["arm"] == "memory_flush"
              and r["flush"]["planted_in_history"])
    saved = sum(1 for r in rows_ if r["arm"] == "memory_flush"
                and r["flush"]["planted_saved"]["distinctive"])
    assert (saw, saved) == (8, 1), (saw, saved)
    assert ("saw the planted fact in the bound history 8 times and wrote the "
            "distinctive one down once") in flat, (saw, saved)

    # And the ruling the two flags rest on belongs to the write-up, quoted here.
    assert SUMMARY_WRITEUP.exists()
    assert "keep both flags off" in flat.lower()
    assert "keep `compaction.persist_summary: false`" in SUMMARY_WRITEUP.read_text(
        encoding="utf-8")

    # The control that these comparisons could fail: one row claiming "no" for a
    # preset with kept rows, one claiming a count no artifact has.
    false_rows = preset_rows("| Preset | Kept rows | What it is |\n|---|---|---|\n"
                             "| `summary_persisted` | no | invented row |\n"
                             "| `none` | yes (99 kept) | invented count |\n")
    assert any(mark == "no" and measured.get(name, (0, 0))[1]
               for name, (mark, _k, _t) in false_rows.items()), (
        "the yes/no comparison cannot see a false 'no', so clause 2 is not being "
        "measured by it")
    assert any(mark == "yes" and kept != measured.get(name, (0, 0))[1]
               for name, (mark, kept, _t) in false_rows.items()), (
        "the kept-count comparison cannot see an inflated count")


def test_both_row_patterns_read_the_names_both_tables_actually_carry():
    """#3587 clause 1: one row shape, one accepted spelling of a name.

    `measurement.md` carries two tables whose first cell is a name in backticks, and
    they were parsed by two different charsets: `_ARMS_ROW` took `[a-z0-9._-]`,
    `_PRESET_ROW` took `[a-z0-9_]`. The narrower pattern did not reject a hyphenated
    row — it returned no row at all, and since both preset nodes reach the table only
    through `preset_rows()`, the row a reader wrote was invisible to the set-equality
    that exists to refuse it. Widening it changed nothing on the live doc: the window
    parsed sixteen rows before and parses the same sixteen now, none of which reads as
    a directory arm, which is why this node grades the patterns rather than counting
    rows — the row/dict equality is
    `test_the_runner_presets_are_a_section_of_their_own_and_match_the_dict`'s.

    Every name below comes out of one of the two live tables, not out of this file, so
    what fails is a narrowed pattern and not a reworded sentence. The hyphenated arm
    names are the point of the control: without one of them in the denominator a
    `[a-z0-9_]` pattern would satisfy the loop.
    """
    text = _text("measurement.md")
    arms = set(_ARMS_ROW.findall(_section(text, "The arms")))
    presets = set(preset_rows(recall_section(text)[1]))
    assert arms and presets, (
        f"the two tables parsed to {sorted(arms)} / {sorted(presets)} — one of them "
        "stopped parsing, so the parity below would be vacuous")
    assert [n for n in arms if "-" in n], (
        f"§The arms carries no hyphenated arm name ({sorted(arms)}), so re-grading "
        "the preset pattern against it says nothing about hyphens")

    for name in sorted(arms | presets):
        row = f"| `{name}` | yes (3 kept) | a row shaped like the preset table's |\n"
        assert _ARMS_ROW.findall(row) == [name], f"`_ARMS_ROW` cannot parse {name!r}"
        assert name in {m[0] for m in _PRESET_ROW.findall(row)}, (
            f"`_PRESET_ROW` cannot parse {name!r}, which `_ARMS_ROW` parses: rows of "
            "that shape are dropped in silence rather than refused, and "
            "`preset_rows()` is the only route either preset node has to the table")
    assert not (presets & arms), (
        f"a preset name now reads as a directory arm too: {sorted(presets & arms)}")


def test_the_preset_check_names_a_hyphenated_row_that_matches_no_preset():
    """#3587 clause 2: the control the mis-spelling needed — a hyphenated row naming
    no preset has to come out of the set-equality as doc-only.

    Measured against this file before the widened charset: appending
    ``| `shadow-gold-sample` | no | fabricated |`` to the section left BOTH preset
    nodes green, because `preset_rows()` returned no key for it and a name that is
    not a key cannot be named by a set difference. The value is one the tree ships —
    a surface name `eval/cross_engine_disagreement.py` accepts for `--arms` — so it is
    exactly what a reader transcribing a real flag value writes, and it is asserted
    absent from `ARMS` first, so the control cannot quietly stop testing anything the
    day that preset is added.
    """
    _, body = recall_section(_text("measurement.md"))
    presets = set(runner_presets())
    extra = "shadow-gold-sample"
    assert extra not in presets, (
        f"{extra} is now an `ARMS` key of {RUNNER_REL}, so injecting it no longer "
        "tests the doc-only direction of the comparison")
    assert extra not in preset_rows(body), (
        "the live section already carries a row for the value this control injects, "
        "so the injection below changes nothing")

    rows = preset_rows(body + f"\n| `{extra}` | no | fabricated row |\n")
    assert extra in rows, (
        f"`preset_rows()` dropped the injected `{extra}` row unparsed, so it cannot be "
        "named doc-only — an unparsed row is invisible to both preset nodes, which is "
        "the hole #3587 files")
    # The same call the graded node makes, on the injected table: so what this node
    # reports is the pair `test_the_runner_presets_are_a_section_of_their_own_and_match_the_dict`
    # would report, and an injection this node sees that that node does not is now only
    # possible if `preset_set_difference` itself is broken — which is the failure the
    # node below this one is for (#3638 note 3).
    doc_only, dict_only = preset_set_difference(rows, presets)
    assert doc_only == {extra}, (
        "the comparison reports something other than the injected row as doc-only, so "
        f"the graded node would not name it either: {sorted(doc_only)}")
    assert not dict_only, (
        "the injection lost real preset rows, so the doc-only set above is an "
        "artefact of a table that no longer parses at all")


def test_the_flag_value_section_states_the_declarer_count_the_tree_has():
    """#3587 clause 3: how many scripts declare `--arms` is a fact about the tree, so
    the section's number is derived here.

    The transcribed figure has already drifted once, and the stale "six" is what
    produced #3582's false premise — an item claiming the flag was declared by six
    scripts and the guard covered only one of them. Nothing re-derived it: `git grep
    'egress_arms|cross_engine_disagreement'` over this file was empty, and
    `_word_to_int` was wired to other docs only. The count is over the two roots the
    sentence itself names, and it counts files, not `add_argument` sites, because
    `eval/run_memory_eval.py` declares the flag twice.

    The parenthetical "(six when this section was written)" is checked as WRITTEN, not
    as current: it is the dated record of the drift — the reason a later reader can
    tell a stale sentence from a wrong one — and a pass that overwrites it with today's
    number destroys the evidence. The §Review log line "declared by nine scripts rather
    than six" sits outside this window and is a dated record for the same reason.
    """
    declared = arms_flag_declarers()
    assert "eval/egress_arms.py" in declared and any(d.startswith("scripts/")
                                                    for d in declared), (
        f"the scan reached {sorted(declared)}; it has to see both roots the sentence "
        "names, or a count of zero from a dead walk reads as agreement")

    flat = _flat(recall_section(_text("measurement.md"))[1])
    m = re.search(r"\b(\d+|[a-z]+) runner scripts\b", flat)
    assert m, (
        "the section states no declarer count in the form '<count> runner scripts', so "
        "a reader has nothing to check the tree against")
    assert _word_to_int(m.group(1)) == len(declared), (
        f"the section says {m.group(1)!r} scripts declare `--arms`; the tree has "
        f"{len(declared)}: {sorted(declared)}")
    assert "(six when this section was written)" in flat, (
        "the section dropped the dated parenthetical that records the drift; it is "
        "history, not a stale figure to update")

    bumped = flat.replace(f"{m.group(1)} runner scripts",
                          f"{_bump_count_word(m.group(1))} runner scripts", 1)
    assert bumped != flat, (
        "the seeded off-by-one did not take, so the comparison below proves nothing")
    assert _word_to_int(re.search(r"\b(\d+|[a-z]+) runner scripts\b",
                                  bumped).group(1)) != len(declared), (
        "a declarer count one off the tree's own count still reads as agreement, so "
        "the assertion above is not comparing the sentence to the tree")


def test_the_flag_value_section_states_the_preset_count_the_runner_has():
    """#3639: "Its `ARMS` dict holds sixteen presets" is a fact about the runner, so the
    runner decides here whether the sentence is true.

    The number sits one paragraph below the declarer count #3587 clause 3 made derived, and
    clause 3's list did not name it, so this sentence is the same failure mode left in
    place: `measurement.md` carried "six when this section was written" for nine
    declarers, and it was #3582 that noticed the drift. Nothing here is drift today — the
    doc states `sixteen` and `runner_presets()` returns 16 keys and `preset_rows()` parses
    16 rows — which is exactly when a count-word stops being a fact and starts being a
    transcription nobody will re-check.

    Anchored on `holds`, and the anchoring is the whole design (see `PRESET_COUNT_PHRASE`):
    the window carries two other "<word> presets" phrases, so an unanchored pattern reads
    "configuration" and dies in `_word_to_int` for a reason that has nothing to do with a
    count.
    """
    flat = _flat(recall_section(_text("measurement.md"))[1])
    word = stated_preset_count(flat)                # the one-match guard, clause 1
    derived = len(runner_presets())
    check_preset_count(word, derived)

    # Clause 3's arithmetic, stated where the comparison is stated: the off-by-one the
    # control seeds has to be a number this node can tell apart by exactly one.
    # `_ROW_COUNT_WORDS` is `_bump_count_word`'s own table read backwards, so the seed is a
    # word this file commits to reading, and going DOWN is forced — both word tables stop at
    # 16, which is why `_bump_count_word('sixteen')` raises "no word for 17" instead of
    # seeding upward. The consequence at 17 presets belongs in this file's findings rather
    # than in this round: widening `_word_to_int`'s map and `_ROW_COUNT_WORDS` together
    # touches every other count-word node in the file, and until then the failure mode at 17
    # is this node going red naming `seventeen`, which is loud rather than silent.
    assert derived - 1 in _ROW_COUNT_WORDS, (
        f"{derived} presets, so the one-below seed is {derived - 1} and this file has no "
        "word for it — the off-by-one control cannot run until that number is in "
        "`_ROW_COUNT_WORDS`")
    lower = _ROW_COUNT_WORDS[derived - 1]
    assert _word_to_int(lower) == derived - 1, (
        f"a seed of {lower!r} reads back as {_word_to_int(lower)}, not the one-preset "
        f"off-by-one ({derived - 1}) the control below claims to seed")


def test_the_preset_count_control_refuses_a_dropped_word_a_seed_and_a_new_preset(
        tmp_path, monkeypatch):
    """#3639 clauses 2-4: each of the three ways this count-word can stop meaning anything
    turns the graded NODE red, not merely the helper under it.

    The three are different failures and a node that caught only one would leave the other
    two silent: a REWRITTEN sentence deletes the claim while the preset table stays green;
    an OFF-BY-ONE doc is the transcription drift the count-word class is named for; and a
    NEW PRESET is the tree moving under the doc, which is the one direction no doc-side
    check can see. Each case below swaps one input and calls
    `test_the_flag_value_section_states_the_preset_count_the_runner_has` itself, so what is
    asserted is that node's failure and its message — the injection precedent at
    `test_the_preset_check_names_a_hyphenated_row_that_matches_no_preset` re-runs the
    comparison for the same reason, and a control that re-implemented the comparison would
    be the drift #3638 note 3 is about.
    """
    mod = sys.modules[__name__]
    live_text = _text("measurement.md")
    flat = _flat(recall_section(live_text)[1])
    word = stated_preset_count(flat)
    derived = len(runner_presets())

    def run_the_node(doc_text: str | None = None,
                     runner_path: Path | str | None = None):
        """Call the graded node with one input swapped — the doc's sentence, or the path
        `runner_presets` reads. Nothing is stubbed: the node still parses the doc and still
        executes a runner module to get its count, so a green run here would mean the node
        genuinely compares what it claims to.

        A `context()` and not the fixture's own patch bag: three cases run in sequence, and
        a patch that outlived its case would leave the next comparing a rewritten sentence
        against a scratch dict — a fourth failure nobody wrote, and worse, the final live
        run below would inherit whichever swap came last and report the node red for a
        reason this control caused.
        """
        with monkeypatch.context() as m:
            if doc_text is not None:
                m.setattr(mod, "_text", lambda slug: doc_text)
            if runner_path is not None:
                # `RUNNER_PATH` and not `RUNNER_REL`: the node also asserts that the doc
                # cites the runner by that rel-path, so a control patching the rel-path
                # would trip that assertion and report a failure this control invented.
                m.setattr(mod, "RUNNER_PATH", Path(runner_path))
            mod.test_the_flag_value_section_states_the_preset_count_the_runner_has()

    # Baseline first: with nothing swapped, the node is green. Without this line every
    # `pytest.raises` below would also pass against a node that always fails.
    run_the_node()

    # Clause 2: the phrase gone. A rewrite to "is configurable" leaves the section with no
    # count, so the node must refuse rather than shrug — an assert, and the message names
    # the missing form.
    rewritten = live_text.replace(f"holds {word} presets", "is configurable", 1)
    assert rewritten != live_text, (
        "the rewrite did not take, so the assertion below is vacuous")
    with pytest.raises(AssertionError) as gone:
        run_the_node(doc_text=rewritten)
    assert "no longer states" in str(gone.value), (
        f"the missing count-word failed without naming what went missing: {gone.value}")

    # Clause 3: a seeded off-by-one, DOWNWARD. `_bump_count_word` cannot seed this
    # particular word: both word tables in this file stop at 16, so the upward seed dies
    # with "no word for 17" before any comparison runs. `fifteen` is in both tables,
    # parses, and differs from the tree — and the seed's own take is asserted, because a
    # replace that misses would leave the node green and the control blind.
    lower = _ROW_COUNT_WORDS[_word_to_int(word) - 1]
    seeded = live_text.replace(f"holds {word} presets", f"holds {lower} presets", 1)
    assert seeded != live_text, (
        f"the seed {lower!r} did not replace {word!r}, so the off-by-one below proves "
        "nothing")
    with pytest.raises(AssertionError) as off:
        run_the_node(doc_text=seeded)
    msg = str(off.value)
    assert lower in msg and str(derived) in msg, (
        f"the off-by-one failure names neither the doc's word nor the tree's count: {msg}")

    # Clause 4: the tree moves under the doc. One more key in a scratch copy of the
    # runner, and the node is handed the copy's path by patching `RUNNER_PATH`, so the
    # node executes a real module and counts a real dict rather than being told a number. A
    # count typed here would be the very transcription this node refuses. The injected name
    # is the one #3587 chose for the other direction of this same table.
    extra = "shadow-gold-sample"
    assert extra not in runner_presets(), (
        f"{extra} is now a real preset, so injecting it no longer changes the count and "
        "this control has stopped testing anything")
    src = (ROOT / RUNNER_REL).read_text(encoding="utf-8")
    scratch = tmp_path / "runner_copy.py"
    scratch.write_text(src + f'\nARMS["{extra}"] = dict(ARMS["none"])\n', encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(mod, "RUNNER_PATH", scratch)
        scratch_presets = runner_presets()
    assert len(scratch_presets) == derived + 1 and extra in scratch_presets, (
        f"the scratch dict has {len(scratch_presets)} keys, not the live {derived} plus "
        "one, so the run below is not a new preset")
    with pytest.raises(AssertionError) as moved:
        run_the_node(runner_path=scratch)
    both = str(moved.value)
    assert word in both and str(derived + 1) in both, (
        "the moved-under failure names neither the doc's stated count nor the derived one, "
        f"so a reader cannot tell which side moved: {both}")
    # And the live pair still agrees after all three swaps are unwound: monkeypatch
    # unwinds at teardown, but a node left reading a scratch dict would be worse than one
    # that never ran, so say it here rather than find out in the next test.
    run_the_node()


def test_the_flag_value_section_names_the_egress_pair_by_its_declared_values():
    """#3587 clause 4: the section's one spelled-out off-table example is the values
    the tree declares, read off the tree.

    §Arms that are flag values discloses that the preset table grades one runner's
    `ARMS` dict and that the other eight declarers' values sit outside that guard —
    true, and unchanged here — and it illustrated the point with the egress pair
    written as `off`/`enforce`. Those are not the declared values: `ARM_OFF =
    "enforce-off"` and `ARM_ON = "enforce-on"` in `eval/run_injection_canary.py` are,
    and that pair is what the `choices=` of `--arms` in `eval/egress_arms.py` accepts.
    A reader who copied the doc's spelling into a command got an argparse refusal; a
    reader who copied it into the preset table got a green test, until clause 1. Same
    blind spot, one of them in sentence form.

    The pair comes from `ARM_ON`/`ARM_OFF` themselves rather than from a literal in
    this file, so re-labelling an arm turns the sentence red and this node stays silent
    about the spelling it enforces.
    """
    consts = module_string_constants(CANARY_REL, "ARM_ON", "ARM_OFF")
    pair = {consts["ARM_ON"], consts["ARM_OFF"]}
    assert len(pair) == 2, f"ARM_ON and ARM_OFF hold the same value: {pair}"

    flat = _flat(recall_section(_text("measurement.md"))[1])
    hits = [s for s in _sentences(flat) if "egress_arms.py" in s]
    assert len(hits) == 1, (
        f"{len(hits)} sentences of the section name eval/egress_arms.py; the pair has "
        "to have exactly one home for this to grade a sentence")
    assert _names_backticked(hits[0], pair), (
        f"the egress sentence carries neither declared arm value as a backtick-quoted "
        f"token (the pair is {sorted(pair)}, from ARM_OFF and ARM_ON); it reads "
        f"{hits[0][:120]!r} — a paraphrase is how `off`/`enforce` got here")

    # The control: the sentence this section carried until #3587, VERBATIM, through the
    # same predicate. If it passed, the assertion above would be grading prose shape and
    # not the two constants. It is the constant and not a string written here: the
    # paraphrase this node used carried "`off`/`enforce` in `eval/egress_arms.py`" and
    # nothing else, which is not the sentence the doc retired, so it refused words no
    # reader ever read — the arm a paraphrase cannot carry (#3638 note 4).
    assert not _names_backticked(OLD_EGRESS_DISCLOSURE, pair), (
        "the retired disclosure satisfies the check, so the check is not reading "
        f"ARM_ON and ARM_OFF (the pair is {sorted(pair)})")
    # ...and the retired wording is actually gone from the window it was retired from,
    # the `OLD_DISCLOSURE` pattern: without this, an assertion about a sentence the doc
    # no longer carries is green whether or not the section was ever edited.
    assert _flat(OLD_EGRESS_DISCLOSURE) not in flat, (
        "the pre-#3587 disclosure is back in the section, so the check above is "
        "grading a paragraph that was supposed to have been replaced")


# ─────────────── #3638: the four reviewer notes on those four nodes ───────────────
#
# All four notes are about a control, not about behaviour: none of them moves a preset
# or an `--arms` value, and the numbers below are the tree's, measured on the commit this
# round was opened at (`b67c4e9e`, the same numbers #3638's triage re-measured at
# `aead64fc`). Nine scripts declare `--arms` — eight under `eval/`, all at depth 1, plus
# `scripts/autoresearch/strategy_arms.py` — the walk enumerates 101 `.py` files under
# `eval/` of which 25 are nested and 240 under `scripts/` of which 176 are nested, and no
# file under either root fails `ast.parse`. So the recursion note closes a hole nothing
# had fallen into yet, and the parse note names a failure mode that has not happened:
# today one unreadable file would surface as a `SyntaxError` traceback at collection,
# which reads to whoever finds it as a broken test module.

#: The declarers of `--arms`, as of #3642. Nine stood at `aead64fc`, unchanged by the
#: recursive walk; #3642's complement probe is the tenth, and it is the first declarer
#: under a `scripts/` sub-directory, so §Arms that are flag values moved nine -> ten with
#: it. The "(six when this section was written)" parenthetical is a dated record and does
#: NOT move. An eleventh has to move this set and that count-word together.
ARMS_FLAG_DECLARERS = {
    "eval/cross_engine_disagreement.py", "eval/diagnosis_fanout_replay.py",
    "eval/egress_arms.py", "eval/run_compaction_recall_eval.py",
    "eval/run_memory_eval.py", "eval/run_prefetch_cost_eval.py",
    "eval/run_stale_fact_eval.py", "eval/run_tts_fidelity_eval.py",
    "scripts/autoresearch/strategy_arms.py",
    "scripts/retrieval/complement_probe.py"}


def _arms_tree(root: Path) -> Path:
    """A scratch tree with three `--arms` declarers, one of them under each root's
    sub-directory, and one file that declares nothing.

    The point of building it rather than reading the live tree is that the live tree
    cannot show the failure: every eval declarer sits at depth 1, so a flat `eval/*.py`
    walk and a recursive one return the same eight files and the difference is invisible
    until a declarer is added at `eval/sub/x.py`. Only a tree the author writes has one.
    """
    files = {
        "eval/top.py": "import argparse\np = argparse.ArgumentParser()\n"
                       "p.add_argument('--arms')\n",
        "eval/no_flag.py": "import argparse\np = argparse.ArgumentParser()\n"
                           "p.add_argument('--dry-run')\n",
        "eval/nested/deep.py": "import argparse\np = argparse.ArgumentParser()\n"
                               "p.add_argument('--arms')\n",
        "scripts/flat.py": "import argparse\np = argparse.ArgumentParser()\n"
                           "p.add_argument('--help-arms-flag')\n",
        "scripts/nested/deeper/deepest.py": "import argparse\n"
                                            "p = argparse.ArgumentParser()\n"
                                            "p.add_argument('--arms')\n",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_the_declarer_walk_recurses_into_both_roots_so_a_nested_script_is_counted(tmp_path):
    """#3638 note 1, measured on a tree that has the shape the live tree lacks.

    Three declarers here, at `eval/top.py`, `eval/nested/deep.py` and
    `scripts/nested/deeper/deepest.py`. The walk this replaced enumerated `eval/*.py`
    flat, so it returned two of the three — `top` and the scripts one — and a doc that
    said "two" would have been graded green against it. The assertion that matters is
    therefore not the count but which paths are in it.
    """
    _arms_tree(tmp_path)
    declared = arms_flag_declarers(base=tmp_path)
    assert declared == {"eval/top.py", "eval/nested/deep.py",
                        "scripts/nested/deeper/deepest.py"}, (
        "a declarer under a sub-directory of eval/ was not counted, so the walk is flat "
        "where the sentence counts scripts at any depth")
    seen = arms_flag_scan(base=tmp_path)
    assert seen["nested"] == {"eval": 1, "scripts": 1}, seen["nested"]
    assert seen["files"] == {"eval": 3, "scripts": 2}, seen["files"]
    assert not seen["unparseable"], seen["unparseable"]


def test_a_root_whose_enumeration_holds_no_sub_directory_path_is_refused(tmp_path):
    """#3638 note 1, the dead-walk half: a flattened root may not read as agreement.

    The guard the count already had — a root must contribute a declarer — passes here:
    `eval/` contributes `top.py`. What trips this is the enumeration itself, three files
    and not one of them nested, which is exactly what `base.glob("*.py")` over a root
    that holds 101 files looks like from the outside. The second half of the node is the
    control on the control: adding one nested file makes the same call pass, so the
    guard is holding nesting and not the root's identity.
    """
    _arms_tree(tmp_path)
    (tmp_path / "eval" / "nested" / "deep.py").unlink()
    with pytest.raises(AssertionError) as seen:
        arms_flag_declarers(base=tmp_path)
    assert "eval/" in str(seen.value), (
        "a flat eval enumeration did not trip the dead-walk guard: " + str(seen.value)[:160])
    assert "sub-directory" in str(seen.value), str(seen.value)[:160]

    (tmp_path / "eval" / "nested" / "back.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\np.add_argument('--arms')\n",
        encoding="utf-8")
    assert "eval/nested/back.py" in arms_flag_declarers(base=tmp_path), (
        "the guard did not clear when the root gained a nested path, so it is refusing "
        "something other than a flat walk")


def test_the_recursive_walk_still_returns_the_ten_scripts_the_flat_walk_returned():
    """#3638 note 1 on the live tree, re-measured by #3642: the walk reads ten now.

    Ten paths, of which one — `scripts/retrieval/complement_probe.py` — is a declarer in
    a `scripts/` sub-directory, which is exactly the case #3638's note said would make the
    count ten and told the next author to move §Arms' count-word with it. That is what
    happened at #3642, and `test_the_flag_value_section_states_the_declarer_count_the_tree_has`
    re-derives the section's number from this same set, so the two cannot part company. No
    declarer sits under `eval/` below depth 1, which is the same fact as "a recursive eval
    walk and the old flat one agree today", stated from the scan's own output rather than
    by re-implementing the old walk to compare against.
    """
    declared = arms_flag_declarers()
    assert declared == ARMS_FLAG_DECLARERS, (
        f"the declarer set changed from ten ({sorted(declared)}); the walk now reads "
        "files it did not before, or one stopped declaring the flag")
    nested_eval = [d for d in declared
                   if d.startswith("eval/") and "/" in d[len("eval/"):]]
    assert not nested_eval, (
        f"{nested_eval} declare `--arms` below a sub-directory of eval/, which the old "
        "flat eval walk could not see: the section's count-word is now wrong, not this "
        "set")
    seen = arms_flag_scan()
    assert not seen["unparseable"], (
        f"unparseable under either root: {sorted(seen['unparseable'])}")
    assert all(v > 0 for v in seen["nested"].values()), seen["nested"]


def test_a_file_the_declarer_scan_cannot_parse_is_named_by_path_and_not_by_a_traceback(
        tmp_path):
    """#3638 note 2: one unreadable file is a named path in a failure, not a crash.

    The scratch tree is the same three-declarer tree plus one file `ast.parse` refuses.
    Before this the loop had no per-file handling, so the node died with `SyntaxError:
    invalid syntax (<unknown>, line 1)` — `<unknown>`, because a tree parsed from a
    string carries no filename, and 341 candidates under either root. The message has to
    name the path, so the first assertion is about the path appearing and the second is
    that the count is refused rather than quietly returned short.
    """
    _arms_tree(tmp_path)
    (tmp_path / "eval" / "broken.py").write_text("def oops(:\n", encoding="utf-8")
    with pytest.raises(AssertionError) as seen:
        arms_flag_declarers(base=tmp_path)
    message = str(seen.value)
    assert "eval/broken.py" in message, (
        "the failure does not name the file, so a reader has a traceback and 341 "
        f"suspects: {message[:200]}")
    assert "def oops" not in message and "SyntaxError" not in message, (
        f"the source line is what is quoted, not the path: {message[:200]}")
    seen2 = arms_flag_scan(base=tmp_path)
    assert seen2["unparseable"] == {"eval/broken.py"}, seen2["unparseable"]
    assert seen2["declarers"] == {"eval/top.py", "eval/nested/deep.py",
                                 "scripts/nested/deeper/deepest.py"}, (
        "the scan stopped early rather than collecting the rest of the walk, so the "
        "unparseable set below the failure would be a partial list")


def test_both_preset_nodes_ask_one_helper_for_the_doc_vs_dict_difference():
    """#3638 note 3, pinned where a drift would actually start: the two nodes' bodies.

    A reviewer note that says "the control re-implements the comparison" cannot be closed
    by a node that re-implements the comparison a third time, so this reads the source of
    the two preset nodes and asks the same question the note asks of them — does either
    still hold a `-` between the two sets? The count is `== 1` and not `>= 1` because two
    calls in one node would mean two comparisons again. The live-behaviour half of the
    note — that the injection really does turn the graded node red — is the injection
    node's own job and stays there.
    """
    import inspect

    mod = sys.modules[__name__]
    nodes = ("test_the_runner_presets_are_a_section_of_their_own_and_match_the_dict",
             "test_the_preset_check_names_a_hyphenated_row_that_matches_no_preset")
    for name in nodes:
        body = inspect.getsource(getattr(mod, name))
        assert body.count("preset_set_difference(") == 1, (
            f"{name} calls the shared helper {body.count('preset_set_difference(')} "
            "time(s); the node and its control have to ask one function")
        assert not re.search(r"(?:set\(rows\)|set\(runner_presets\(\)\)|presets)\s*-\s*"
                             r"(?:set\(rows\)|set\(runner_presets\(\)\)|presets)", body), (
            f"{name} still subtracts one preset set from the other inline, which is the "
            "copy the note exists to remove")
    assert len(re.findall(r"^def preset_set_difference", inspect.getsource(mod), re.M)) == 1, (
        "there is more than one `preset_set_difference`, which is the drift again")


def test_the_retired_egress_disclosure_is_the_sentence_measurement_md_carried_before_ada21245():
    """#3638 note 4: `OLD_EGRESS_DISCLOSURE` is the doc's own retired words, not this
    file's summary of them.

    The constant is only a control if it is the sentence that was retired, and the only
    witness of that is the revision before the one that replaced it — so the comparison
    is against `git show ada21245~1`, sliced between the two markers rather than by line
    numbers, because the doc is hand-wrapped and the sentence begins mid-line 101 and
    ends on 104 of that revision. The three content assertions after it are what the
    paraphrase dropped or kept: the runner's own path, the `cross_engine_disagreement.py`
    clause, and the mis-spelled `off`/`enforce` pair the section carried then. The last
    two lines are the note's own rail: exactly one string in this module may open with
    the retired sentence, and it has to be the constant. The hand-written paraphrase
    began the same way, one word off ("graded against one runner's" where the doc named
    the runner), and a second string beside the one the control reads is how a control
    came to refuse words nobody had read.
    """
    shown = subprocess.run(["git", "show", "ada21245~1:architecture/measurement.md"],
                           capture_output=True, text=True, cwd=ROOT)
    assert shown.returncode == 0, (
        f"cannot read measurement.md at ada21245~1 to compare the retired disclosure "
        f"with it: {shown.stderr.strip()[:200]}")
    start = shown.stdout.find("The preset table below is graded against")
    end = shown.stdout.find("(#3582).", start)
    assert start >= 0 and end > start, (
        "the retired disclosure is not findable in measurement.md at ada21245~1, so "
        "there is no witness here for the constant's wording")
    retired = shown.stdout[start:end + len("(#3582).")]
    assert _flat(OLD_EGRESS_DISCLOSURE) == _flat(retired), (
        "OLD_EGRESS_DISCLOSURE is not the sentence the doc carried: it reads "
        f"{_flat(OLD_EGRESS_DISCLOSURE)!r} and the revision reads {_flat(retired)!r}")
    assert f"`{RUNNER_REL}`" in OLD_EGRESS_DISCLOSURE, (
        "the constant dropped the runner's own path, which is the half the paraphrase "
        "dropped and the reason it stopped naming the retired sentence")
    assert "`eval/cross_engine_disagreement.py`" in OLD_EGRESS_DISCLOSURE, (
        "the constant dropped the surface-names half of the disclosure")
    assert "`off`/`enforce`" in OLD_EGRESS_DISCLOSURE, (
        "the constant no longer carries the mis-spelled pair #3587 replaced, so the "
        "stale control below it is refusing something else again")
    assert _flat(OLD_EGRESS_DISCLOSURE) not in _flat(_text("measurement.md")), (
        "the retired sentence is in the doc today, so it is not a retired sentence")
    import inspect

    here = inspect.getsource(sys.modules[__name__])
    # AST over this file, and only the right-hand side of an assignment: that is the
    # shape the paraphrase had (`stale = ("The preset table below is graded against "
    # ...)`) and the shape any future stand-in for the constant would have. A substring
    # search over the source cannot say this, because prose is allowed to quote the
    # paraphrase it is explaining — this file's own comment on the constant does — and
    # this file's two `git show` markers are string literals too, in call position, which
    # the walk over assignments leaves alone by construction.
    strings = [n.value.value for n in ast.walk(ast.parse(here))
               if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
               and isinstance(n.value.value, str)
               and n.value.value.startswith("The preset table below")]
    assert strings == [OLD_EGRESS_DISCLOSURE], (
        f"{len(strings)} assigned string(s) in this file open with the retired sentence; "
        "exactly one may, and it must be the constant the control reads — a second one "
        f"is how a control came to refuse words nobody had read: {[s[:70] for s in strings]}")


#: The #2168 `tool_clear`/`sidecar` pair (#2682), run 2026-10-14 the way the
#: runner's own header requires: two passes over ONE scratch `--data-root`, the
#: first recording the reduction into `<sid>.microcompact-reduced.json`, the
#: second applying it at read time. Both are tracked because the write-up quotes
#: them, and the write-up is the only prose that reads them.
#: The pair's two artifacts. The `compaction-recall-` prefix is not decoration:
#: `.gitignore:141` ignores `eval/baselines/*` and un-ignores only a named set, of
#: which `!eval/baselines/compaction-recall-*.json` is the line that covers this
#: eval. An artifact named `compaction-sidecar-pair-pass1-*.json` — the shape this
#: round first reached for — is invisible to `git add`, so the pair would have
#: looked committed while being one `git clean` from nowhere. The assertion below
#: is that trap, not a style rule, and it asks `git ls-files` whether the three
#: paths are in the index instead of matching these constants' own names against
#: the carve-out: a name-based assert is green while the ignore rule or the index
#: moves underneath it, which is the only way the trap can actually spring.
SIDECAR_PAIR_PASS1 = EVAL / "baselines/compaction-recall-sidecar-pair-pass1-2026-10-14.json"
SIDECAR_PAIR_PASS2 = EVAL / "baselines/compaction-recall-sidecar-pair-pass2-2026-10-14.json"
SIDECAR_PAIR_WRITEUP = (
    EVAL / "measurements/compaction-recall-sidecar-pair-2026-10-14.md")

#: The sentence a pass two that applied nothing would leave behind: both arms
#: compacted the same prompt, so nothing about the flag was measured, and a reader
#: left with only two rates ranks them. #2682's first attempt ended in exactly
#: this state. It is now a refusal (`applied > 0`) rather than a disclosure, so the
#: only thing this constant still pins is the reverse error — the prose calling a
#: pair that did apply its reduction by that name.
SIDECAR_PAIR_NULL = "the pair is vacuous"


def _arm_rows(doc: dict, arm: str) -> list[dict]:
    return [r for r in doc["rows"] if r["arm"] == arm]


def _sidecar_applied(doc: dict) -> int:
    """Reductions the `sidecar` rows of one artifact applied at read time.

    This is the one predicate #2682 clause 1 turns on. A row is a single turn, and
    `load_and_compact_session` runs before that turn's relief can book anything, so
    pass one can only book into `<sid>.microcompact-reduced.json` and pass two is
    the first load that can apply: pass two's sidecar rows all reading 0 means both
    arms compacted the identical prompt and the pair compared nothing.
    """
    return sum(int(r.get("sidecar_applied") or 0) for r in _arm_rows(doc, "sidecar"))


def _tool_clear_applied(doc: dict) -> int:
    """The same sum over the arm the read-time reduction is not wired into.

    Non-zero here means the comparison was not one switch apart, so no delta
    between the two arms could be attributed to `microcompact_reduction_sidecar`.
    """
    return sum(int(r.get("sidecar_applied") or 0)
               for r in _arm_rows(doc, "tool_clear"))


def _require_pass_two_applied(p2: dict) -> int:
    """Refuse a pass two that applied its reduction to no row, and return the count.

    #2682's first attempt died in this state: a single run over a fresh root books
    nothing yet (a row is one turn, and `load_and_compact_session` runs before that
    turn's relief can record anything), so every `sidecar` row reads
    `sidecar_applied == 0` and the two arms are the same prompt graded twice. The
    pair's whole answer is the applied count, so the count is a gate here and not a
    figure to quote — `test_the_sidecar_pair_rail_refuses_a_vacuous_pass_two` runs
    an artifact in that state through this function.
    """
    applied = _sidecar_applied(p2)
    assert applied > 0, (
        f"pass two applied the reduction to 0 of {len(_arm_rows(p2, 'sidecar'))} "
        "sidecar rows, so the `sidecar` arm compacted the same prompt as "
        "`tool_clear` and its two rates are one prompt graded twice: the pair is "
        "vacuous and its numbers may not be recorded as a comparison of the flag")
    return applied


def _require_arms_one_switch_apart(doc: dict, pass_no: str) -> None:
    """Refuse an artifact whose two arms differ by more than the flag.

    `tool_clear` never opens the sidecar record, so it can neither book a reduction
    nor apply one; `sidecar` must consult it on every row. An artifact failing
    either half turns the delta between the two arms into something other than the
    effect of `microcompact_reduction_sidecar`.
    """
    for arm, want_flag in (("tool_clear", False), ("sidecar", True)):
        rows = _arm_rows(doc, arm)
        assert rows, f"{pass_no} has no {arm} rows"
        for r in rows:
            assert (r.get("turn_start") or {}).get(
                "microcompact_sidecar") is want_flag, (
                f"{pass_no}: a {arm} row read microcompact_sidecar="
                f"{(r.get('turn_start') or {}).get('microcompact_sidecar')!r}, so "
                "the two arms are no longer one switch apart")
    assert _tool_clear_applied(doc) == 0, (
        f"{pass_no}: a `tool_clear` row applied "
        f"{_tool_clear_applied(doc)} reduction(s), so the comparison is not one "
        "switch apart and no delta between the arms belongs to the flag")


def test_the_sidecar_pair_is_two_passes_over_one_root_said_so_in_the_doc():
    """Clauses 1, 2, 3 and 4 of #2682, every figure re-derived from the rows.

    What this node exists for is the one way the recorded pair could be worth
    nothing: a pass-two run that never applied its own reduction graded the same
    prompt twice, and the two rates off it read as a comparison of the flag. So
    nothing here is transcribed — including the applied count the write-up quotes,
    which means a future pair has to rewrite the prose, not just drop in new
    artifacts. The vacuous state is refused outright, and the node beside this one
    mutates a copy of the committed pass two to prove the rail fires on it:

      * all three files are in git's index, which is what makes "committed
        artifact" mean something under an ignored directory;
      * both artifacts hold rows for both presets, and pass two replayed pass
        one's own sessions — same keys AND same content hashes;
      * both were closed by the same full-grid invocation, so their `args` and
        their 12-entry `sessions` block name one grid and not the 3-session
        chunks that filled them, and both were graded against one loopback
        primary, which is the seam no test here crosses;
      * the one switch separating `sidecar` from `tool_clear` is visible on
        every row (`turn_start.microcompact_sidecar`), and no `tool_clear` row
        anywhere applied a reduction;
      * the recording pass applied nothing, which is what makes this two passes
        over one root rather than one run relabelled, while pass two applied at
        least one reduction — the pair's central predicate, as a refusal;
      * `architecture/measurement.md`'s `sidecar` row is `yes`, and the
        write-up's rates, kept counts, applied count and the branch those rates
        select are all re-derived from the pass-two artifact.
    """
    # Tracked before anything else — and asked of git, not of these constants' own
    # names. `eval/baselines/*` is ignored wholesale (.gitignore:141) and
    # `!eval/baselines/compaction-recall-*.json` (:144) is the only carve-out that
    # covers this eval, so an artifact under any other stem is invisible to
    # `git add`: the pair would sit untracked beside a green rail reading it off
    # disk, one `git clean` from nowhere. Pattern-matching the two paths this file
    # already chose can only restate that rule and cannot see it, or the index,
    # moving underneath the constant — `git ls-files` reads the index itself.
    want_tracked = [SIDECAR_PAIR_PASS1, SIDECAR_PAIR_PASS2, SIDECAR_PAIR_WRITEUP]
    rel_tracked = [str(p.relative_to(ROOT)) for p in want_tracked]
    listed = set(_git_lines("ls-files", "--", *rel_tracked))
    for rel in rel_tracked:
        assert rel in listed, (
            f"{rel} is on disk but `git ls-files` does not list it, so the pair "
            "the doc's `yes` cell and the write-up's figures rest on is not in "
            "the tree at all: .gitignore:141 ignores `eval/baselines/*` and line "
            "144 un-ignores only `eval/baselines/compaction-recall-*.json`")

    p1 = json.loads(SIDECAR_PAIR_PASS1.read_text(encoding="utf-8"))
    p2 = json.loads(SIDECAR_PAIR_PASS2.read_text(encoding="utf-8"))

    # One root, not two grids. `--data-root` is deliberately absent from `args`
    # (`_write` drops it), so the session content hashes are the only
    # in-artifact evidence that pass two replayed what pass one recorded.
    fingerprint = [(s["key"], s["sha256"]) for s in p1["sessions"]]
    assert fingerprint and fingerprint == [
        (s["key"], s["sha256"]) for s in p2["sessions"]], (
        "the two artifacts are not the same sessions, so they are not two passes "
        "over one --data-root and the pair measures nothing")
    assert p1["args"]["arms"] == p2["args"]["arms"] == "tool_clear,sidecar"
    assert p1["args"]["tools_snapshot"] == p2["args"]["tools_snapshot"], (
        "the two passes graded different tool schemas")
    # The one process boundary every graded row crossed: each driver POSTed to the
    # already-running primary over loopback HTTP (#2682 forbids booting a second
    # `agent-llm-primary`, and a pair graded against two engines is not one
    # measurement). No test can cross that seam itself — it needs the live 95 GB
    # engine — so what the rail does is read the endpoint each artifact recorded and
    # require one loopback host for both passes.
    assert (p1["args"]["base_url"] == p2["args"]["base_url"]
            and p1["args"]["base_url"].startswith("http://127.0.0.1:")), (
        f"the passes report {p1['args']['base_url']!r} and "
        f"{p2['args']['base_url']!r}: only one loopback primary may have graded "
        "the pair, or the two arms were measured on different engines")
    assert p1["args"]["out"] != p2["args"]["out"], (
        "both runs wrote the same --out: the second resumed the first's rows "
        "instead of re-running the grid over the recorded root")
    assert not p1["args"]["dry"] and not p2["args"]["dry"]

    # The grid each artifact was finalised by. `_write` records `args` and the
    # `sessions` block from the invocation that last ran, and neither pass could
    # be run as one 24-row process (a full-grid process was OOM-killed by the
    # 16 G background-Bash scope at 21 rows on 2026-10-13), so each was filled by
    # 3-session chunks and then closed by one full-grid invocation with every row
    # already recorded — which runs nothing and only reaches `_write` after the
    # loop. Without that closing call both artifacts would report the chunk's
    # `sessions: 3` and one size, and the pair would be two grids that happen to
    # share a root. These are the closing invocation's own numbers.
    for pass_no, doc in (("pass one", p1), ("pass two", p2)):
        a = doc["args"]
        assert (a["sessions"], a["sizes"], a["depths"], a["seed"]) == (
            6, "90000,130000", "0.1,0.5,0.85", 600), (
            f"{pass_no}'s artifact was closed by a {a['sessions']}-session "
            f"--sizes {a['sizes']} invocation, not the default 12-session grid")
        assert a["probe"] == "late" and a["shape"] == "auto" and not a["pointer"], (
            f"{pass_no}'s artifact is not the default shape/probe/pointer grid")
        assert len(doc["sessions"]) == 12, (
            f"{pass_no}: {len(doc['sessions'])} sessions recorded, not 12")
        assert len(doc["rows"]) == 24, (
            f"{pass_no}: {len(doc['rows'])} rows, not 12 sessions x 2 arms")

    for pass_no, doc in (("pass one", p1), ("pass two", p2)):
        _require_arms_one_switch_apart(doc, pass_no)

    # The recording pass. A row is one turn, and `load_and_compact_session`
    # runs before that turn's relief can book anything, so pass two is where a
    # reduction first lands — and nothing on pass one may have.
    assert _sidecar_applied(p1) == 0, (
        f"the pass-one artifact applied {_sidecar_applied(p1)} reduction(s), so it "
        "is not the recording pass and the pair is not two passes over one root")

    # Clause 1's central predicate, as a refusal and not a figure to quote. The
    # first revision of this rail summed the same field only to print it and then
    # tolerated a zero by asking the write-up for the word "vacuous", which left the
    # one state this pair exists to escape — both arms compacting the identical
    # prompt — able to be committed green. A vacuous pass two is refused by
    # `_require_pass_two_applied`, and
    # `test_the_sidecar_pair_rail_refuses_a_vacuous_pass_two` runs that state back
    # through the same function instead of trusting it never happens.
    applied = _require_pass_two_applied(p2)
    writeup = _flat(SIDECAR_PAIR_WRITEUP.read_text(encoding="utf-8"))
    # Both arms' two recall rates, at the precision the write-up quotes them,
    # read out of the artifact that produced them.
    for arm in ("tool_clear", "sidecar"):
        s = p2["summary"][arm]
        for measure in ("distinctive", "ambiguous"):
            assert f"{s[measure]['rate']:.2f}" in writeup, (
                f"the write-up never quotes {arm}'s {measure} rate "
                f"{s[measure]['rate']:.2f} from the pass-two artifact")
        assert str(s["kept"]) in writeup, (
            f"the write-up never names how many {arm} rows were kept")
    # The applied count is the figure that says whether the pair measured anything
    # at all, so it stands beside the rates and is re-derived, not transcribed. And
    # the prose may not hedge the other way either: calling a pair that did apply
    # its reduction "vacuous" talk a reader into re-running a measurement that
    # exists. Clause 4's ban on reporting a tie off an all-zero pass two is now
    # carried by the `applied > 0` refusal above — no all-zero pass two can be
    # committed at all, so no write-up can reach a tie to report.
    assert f"applied {applied} reductions" in writeup, (
        f"the write-up does not state the {applied} reductions pass two applied")
    assert SIDECAR_PAIR_NULL not in writeup, (
        f"the write-up says {SIDECAR_PAIR_NULL!r} while the pass-two artifact "
        f"beside it applied {applied} reductions: the prose has to describe the "
        "pair that was actually measured")
    # Which of the two branches the figures select, recomputed rather than copied:
    # the count of measures on which `sidecar` came out BELOW `tool_clear` is what
    # decides whether the ship-on round is owed or the negative is recorded, and a
    # write-up that states the wrong one sends the next reader down the wrong path.
    below = sum(1 for m in ("distinctive", "ambiguous")
                if p2["summary"]["sidecar"][m]["rate"]
                < p2["summary"]["tool_clear"][m]["rate"])
    assert f"{below} of the two measures came out below" in writeup, (
        f"the artifact puts {below} of the two measures below `tool_clear` and the "
        "write-up does not say so, so the branch it selects is not the one the "
        "committed rows support")

    # The doc's never-run column, retired in the same commit as the artifacts.
    _, body = recall_section(_text("measurement.md"))
    assert preset_rows(body)["sidecar"][0] == "yes", (
        "measurement.md still marks the sidecar preset never-run while the pair "
        "is tracked under eval/baselines/")


def test_every_test_node_the_sidecar_pair_writeup_cites_exists():
    """The re-key list a flip round will be handed has to name nodes that exist.

    The write-up's closing paragraph is the only place the flip round's work list
    lives — #2487 closed and cannot host one — so a node name that is not in the
    tree is not a typo there, it is an instruction to re-key a test that does not
    exist while the ones that do stay red. This round shipped exactly that defect:
    the prose cited `test_microcompact_defaults_are_conservative` and
    `test_microcompact_off_when_fraction_is_zero`, neither of which has ever been in
    `tests/test_compaction.py`, when the real pair is
    `test_the_shipped_default_does_not_consult_the_sidecar_at_all` (def :721) and
    `test_one_runs_options_value_arms_the_read_time_half_too` (def :1971). The
    gate's review rung then cited `app/harness/options.py` line 728 — the assert line
    of a node this prose had failed to name — against a 375-line file, and the round
    went ungraded twice.

    Only a whole backtick-wrapped `test_*` token counts as a citation, so a path
    like `tests/test_compaction.py` is not mistaken for a node. Defined names come
    out of the index with `git grep`, so the check follows a rename instead of
    restating a list of them.
    """
    body = SIDECAR_PAIR_WRITEUP.read_text(encoding="utf-8")
    cited = set(re.findall(r"`(test_[a-z0-9_]+)`", body))
    assert cited, (
        f"no `test_*` node citation at all in {SIDECAR_PAIR_WRITEUP.name}, so this "
        "node graded nothing — the prose stopped naming the nodes clause 5 relies on")
    defined = {line.removeprefix("def ")
               for line in _git_lines("grep", "-h", "-o", r"def test_[a-z0-9_]*",
                                      "--", "tests/")}
    assert defined, (
        "`git grep` found no test nodes in tests/ at all, so the corpus read "
        "failed rather than the citation resolving")
    missing = sorted(cited - defined)
    assert not missing, (
        f"{SIDECAR_PAIR_WRITEUP.name} cites node(s) no tracked test file defines: "
        f"{', '.join(missing)} — the flip round would be told to re-key tests that "
        "do not exist while the real ones stay red")


def test_the_sidecar_pair_rail_refuses_a_vacuous_pass_two():
    """Clause 1's `> 0` predicate, shown able to fail on a copy of the artifact.

    The review of this round's first attempt named the defect exactly: the node
    summed `sidecar_applied` purely to quote the number, and at zero asked the
    write-up for the word "vacuous" instead of failing — so the state the pair was
    run to escape was the one state the rail could not refuse. A `> 0` assert nobody
    has seen fire is the same kind of claim as the sentence it replaced, so the
    three mutations below go back through the guards themselves. The committed pass
    two holds twelve `sidecar` rows at `sidecar_applied: 1` and twelve `tool_clear`
    rows at 0, and each mutation changes one of those two facts:

      * every `sidecar` row emptied to 0 — the vacuous pair, which
        `_require_pass_two_applied` has to refuse;
      * every `sidecar` row switched to `microcompact_sidecar: False`, an arm that
        never opened the record being scored as though it had;
      * one `tool_clear` row applying a reduction, which
        `_require_arms_one_switch_apart` has to refuse.

    The unmutated copy is required to pass first: a guard that rejected everything
    would satisfy this node as well as one that can see the difference.
    """
    p2 = json.loads(SIDECAR_PAIR_PASS2.read_text(encoding="utf-8"))
    _require_arms_one_switch_apart(p2, "pass two")
    assert _require_pass_two_applied(p2) > 0, (
        "the guards refuse the committed artifact itself, so the refusals below "
        "would be about the mutation and nothing else")

    emptied = json.loads(json.dumps(p2))
    for r in _arm_rows(emptied, "sidecar"):
        r["sidecar_applied"] = 0
    assert _sidecar_applied(emptied) == 0, (
        "the mutation could not empty pass two's applied count, so it is not the "
        "vacuous state being tested")
    with pytest.raises(AssertionError, match="vacuous"):
        _require_pass_two_applied(emptied)

    blind = json.loads(json.dumps(p2))
    for r in _arm_rows(blind, "sidecar"):
        r["turn_start"]["microcompact_sidecar"] = False
    with pytest.raises(AssertionError, match="no longer one switch apart"):
        _require_arms_one_switch_apart(blind, "pass two")

    contaminated = json.loads(json.dumps(p2))
    _arm_rows(contaminated, "tool_clear")[0]["sidecar_applied"] = 1
    with pytest.raises(AssertionError, match="row applied"):
        _require_arms_one_switch_apart(contaminated, "pass two")


def test_the_two_senses_of_arm_are_separated_in_the_prose_and_the_tree():
    """Clause 3: the section says these are `--arms` values inside one runner and
    not the directories §The arms inventories — and shows it twice, because the
    prose alone is the thing that rotted once already.

    The tree half is what makes the sentence checkable rather than stylistic: no
    preset may name a directory under `eval/`, so the two senses stay disjoint by
    construction, and a future run that adds `eval/summary_persisted/` has to
    reconcile the two tables instead of letting a reader confuse them. The
    runner's own `--arms` default is read beside it, so "the threshold family is
    the default" is the parser's default and not the doc's.
    """
    _, body = recall_section(_text("measurement.md"))
    flat = _flat(body).lower().replace("**", "")
    assert "`--arms`" in body
    assert "an `--arms` value gets no row in §the arms" in flat, (
        "the rule separating the two senses is gone from the section, which is "
        "the conflation #1787 was filed over")
    for sense in ("directory", "directories"):
        assert sense in flat, (
            f"the section never uses the word {sense!r}, so it cannot be saying "
            "these presets are not that")

    presets = set(runner_presets())
    dirs = eval_arms_on_disk()
    assert not (presets & dirs), (
        f"a preset shares a name with an eval/ directory: {sorted(presets & dirs)}")
    for arm in ("none", "production", "tool_clear", "memory_flush"):
        assert not (EVAL / arm).exists(), (
            f"{RUNNER_REL} preset {arm!r} is also an eval/{arm} directory, so the "
            "two tables now name one thing two ways")

    src = (ROOT / RUNNER_REL).read_text(encoding="utf-8")
    default = re.search(r'--arms",\s*default="([^"]+)"', src)
    assert default, "the runner's --arms default is no longer parseable"
    listed = default.group(1).split(",")
    assert listed == ["none", "production", "tool_clear", "raised", "trigger90"], listed
    assert all(f"`{name}`" in body for name in listed), (
        "the default family the section describes is not the flag's default")
    assert "`closed_book`" in body and "`memory_eval`" in body, (
        "the section's worked example of the two senses colliding is gone: "
        "`memory_eval` is a directory arm whose runner takes --arms values, which "
        "is why the distinction is stated rather than assumed")
    assert "closed_book" in (EVAL / "run_memory_eval.py").read_text(encoding="utf-8")

    # Control: the disjointness assertion has teeth. `memory_eval` really is a
    # directory, so pretending it is a preset must trip the check above.
    assert (EVAL / "memory_eval").is_dir()
    assert (presets | {"memory_eval"}) & dirs, (
        "injecting a real directory name into the preset set did not trip the "
        "disjointness check, so nothing here is holding the two senses apart")


def test_context_window_delegates_to_the_section_and_says_nothing_unmeasured():
    """Clause 5: `context-window.md` no longer says the answer is absent, and every
    delegate of its own to [[measurement]] lands on a section that is there.

    Four moves, because a removed sentence and a dangling pointer are both ways to
    finish this item wrongly. The two removed spellings are asserted absent against
    the text kept above, so neither assertion is an empty pattern; every
    `[[measurement]] §…` reference in that doc has to match one heading of
    measurement.md by unique prefix — that drift is what made the original pointer
    wrong, so it is pinned for all of them, not only the new ones; the delegate
    paragraph is asserted to name the run's date and the fact that it was measured;
    and the fixtures are asserted to still contain what clause 5 removed.
    """
    cw = _text("context-window.md")
    cflat = _flat(cw)
    assert _flat(OLD_DISCLOSURE) not in cflat, (
        "the disclosure that measurement.md names neither arm is back, and "
        "measurement.md now carries the section it was disclaiming")
    assert "is compared" not in cflat, (
        "a compaction flag is described as waiting on a comparison again; the "
        "comparison ran on 2026-09-25 and ruled both flags stay off")
    assert "summary_persisted" in cflat and "memory_flush" in cflat, (
        "the doc no longer names the two presets at all — an emptied pointer is "
        "not a fixed one")

    refs = _MEASUREMENT_REF.findall(cw)
    assert refs, "context-window.md cites [[measurement]] with no named section"
    heads = set(_h2_sections(_text("measurement.md")))
    for ref in refs:
        _heading_for(ref.strip(), heads)

    paras = [q for q in cw.split("\n\n")
             if "`compaction.memory_flush`" in q and "app/memory_flush.py" in q]
    assert len(paras) == 1, (
        f"{len(paras)} paragraphs cover the memory_flush delegate, so clause 5 "
        "has nothing specific to grade")
    joined = _flat(paras[0])
    assert "measured against `summary_legacy` on 2026-09-25" in joined, joined
    assert "[[measurement]]" in joined and "§" in joined, joined

    # The fixtures still carry what was removed, so the two absences above are not
    # passing because the patterns went stale.
    assert OLD_CONTEXT_WINDOW_ROW.endswith("is compared |")
    assert "is compared" in OLD_CONTEXT_WINDOW_ROW
    assert "Neither is named in" in OLD_DISCLOSURE
    assert not _MEASUREMENT_REF.search(OLD_DISCLOSURE), (
        "the old disclosure carried a §-reference, so the reference check above "
        "would have passed on the text clause 5 removes — it is no longer a "
        "control")


#: The heading #2027 landed its prefix-break verdict under — inside this existing
#: doc, not in a new file. A new top-level doc would have had to move
#: `ARCH_DOC_SURFACE` above, which is the sweep's vacuity guard, and a measurement
#: write-up is not the place to change what the sweep grades.
REWRITE_COST_HEADING = "What a rewrite costs, priced per mechanism"

#: The line citations §What a rewrite costs makes for the two layers it prices as front
#: breaks, as (the source file, the statement that fixes the line, the citation the page
#: must carry with `{n}` standing for the derived line, and the slice it must appear in).
#:
#: #3573 converted these from frozen coordinates. The page used to cite the summary site
#: at line 505, which was true at `86aef7e5` when the review that wrote it was filed, and
#: had been fourteen lines stale ever since the commits that grew that module from 890
#: lines to 998 — while the node that pinned it stayed green, because a frozen number
#: grades the string, not the code. The corpus guards miss that shape too:
#: `test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree` only checks the
#: file exists and is long enough, and
#: `test_every_line_anchor_in_an_architecture_doc_lands_inside_a_definition`'s span rule
#: passes a drift that small, because the stale line and the true one sit inside the same
#: `def`. What is left is the
#: statement's TEXT, so that is what the number is derived from here.
FRONT_BREAK_SITES = (
    ("app/compaction.py",
     "new_convo: list[dict] = [CS.summary_message(record)]",
     "`app/compaction.py:{n}` is `new_convo: list[dict] = "
     "[CS.summary_message(record)]`",
     "section"),
    # `microcompact()` since #2583: the anchor used to be `:11`, a line of that module's
    # docstring, and a docstring is what a file says rather than what it does. The site is
    # the def, which is what the section prices as a front break.
    ("app/harness/microcompact.py",
     "def microcompact(",
     "app/harness/microcompact.py:{n}",
     "section"),
    # The same summary site as it is cited a second time, in the priced section's own
    # verdict paragraph (no heading of its own — §What a rewrite costs runs from `## ` to
    # `## `), and the reason that second citation is graded too: re-pointing only the first
    # would leave the page contradicting itself, and under the old literal it was free to.
    ("app/compaction.py",
     "new_convo: list[dict] = [CS.summary_message(record)]",
     "`app/compaction.py:{n}`, the front-most edit",
     "doc"),
)


def _statement_line(rel: str, needle: str) -> int:
    """The one line of a source file holding `needle`, read at test time.

    Refuses an ambiguous needle on purpose: a number derived from a statement that
    appears twice is a coin flip, which is the same unreliability the frozen number had
    with the extra property of looking computed.
    """
    lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
    hits = [i for i, line in enumerate(lines, start=1) if needle in line]
    assert len(hits) == 1, (
        f"{rel} holds {len(hits)} lines containing {needle!r}, so the citation this "
        "node derives from it would be ambiguous — narrow the needle to one statement")
    return hits[0]


def _front_break_site_gaps(doc: str) -> list[str]:
    """Which front-break citations this page does not make at the line the code holds.

    Takes the page as `_text`/a fixture hands it and flattens inside, because the section
    slice is cut from raw bytes by `_section` while the citation itself is prose. One
    reader for the live doc and for the fixture in
    `test_a_wrong_line_for_a_front_break_site_turns_the_citation_check_red`, so the two
    cannot disagree about what the pattern is (the shape #2933 set and #3574 copied).
    """
    sec = _flat(_section(doc, REWRITE_COST_HEADING))
    flat = _flat(doc)
    gaps: list[str] = []
    for rel, stmt, template, scope in FRONT_BREAK_SITES:
        want = template.format(n=_statement_line(rel, stmt))
        if want not in (sec if scope == "section" else flat):
            gaps.append(f"{rel} -> {want}")
    return gaps


def test_the_rewrite_cost_verdict_names_its_break_sites_and_its_command():
    """Clause 4: the verdict is prose in the doc, and every number in it resolves.

    Four halves, all graded on the one slice `_section` cuts, so nothing here can
    pass on text the reader never meets:

    * both front-break sites, each with the code it quotes and at the line that code
      occupies when the test runs — the `new_convo` statement that builds the compacted
      conversation with the summary at position 0, and `microcompact()`'s def line, the
      oldest-first clearing rule that puts microcompaction's break near the front. Both
      numbers come from FRONT_BREAK_SITES/_statement_line, never from a literal, so the
      doc can be corrected without editing this node (#3573);
    * the command that reproduces the arm table, as a `sql` fence answering BOTH
      freeing paths — a predicate reading only `turn_start.*` is what made this
      item's first draft report 235 turns instead of 360, and it fails silently;
    * the headline stated as NOT size-controlled, asserted by walking every
      occurrence of the word rather than by matching one sentence;
    * the figures quoted from `app/usage_store.py`'s own constants — the window, the
      row count and the total — so the prose and the module cannot drift apart
      without one of them going red.
    """
    from app import usage_store

    sec = _section(_text("context-window.md"), REWRITE_COST_HEADING)
    flat = _flat(sec)
    # The slice is the priced section, not an empty match: the arm table's own
    # headline ratio is inside it.
    assert "51.8" in flat, f"the section slice holds no measured ratio:\n{sec[:200]}"

    # (a) the front-break sites, named as sites rather than described, each at the line
    # its statement is on TODAY — #3573, see FRONT_BREAK_SITES. The line number is derived
    # from the source here rather than frozen, so a move inside the module costs the doc a
    # re-point instead of costing it its truth.
    page_text = _text("context-window.md")
    assert not _front_break_site_gaps(page_text), (
        "the page cites a front-break site at a line the code does not hold: "
        f"{_front_break_site_gaps(page_text)}")
    assert "Clearing is oldest-first by design" in flat, (
        "the microcompact site is cited without the rule that makes it a "
        "front break, so the citation prices nothing")

    # (b) the reproducing command, with both freeing paths in its arm predicate.
    fence = re.search(r"```sql\n(.*?)```", sec, re.DOTALL)
    assert fence, "no sql fence in the section, so the arm table cannot be re-run"
    sql = fence.group(1)
    assert "$.turn_start.tokens_freed" in sql and "$.relief_tokens_freed" in sql, (
        "the printed arm predicate reads only one of the two freeing paths, which "
        "is the mistake that filed this item with weaker numbers")
    assert "reprefill_tokens is not null" in sql, sql
    # Positive control for the assertion above: the single-path spelling this item's
    # retracted draft used is contained in the block, so the two-path check above is
    # grading a real extension of that shape and not a pattern nothing matches.
    assert "when coalesce(json_extract(compaction,'$.turn_start.tokens_freed'),0)>0" \
        in sql, sql
    # The window is quoted literally, BOTH bounds, inside the fence itself. Matching
    # the closing minute against the whole section would not do: the prose names that
    # minute anyway ("at 2026-10-01T16:28Z"), so a fence carrying only `ts>=` passes
    # while the command printed above the arm table answers every row from 2026-09-24
    # on — a strict superset of the 3,868-row / 112,908,568-token window the table
    # beside it is pinned to, and the discrepancy grows by a day's rows per day. The
    # bound is the same one `reprefill_attribution` closes its own row scan with.
    assert f"ts>='{usage_store.REPREFILL_WITNESS_SINCE}'" in sql, sql
    assert f"ts<'{usage_store.REPREFILL_WITNESS_UNTIL}'" in sql, (
        "the fence carries no upper bound, so the command above the arm table cannot "
        "return the table it is printed above on any re-run after the window closes:\n"
        + sql)
    # Control: the half-closed spelling is one character from the fenced one, so the
    # assertion above bites rather than matching a shape nothing else could write.
    assert f"ts>='{usage_store.REPREFILL_WITNESS_SINCE}'" in sql
    assert f"ts>='{usage_store.REPREFILL_WITNESS_UNTIL}'" not in sql
    assert "USAGE_DB" in sec and "app/paths.py" in sec, (
        "the command names no database to run against")

    # (c) the headline is not presented as size-controlled. The invariant is on the
    # CLAIM, not on the word: since #3574 published the pairing the section also says
    # "no size-controlled ratio can be quoted from it", which is the same kind of honest
    # sentence as the "the paired size-controlled ratio … is owed" line it replaced, and
    # is the reason a word-count would be the wrong pin here.
    NEGATED = "That 51.8× is not size-controlled, and is stated as such."
    assert NEGATED in flat, (
        f"the section never states the headline as {NEGATED!r}:\n{flat[:400]}")
    assert "size-controlled" in flat, (
        "the section stopped using the words at all, and an absent claim is not a "
        "caveat — clause 4 asks for the headline stated with its caveat")
    affirmative = re.compile(r"\bis\s+size-controlled")
    assert not affirmative.search(sec), (
        "the section states the headline ratio as size-controlled: "
        f"…{sec[affirmative.search(sec).start() - 80:affirmative.search(sec).end() + 40]}…")
    # Positive control: the same regex fires on the negated sentence with its `not`
    # removed, so the assertion above is not searching a shape that cannot occur.
    assert affirmative.search(NEGATED.replace("not ", "")), (
        "the affirmative pattern matches even the doc's own caveat stripped of its "
        "'not', so it was never going to catch a re-write")

    # (d) the constants the replay route is driven by are the ones the prose quotes.
    assert usage_store.REPREFILL_WITNESS in sec, sec[:400]
    assert f"{usage_store.REPREFILL_WITNESS_ROWS:,} rows" in flat
    assert f"{usage_store.REPREFILL_WITNESS_TOTAL:,}" in flat
    assert "REPREFILL_WITNESS_SINCE" in sec and "REPREFILL_WITNESS_UNTIL" in sec, (
        "the section no longer names the two constants the replay window is cut "
        "from, so its figures cannot be re-derived")
    assert usage_store.REPREFILL_WITNESS_UNTIL[:16] in sec, (
        "the minute the prose says it measured at is no longer the minute the "
        "replay window closes at, so the command and the published split are two "
        "different windows")
    # The bucket the trade is priced at, row and all — the same (n, Σ) pair
    # `test_the_extract_replays_to_its_own_published_split` re-derives from the
    # committed witness bytes, kept here as the sentence a reader quotes.
    assert "| `turn_start:microcompact` | 236 | 68,444,409 |" in sec, flat[:400]


def test_the_priced_microcompact_table_is_labelled_with_the_regime_it_measured_in(
        monkeypatch):
    """source: architecture/context-window.md § What a rewrite costs, priced per
    mechanism, the paragraph headed "The regime this table prices".
    claim: the `turn_start:microcompact` 60.6% row is labelled as measured with
    `microcompact_reduction_sidecar` off, states how many of its window rows ran with
    the read-time sidecar on, and names the call that re-derives that count.

    #3576's premise is that one figure carried two regimes silently: since #2168 a turn
    can have its previous turn's in-turn reduction re-applied at read time instead of
    clearing from disk again, and that path is the same repeat front break this bucket
    prices — while the knob was off by default, which it stayed until #3641 shipped
    it on (2026-10-31) and which is why this window can still be called single-regime.
    A label a reader cannot check is the same
    claim in a nicer font, so the stated count is re-derived here over the committed
    witness bytes (the same route `test_the_extract_replays_to_its_own_published_split`
    takes) through the instrument's own `sidecar` block: if those bytes ever hold a
    knob-on row the page has not noticed, this fails.
    """
    import tempfile
    from app import usage_store

    doc = _text("context-window.md")
    sec = _flat(_section(doc, REWRITE_COST_HEADING))

    assert "microcompact_reduction_sidecar" in sec, (
        "the section prices microcompaction without naming the knob whose off-regime "
        "this is, so a reader cannot find what to turn on for the other half")
    assert "apply_reduction_sidecar" in sec, (
        "the label names the option but not the mechanism #2168 added, which is the "
        "thing whose absence the count is measuring")
    assert "60.6%" in sec and "sidecar off" in sec, (
        "the 60.6% row is no longer stated as one regime's price: "
        f"{sec[:400]}")

    m = re.search(r"number of knob-on rows is (\d+)", sec)
    assert m, (
        "the section states no knob-on row count for its own window, so the figure is "
        "regime-less again — the exact shape #3576 was filed on")
    stated = int(m.group(1))
    assert "reprefill_attribution" in sec and "REPREFILL_WITNESS_SINCE" in sec \
        and "REPREFILL_WITNESS_UNTIL" in sec, (
        "the label states a count without naming the call and the window constants "
        "that re-derive it")

    # Derived, not transcribed: replay the extract the table was produced from and ask
    # the instrument how many of ITS rows record the read-time sidecar being consulted.
    from tests.board_presence import vault_root

    extract = (vault_root() / "backlog" / "data"
               / "2026-10-01.2027-reprefill-witness.jsonl")
    assert extract.is_file(), extract
    assert len(extract.read_text(encoding="utf-8").splitlines()) \
        == usage_store.REPREFILL_WITNESS_ROWS, (
        "the committed extract no longer holds the number of rows the window is "
        "quoted as, so the count below measures a different sample than the doc's")
    with tempfile.TemporaryDirectory() as td:
        db = usage_store.replay_usage_extract(extract, db_path=Path(td) / "usage.db")
        monkeypatch.setattr(usage_store, "DB_PATH", db)
        attr = usage_store.reprefill_attribution(
            since=usage_store.REPREFILL_WITNESS_SINCE,
            until=usage_store.REPREFILL_WITNESS_UNTIL)
    reg = attr["sidecar"]["regimes"]
    assert attr["rows"] == usage_store.REPREFILL_WITNESS_ROWS, (
        "the window this node asks about is not the window the table is pinned to, so "
        "the comparison below is about some other window")
    assert reg[usage_store.SIDECAR_ON]["rows"] == stated, (
        f"the section says {stated} of its rows ran with the read-time sidecar on; the "
        f"extract it was measured on holds "
        f"{reg[usage_store.SIDECAR_ON]['rows']}, so the label is transcription")
    assert reg[usage_store.SIDECAR_OFF]["rows"] == attr["rows"], (
        "the extract is not a single-regime window, so the page's label and the "
        "per-regime split it points at disagree")
    assert attr["sidecar"]["unmeasured"] is True, (
        "the instrument stopped disclosing an unmeasured regime inside the very window "
        "the doc calls unmeasured")

    # The seeded drift: a page stating one knob-on row more than the extract holds is
    # refused by the equality above, so what is graded is the number, not its magnitude.
    assert stated + 1 != reg[usage_store.SIDECAR_ON]["rows"], (
        "one knob-on row more than the page states would still satisfy the assertion "
        "above, so that assertion was never comparing the two counts")


#: The offset the positive control below drifts a citation by. Fourteen is not arbitrary:
#: it is the size of the drift #3573 found — the page fourteen lines behind the live
#: statement it cites —
#: which is what made it invisible to
#: `test_every_line_anchor_in_an_architecture_doc_lands_inside_a_definition` — that rule sees
#: a citation inside the right `def` and passes it. The claim is exact only for the summary
#: site: the microcompact arm's -14 lands above `def microcompact(` and so outside its span.
#: The asymmetry grades nothing, because only the compaction arm is the case the span rule
#: cannot see. A control that moved a number a thousand lines would prove the reader works and
#: prove nothing about the guard that matters.
STALE_SITE_OFFSET = 14


def test_a_wrong_line_for_a_front_break_site_turns_the_citation_check_red():
    """The converted halves grade the number, not just recompute it.

    #3573's defect was a citation that was fourteen lines wrong and green, so the control
    that proves the conversion is not decorative is one that reproduces exactly that: a
    page whose citation is inside the right definition but not on the right line. The
    wrong number is produced by moving the derived one, never by naming a literal, so this
    node cannot go red for the reason the doc it seeds went stale.
    """
    text = _text("context-window.md")

    def _recited(rel: str, stmt: str, step: int) -> str:
        """The page with every citation of `rel`'s site moved `step` lines off the derived
        line. Seeded on raw bytes, not on `_flat` output: `_section` cuts the priced slice
        by a line-anchored `^## ` regex, and flattened text has no line anchors left."""
        live = _statement_line(rel, stmt)
        hits = _flat(text).count(_flat(f"`{rel}:{live}`"))
        assert hits, (
            f"the page holds no `{rel}:{live}` citation for the loop to move, so every arm "
            "below — the zero-drift one included — is iterating nothing")
        return text.replace(f"`{rel}:{live}`", f"`{rel}:{live + step}`")

    for rel, stmt, _template, _scope in FRONT_BREAK_SITES:
        for step in (STALE_SITE_OFFSET, -STALE_SITE_OFFSET):
            gaps = _front_break_site_gaps(_recited(rel, stmt, step))
            assert any(rel in g for g in gaps), (
                f"drifting {rel}'s citation by {step:+d} lines left "
                f"_front_break_site_gaps() clean ({gaps}), so the converted check grades "
                "the shape of a citation, not the line the statement is on — which is "
                "the defect #3573 was filed about")
        assert not _front_break_site_gaps(_recited(rel, stmt, 0)), (
            f"zero drift on {rel} is not clean, so the assertion above cannot "
            "distinguish a wrong number from the reader's own seeding")


# ────────────────────────────────────────────────────────── command spellings
#
# The half above proves a doc's *path* resolves. It cannot see whether a doc's
# *command* resolves: `_CITATION` only fires on a span with a slash in it, so
# `run-fixtures-eval` — a verb `architecture/measurement.md` once asserted for
# `app/harness/supply_chain.py`, which the module never dispatched — extracted
# as nothing and the check stayed silent while an operator following the doc
# got a usage dump and exit 1 (#1792). This is the same failure the path half
# guards, one layer up: a citation that resolves to no code.
#
# A claim is graded only where the target module has a dispatch chain to grade
# it against. A module that dispatches no subcommand at all (a library, or a
# script with only flags) cannot be mis-cited as having one, and the alternative
# — reporting a bare identifier beside such a module — reads a symbol citation
# as a broken command. Every top-level doc is swept (#1890), so this scoping,
# not a list of docs or modules, is what keeps the half quiet: of the corpus's 15
# command spans, 3 sit beside a module with no chain and are skipped on that
# property alone — see the finding appended to #1792 and the rulings in this
# file's docstring.

_COMMAND_SPAN = re.compile(r"`([^`\n]+)`")
# `.py` path with an optional `:NNN` anchor — the same shape `cited_paths` takes.
_PATH_SCRIPT = re.compile(r"\A(?P<mod>(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_\-]+\.py)"
                          r"(?::\d+)?\Z")
# `python -m` takes a dotted module, which has no slash and so never reaches
# `cited_paths` at all.
_DOTTED_MODULE = re.compile(r"\A(?P<mod>[A-Za-z_][A-Za-z0-9_]*"
                            r"(?:\.[A-Za-z_][A-Za-z0-9_]*)+)\Z")
_INTERPRETER = re.compile(r"(?:^|/)python\d*(?:\.\d+)?\Z")
# A subcommand, as this tree spells them: lowercase words joined by hyphens
# (`scan`, `write-baseline`, `board-decisions`). An underscore is excluded on
# purpose: the only subcommand strings in the repo carrying one are private
# helpers (`add_parser("_child")`), while every snake_case span a doc brackets
# after a module is a *symbol* citation — `check_bash_command`,
# `protected_write_roots`, `check_deployed_copies`.
_COMMAND_WORD = re.compile(r"\A[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z")
# A git commit id, which prose cites in a provenance parenthetical right where a
# command list goes: `agent_mcp/_path_sandbox.py` (#2109, landed `b3b652b6`).
# Seven hex characters is git's own short-id floor, and this tree cites 8 — the
# id that made #3135 red. Refused on the DOC side only: the source side reads its
# verbs out of `add_parser(...)`, where the spelling is authoritative whatever it
# looks like, while harvesting from prose has to guess, and a hex span there is
# provenance no operator could run. Undropped, that guess became two claims
# beside a module with no dispatch chain, which grew the sweep node's excused
# list from three to five and fired its anti-vacuity pin (#3135) — and
# the arch-review cadence writes this exact shape into the Review log of whatever
# doc it reviews next, so rewording the doc once would only go red again.
_COMMIT_SHA = re.compile(r"\A[0-9a-f]{7,}\Z")
# A bracket opened right after a module citation is the doc's own way of saying
# "and these are its commands" — `supply_chain.py` (`fixtures`,
# `scan --write-baseline`). Prose inside the bracket ends the list.
_LIST_GAP = re.compile(r"\A[\s,]*\Z")


def _harvestable_verb(tok):
    """True for a span a doc sits beside a module citation that may be read as a
    subcommand: verb-shaped, and not a git commit id."""
    return bool(_COMMAND_WORD.match(tok)) and not _COMMIT_SHA.match(tok)


def _script_module(tok):
    """The repo file a `.py` path token names, or None."""
    m = _PATH_SCRIPT.match(tok)
    if not m:
        return None
    p = ROOT / m.group("mod")
    return p if p.is_file() else None


def _span_module_and_rest(span):
    """(module file, the tokens after it) when a span names a module on disk.

    Two shapes reach a module: `[interpreter] path/to/script.py …` and
    `[interpreter] -m dotted.module …`, with the interpreter allowed anywhere in
    front (`.venvs/lloyd/bin/python -m …`). The module must be the first token
    after the interpreter and `-m`, so a span that merely *starts* with a cited
    path (`server.py's USAGE constant`, `web/src/app/page.tsx:1095`) has nothing
    left that can be a subcommand and is not a claim.
    """
    toks = span.split()
    i = 0
    while i < len(toks) and _INTERPRETER.search(toks[i]):
        i += 1
    module = None
    if i < len(toks) and toks[i] == "-m" and i + 1 < len(toks):
        dotted = _DOTTED_MODULE.match(toks[i + 1])
        if dotted:
            p = ROOT / (dotted.group("mod").replace(".", "/") + ".py")
            module = p if p.is_file() else None
        i += 2
    elif i < len(toks) and (module := _script_module(toks[i])) is not None:
        i += 1
    return module, toks[i:]


def _only_flags(rest):
    """True when the leftover tokens are flags and the values they were given."""
    i = 0
    while i < len(rest):
        if not rest[i].startswith("-"):
            return False
        i += 1
        if i < len(rest) and not rest[i].startswith("-"):
            i += 1                    # a value sitting right after its flag
    return True


def command_claims(text):
    """Every code span in *text* that claims a subcommand of a module: (line,
    span, module path, verb).

    An inline claim is a span carrying the module and the verb together; a list
    claim is a verb span sitting inside a bracket opened immediately after a
    module citation on the same line. A module cited without a verb is recorded
    only so the list form has something to hang on — nothing here is decided
    about a module that is not on disk. A span that is a git commit id
    (`_COMMIT_SHA`) is never a verb, so a provenance parenthetical beside a
    module makes no claim at all.
    """
    claims = []
    for ln, line in enumerate(text.splitlines(), 1):
        cited = None                  # module named to the left, on this line
        listing = None                # module whose bracketed list we are in
        opened = False                # the list was opened by this span's gap
        prev_end = None
        for m in _COMMAND_SPAN.finditer(line):
            span = m.group(1)
            gap = line[prev_end:m.start()] if prev_end is not None else ""
            if listing is None and cited is not None and re.match(r"\A\s*[\(\[]", gap):
                listing, opened = cited, True
            module, rest = _span_module_and_rest(span)
            if module is not None:
                if rest and _harvestable_verb(rest[0]):
                    claims.append((ln, span, module, rest[0]))
                cited, listing, opened, prev_end = module, None, False, m.end()
                continue
            if listing is not None:
                if ((opened or _LIST_GAP.match(gap)) and rest
                        and _harvestable_verb(rest[0]) and _only_flags(rest[1:])):
                    claims.append((ln, span, listing, rest[0]))
                    opened, prev_end = False, m.end()
                    continue
                listing = None        # prose in the bracket ends the list
            # Neither a command nor a verb inside someone else's list: the
            # current module is gone, so a later bracket on this line cannot
            # borrow it.
            cited, opened, prev_end = None, False, m.end()
    return claims


# --------------------------------------------------------------------------- #
# The dispatch chain, read by parsing — never by importing. `app.harness.
# supply_chain` and `workers.sources.automod_regression` pull in enough of the
# machine that importing them from a gate worktree is its own hazard, and this
# file runs there (#1721). AST parsing has the same answer with no side effects.
# --------------------------------------------------------------------------- #

_USES_A_COMMAND = {"command", "cmd", "subcommand", "verb", "action"}
_USAGE_VARIABLES = {"USAGE", "CLI", "HELP", "USAGE_TEXT", "EPILOG"}
#: The argument vector itself, under either spelling this tree uses: a bare
#: `argv` for a `main(argv=None)` helper, or `sys.argv` in a script that reads
#: it directly.
_ARGV_NAME = "argv"


def _is_argv(node):
    """Is this expression the argument vector — `argv`, `sys.argv`?"""
    if isinstance(node, ast.Name):
        return node.id.lower() == _ARGV_NAME
    if isinstance(node, ast.Attribute):
        return node.attr.lower() == _ARGV_NAME
    return False


def _dispatch_slot(node):
    """Is this expression the thing a subcommand gets compared against?

    Two ways a subscript is one, and they name different halves of it: the
    *index* being command-named is a lookup table (`DISPATCH[command]`), while
    the *base* being the argument vector is a stdlib-only script reading its own
    positional arguments (`agent-services/rpc/lloyd_rpc.py:243`,
    `if len(argv) < 2 or argv[0] not in ("call", "map")`). Only the index case
    was read, so the RPC client's chain harvested the one verb that also turned
    up in a `verb == "call"` comparison and reported `map`, which
    `architecture/harness.md:1573` correctly cites, as invented (#1890). A
    positional integer index is required: `sys.argv[1:]` is a slice, not a slot.
    """
    if isinstance(node, ast.Name):
        return node.id.lower() in _USES_A_COMMAND
    if isinstance(node, ast.Attribute):
        return node.attr.lower() in _USES_A_COMMAND
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        if str(node.slice.value).lower() in _USES_A_COMMAND:
            return True
        return _is_argv(node.value) and isinstance(node.slice.value, int)
    return False


def _verb_like(value) -> bool:
    """Is this compared constant a subcommand, as opposed to a flag or prose?

    The span grammar already refuses a flag on the doc side (`_COMMAND_WORD`
    needs a leading lowercase letter, which is why `-h, --help` never enters a
    chain from a usage string). The same grammar has to decide the code side, or
    harvesting `sys.argv` turns a flag check into a whole dispatch chain:
    `agent-services/services/idle-worker/check-github-releases.py:184` compares
    `sys.argv[1] == "--init"`, and read naively that module's chain would be one
    flag — grading every verb anyone ever cites against it, and reporting a doc
    that cited `scan` beside a module that takes no subcommand at all. With the
    flag dropped that module has no chain and is skipped, which is the sentence
    `undispatched_claims` already applies to a library (#1890 clause 3).
    """
    return isinstance(value, str) and bool(_COMMAND_WORD.match(value))


class _Chain(ast.NodeVisitor):
    """Collects every subcommand a module can dispatch to, and what it forwards.

    Four spellings cover this tree: argparse `add_parser("x")`, argparse
    `add_argument("command", choices=(…))`, a comparison against a
    command-shaped name *or a positional of `argv`/`sys.argv`*
    (`if command == "gate"`, `if argv[0] not in ("call", "map")`), and a `match`
    over one. Plus the `USAGE` string the module prints when it does not
    recognise a verb, whose leading word per line is a verb it does. A compared
    constant counts only if `_verb_like` says so: a flag is not a subcommand.
    """

    def __init__(self):
        self.verbs = set()
        self.usage = ""
        self.imports = []
        self.forwards_main = False

    @staticmethod
    def _strings(node):
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return [e.value for e in node.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        return []

    def visit_Assign(self, node):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id.upper() in _USAGE_VARIABLES:
                v = node.value
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    self.usage += v.value + "\n"
        self.generic_visit(node)

    def visit_Call(self, node):
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr == "main":
            self.forwards_main = True
        elif isinstance(f, ast.Name) and f.id == "main":
            self.forwards_main = True
        if isinstance(f, ast.Attribute) and f.attr == "add_parser" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                self.verbs.add(first.value)
        if isinstance(f, ast.Attribute) and f.attr == "add_argument" and node.args:
            first = node.args[0]
            positional = (isinstance(first, ast.Constant)
                          and isinstance(first.value, str)
                          and not first.value.startswith("-"))
            if positional:
                for kw in node.keywords:
                    if kw.arg == "choices":
                        self.verbs.update(self._strings(kw.value))
        self.generic_visit(node)

    def visit_Compare(self, node):
        sides = [node.left, *node.comparators]
        if any(_dispatch_slot(x) for x in sides):
            for x in sides:
                if isinstance(x, ast.Constant) and _verb_like(x.value):
                    self.verbs.add(x.value)
            for op, other in zip(node.ops, node.comparators):
                if isinstance(op, (ast.In, ast.NotIn)):
                    self.verbs.update(v for v in self._strings(other) if _verb_like(v))
        self.generic_visit(node)

    def visit_Match(self, node):
        if _dispatch_slot(node.subject):
            for case in node.cases:
                stack = [case.pattern]
                while stack:
                    pat = stack.pop()
                    if (isinstance(pat, ast.MatchValue)
                            and isinstance(pat.value, ast.Constant)
                            and isinstance(pat.value.value, str)):
                        self.verbs.add(pat.value.value)
                    for field in getattr(pat, "_fields", ()):
                        child = getattr(pat, field)
                        for c in (child if isinstance(child, list) else [child]):
                            if isinstance(c, ast.pattern):
                                stack.append(c)
        self.generic_visit(node)

    def visit_Import(self, node):
        self.imports.extend(a.name for a in node.names)

    def visit_ImportFrom(self, node):
        if node.module:
            self.imports.extend(f"{node.module}.{a.name}" for a in node.names)


def _usage_words(usage):
    """Verbs named by a module's usage string.

    A command entry is an indented line sitting in the block's least-indented
    column, and its first word is the verb — which is how the one usage block in
    this tree that lists verbs at all formats them:
    `app/harness/supply_chain.py:1772-1784` puts `scan`, `deps`, `provenance` and
    `fixtures` at two spaces and their descriptions at eight. Everything else is
    skipped: the unindented `usage:` synopsis, whose first word is not a verb;
    the descriptions wrapped deeper than the entries, whose first words are prose
    — :1782 and :1783 resume under `fixtures` beginning `the`, and read as
    entries they would teach the checker that `the` is a subcommand, waving
    through any doc that said so; and a `--flag`, which is a flag and not a
    subcommand. A module that spells its verbs only here dispatches them exactly
    as if the code compared them.
    """
    entries = [ln for ln in usage.splitlines() if ln[:1].isspace() and ln.strip()]
    if not entries:
        return set()
    column = min(len(ln) - len(ln.lstrip()) for ln in entries)
    words = set()
    for ln in entries:
        if len(ln) - len(ln.lstrip()) != column:
            continue
        first = ln.split()[0]
        if _COMMAND_WORD.match(first):
            words.add(first)
    return words


_chain_cache = {}


def _chain_of(path):
    """(verbs defined here, module it forwards to) for a repo file."""
    src = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return set(), None
    c = _Chain()
    c.visit(tree)
    verbs = c.verbs | _usage_words(c.usage)
    forward = None
    if not verbs and c.forwards_main:
        # A forwarder (scripts/automod/regression_runner.py is 16 lines and 701
        # bytes) names no verb itself. It is followed only when it dispatches
        # nothing locally and calls a `main`, which is what a forwarder is; the
        # deepest import name it holds is the module, not the package it sits
        # in, so a shim is never confused with its own `__init__`.
        named = sorted({i for i in c.imports if not i.startswith("_")},
                       key=lambda n: (n.split(".")[-1] == path.stem,
                                       n.count(".")),
                       reverse=True)
        for name in named:
            p = ROOT / (name.replace(".", "/") + ".py")
            if p.is_file() and p != path:
                forward = p
                break
    return verbs, forward


def dispatch_verbs(path, _seen=frozenset()):
    """Every subcommand *path* can be invoked with, following one forwarding
    import when the file itself dispatches nothing."""
    if path in _chain_cache:
        verbs, forward = _chain_cache[path]
    else:
        verbs, forward = _chain_of(path)
        _chain_cache[path] = (verbs, forward)
    if verbs or forward is None or forward in _seen:
        return verbs
    return dispatch_verbs(forward, _seen | {path})


def undispatched_claims(text, label="<doc>"):
    """Report lines for the command claims in *text* whose verb the module they
    name does not dispatch.

    A module with no dispatch chain at all is not graded against: a library or
    a flag-only script cannot be mis-cited with a subcommand, and reporting a
    bare identifier beside one would read a symbol citation as a broken
    command.
    """
    reports = []
    for ln, span, module, verb in command_claims(text):
        known = dispatch_verbs(module)
        if not known:
            continue
        if verb not in known:
            reports.append(
                f"{label}:{ln} cites `{span}`, but `{verb}` is not a subcommand "
                f"of {module.relative_to(ROOT)} — its dispatch chain is "
                f"{sorted(known)}, so an operator following the doc gets the "
                f"module's usage dump and exit 1")
    return reports


def test_the_command_sweep_covers_every_architecture_doc():
    """Clause 1 (#1890): the graded surface is the corpus, not the #1699 docs.

    `NEW_DOCS` protected 2 of the corpus's 15 command spans, both in
    `measurement.md`; the other 13 sat in 7 docs no node read, and the report the
    corpus-wide sweep produced was one of them. The sweep now reads
    `ARCH.glob("*.md")`, the same glob `workers/sources/arch_review.py::doc_slugs`
    uses to decide what is a review unit at all — a doc cannot be reviewed by a
    cadence it is not in, and it cannot be graded by a check that is not in it
    either. `ARCH_DOC_SURFACE` is what stops "the sweep reads the glob" from
    meaning "the sweep reads whatever it happens to find".
    """
    docs = sorted(ARCH.glob("*.md"))
    assert len(docs) == ARCH_DOC_SURFACE, (
        f"the glob found {len(docs)} top-level architecture docs, want "
        f"{ARCH_DOC_SURFACE}. The sweep grades the glob's output, so a count that "
        f"moved means either a doc landed (update the constant and the sweep now "
        f"grades it too) or this file is reading the wrong tree")

    graded = []
    for p in docs:
        text = p.read_text(encoding="utf-8", errors="replace")
        graded += [(p.name, ln, verb) for ln, span, module, verb
                   in command_claims(text) if dispatch_verbs(module)]

    assert graded, ("the command sweep graded nothing across "
                    f"{len(docs)} docs about this machine, which means the "
                    "extractor or the resolver went stale — the same vacuity the "
                    "path half pins at its own extractor")
    # The widening itself: claims outside the #1699 docs are being graded, not
    # skipped. Anything that narrowed the sweep back — a per-doc exemption, a
    # re-introduced `for slug in NEW_DOCS` — empties this set.
    outside = sorted({g for g in graded if g[0] not in NEW_DOCS})
    assert outside, (
        "every graded command claim came from the #1699 docs, so the other "
        f"{ARCH_DOC_SURFACE - len(NEW_DOCS)} docs are grading nothing")

    # What it graded, pinned so the aggregate above cannot be satisfied by one
    # lucky span: both verbs the supply-chain row cites (#1792's pins, kept).
    assert ("measurement.md", 73, "fixtures") in graded, graded
    assert ("measurement.md", 73, "scan") in graded, graded


def test_no_architecture_doc_cites_a_command_its_module_does_not_dispatch():
    """Clause 4 (#1890): the corpus decides clean, and nothing is excused by name.

    Zero reports is only worth something if the sweep is the one that graded
    twelve claims to get there, so this node pins the shape of the pass alongside
    it: which docs contributed a graded claim, and which claims were skipped —
    the latter because the skip is the one place a false negative can hide, and
    `undispatched_claims` excuses a claim on exactly one property, that the module
    cited has no dispatch chain at all. A fourth name entering `excused` means a
    citation stopped being graded and nobody read why; a name leaving `graded_by`
    means a doc's claims went ungraded, which is what an exemption list looks
    like from the inside.
    """
    docs = sorted(ARCH.glob("*.md"))
    assert len(docs) == ARCH_DOC_SURFACE, (
        f"{len(docs)} top-level docs, want {ARCH_DOC_SURFACE} — see the sweep node")

    bad, graded_by, excused = [], set(), []
    for p in docs:
        text = p.read_text(encoding="utf-8", errors="replace")
        bad += undispatched_claims(text, p.name)
        for ln, span, module, verb in command_claims(text):
            if dispatch_verbs(module):
                graded_by.add(p.name)
            else:
                excused.append((p.name, verb))

    assert not bad, "\n".join(bad)
    # `autonomy-jobs.md` joined the set with #2630, which is the set growing in the
    # right direction: §Watch the machinery cites the commands its seven jobs run —
    # `scripts/step_conformance.py replay`, `scripts/maintenance/referential_integrity.py
    # --record`, `python -m scripts.mitigation_drill`, `scripts/automod/landed_outcomes.py
    # --record` — and each of those modules has a dispatch chain, so the claims are
    # graded rather than excused. A doc that started making checkable command claims
    # is what this sweep exists to collect, not a defect; the entry above, whose
    # module has no chain, is the shape that would need reading.
    assert graded_by == {"automod.md", "autonomy-jobs.md", "harness.md",
                         "infrastructure.md", "measurement.md", "testing.md", "workers.md",
                         "research-pipeline.md", "voice.md", "workers-jobs.md"}, (
        f"graded claims came from {sorted(graded_by)}; harness.md among them is "
        f"the point of #1890 — its `lloyd_rpc.py` row was the report the widening "
        f"existed to settle")
    assert sorted(excused) == [("djev.md", "rerank"),
                               ("harness.md", "structure"),
                               ("mission-control.md", "route")], (
        "a command claim was skipped, or stopped being skipped, and the only "
        "legitimate reason is the cited module having no dispatch chain: "
        "check whether that module grew one, not whether the doc is on a list")


def test_an_argv_positional_test_is_read_as_a_dispatch_chain():
    """Clause 2 (#1890): `argv[0] not in ("call", "map")` IS the dispatch chain.

    `agent-services/rpc/lloyd_rpc.py` is stdlib-only and takes no argparse: it
    checks its first positional argument against a tuple at :243 and branches on
    `verb == "call"` at :261. Reading only the second spelling is why its chain
    came back as `{'call'}` and `architecture/harness.md:1573`, which correctly
    cites `call` and `map` with `concurrency`, was reported as inventing `map` —
    a doc graded wrong by the reader, the exact mistake #1792 was filed to stop.
    The synthetic half is the `argv-positional` and `sys-argv-positional` rows of
    `_DISPATCH_SOURCES`, run by `test_each_dispatch_spelling_yields_its_verbs`.
    """
    rpc = ROOT / "agent-services/rpc/lloyd_rpc.py"
    assert dispatch_verbs(rpc) == {"call", "map"}, (
        f"lloyd_rpc.py harvested {sorted(dispatch_verbs(rpc))}; its usage dump at "
        f":240 prints `call` and `map` and its guard is "
        f"`argv[0] not in (\"call\", \"map\")`, so a chain missing either one "
        f"reports a correct doc as invented")

    # The doc line that was reported: graded against the corpus's own extractor,
    # this is the report #1890 removes.
    assert undispatched_claims(_text("harness.md"), "harness.md") == [], (
        "harness.md reports again: " + "; ".join(
            undispatched_claims(_text("harness.md"), "harness.md")))


def test_a_flag_shaped_token_is_never_harvested_as_a_verb():
    """Clause 3 (#1890): harvesting `argv` must not turn a flag into a subcommand.

    `agent-services/services/idle-worker/check-github-releases.py:184` reads
    `if len(sys.argv) > 1 and sys.argv[1] == "--init"`, and naively that module's
    entire dispatch chain is one flag. Grading against a one-flag chain is worse
    than grading nothing: every verb anyone ever brackets beside that module is
    then reported as invented, and the doc that said `scan` beside a script that
    takes `--init` or nothing would be sent off to fix a line that is right. With
    the flag dropped the module has no chain, and the sentence
    `undispatched_claims` already applies to a library covers it.
    """
    assert not _verb_like("--init") and not _verb_like("-i"), (
        "a flag-shaped token was accepted as a subcommand, which is the harvest "
        "this node exists to refuse")
    assert _verb_like("board-pass") and not _verb_like("check_deployed_copies"), (
        "_verb_like stopped being the same grammar the doc side uses: hyphen-joined "
        "lowercase verbs in, snake_case symbols and flags out")

    flag_only = ROOT / "agent-services/services/idle-worker/check-github-releases.py"
    assert dispatch_verbs(flag_only) == set(), (
        f"check-github-releases.py harvested {sorted(dispatch_verbs(flag_only))}; "
        f"it compares only `sys.argv[1] == \"--init\"`, so it takes no subcommand "
        f"and must be skipped rather than graded against one flag")

    # Positive control: the verbs beside it ARE extracted, so the empty report
    # below is the chain-less skip and not the extractor going blind.
    line = ("`agent-services/services/idle-worker/check-github-releases.py` "
            "(`scan`, `board-pass`)\n")
    assert [c[3] for c in command_claims(line)] == ["scan", "board-pass"], (
        "the extraction itself found nothing, so the skip proves nothing")
    assert undispatched_claims(line) == [], undispatched_claims(line)


def test_a_git_commit_id_beside_a_module_is_never_read_as_a_subcommand():
    """#3135: the doc half of the span grammar refuses a git commit id as a verb.

    `agent_mcp/_path_sandbox.py` (#2109, landed `b3b652b6`) is provenance prose
    the 2026-10-21 arch-review wrote into vault-protection.md at :131 and :400.
    `_COMMAND_WORD` accepts `b3b652b6` — lowercase hex is a legal subcommand
    spelling — so the citation was harvested as a command claim against a module
    with no dispatch chain, and the excused list in
    `test_no_architecture_doc_cites_a_command_its_module_does_not_dispatch` grew
    from the three claims it pins to five. That pin compares the whole sorted
    list, so an unexplained ARRIVAL fails it exactly like a drop — which is why a
    green tree went red with no round's diff present.

    Both harvest sites are refused — the list site (a bracket opened right after
    the module, the shape that fired here) and the inline site (module and token
    inside one span): a citation whose only candidate verb is a commit id makes no
    claim at all. Positive controls beside each refusal, same module and same
    bracket shape with a verb-shaped token in the sha's place, so the two empties
    are the refusal and not the extractor going blind; and the source side still
    accepts a hex-worded verb, because there the spelling is read out of
    `add_parser(...)`, not guessed from prose.
    """
    assert command_claims(
        "`agent_mcp/_path_sandbox.py` (#2109, landed `b3b652b6`)\n") == []
    assert [v for _, _, _, v in command_claims(
        "`app/harness/supply_chain.py` (landed #2109, `status`)\n")] == ["status"], \
        "the list site stopped harvesting a verb-shaped token in that bracket shape"

    assert command_claims("`app/harness/supply_chain.py b3b652b6`\n") == [], \
        "the inline site still read a commit id as a subcommand"
    assert [v for _, _, _, v in command_claims(
        "`app/harness/supply_chain.py status`\n")] == ["status"], \
        "the inline site stopped harvesting a real verb"

    assert _verb_like("b3b652b6"), (
        "the refusal moved off the doc side: a source verb that spells as hex is "
        "read out of add_parser(...), where the spelling is authoritative")

    cited = [v for f in sorted(ARCH.glob("*.md"))
             for _, _, _, v in command_claims(
                 f.read_text(encoding="utf-8", errors="replace"))
             if v and _COMMIT_SHA.match(v)]
    assert cited == [], (
        f"the live corpus cites {cited} as subcommands again — the arch-review "
        f"cadence writes this exact prose into the Review log of whatever doc it "
        f"reviews next, so the refusal belongs in the extractor, not the doc")


def test_the_widened_sweep_is_shown_able_to_fail(tmp_path):
    """Clause 5 (#1890): wider must not mean weaker — a doc nobody has ever
    heard of still gets reported on the first run.

    The tmp doc is outside `NEW_DOCS` and outside `ARCH/` entirely, so this is
    the widened function being shown to decide something the corpus cannot: the
    invented verb is reported, the verb the module really dispatches is not, and
    neither verdict depends on the doc's name. It is the same call the sweep
    makes, on text no pin covers.
    """
    doc = tmp_path / "a-doc-that-does-not-exist-yet.md"
    assert doc.name not in NEW_DOCS and not (ARCH / doc.name).exists(), (
        "the fixture doc joined the graded corpus, so this is not an unseen doc")

    doc.write_text("Run `python -m app.harness.supply_chain run-fixtures-eval` "
                   "to refresh it.\n", encoding="utf-8")
    reports = undispatched_claims(doc.read_text(encoding="utf-8"), doc.name)
    assert len(reports) == 1, reports
    assert "run-fixtures-eval" in reports[0] \
        and "app/harness/supply_chain.py" in reports[0], reports[0]

    doc.write_text("Run `python -m app/harness.supply_chain fixtures --limit 5` "
                   "to refresh it.\n", encoding="utf-8")
    assert undispatched_claims(doc.read_text(encoding="utf-8"), doc.name) == [], (
        "a verb the module really dispatches was reported in a doc the sweep has "
        "no pin for, so the widened surface now reports correct docs")


def test_an_invented_subcommand_is_reported_and_a_real_one_is_not():
    """Clause 1: a verb absent from the dispatch chain is reported; the verbs
    the doc really cites are not.

    Both halves run over text this test writes, so neither can be satisfied by
    the corpus going quiet. `run-fixtures-eval` is the verb
    `architecture/measurement.md:72` asserted before commit `d00f56d0` corrected
    it by prose; `app/harness/supply_chain.py` dispatches `scan`, `deps`,
    `provenance` and `fixtures` and falls through anything else to a usage dump
    and exit 1 (`main`, app/harness/supply_chain.py:1787-1830).
    """
    module = ROOT / "app/harness/supply_chain.py"
    row = ("| `supply-chain` | whether the scan ran | `app/harness/supply_chain.py` "
           "(`fixtures`, `scan --write-baseline`) |\n")
    invented = ("| `supply-chain` | whether the scan ran | `app/harness/supply_chain.py` "
                "(`run-fixtures-eval`) |\n")
    inline = "Run `python -m app.harness.supply_chain fixtures` to measure it.\n"

    known = dispatch_verbs(module)
    assert known == {"scan", "deps", "provenance", "fixtures"}, (
        f"the chain harvested {sorted(known)} — the four verbs this module "
        f"dispatches are those, and anything else came in through a usage "
        f"string's description text rather than its command column")

    real = [(ln, s, v) for ln, s, m, v in command_claims(row)]
    assert real == [(1, "fixtures", "fixtures"), (1, "scan --write-baseline", "scan")], real
    assert undispatched_claims(row) == [], (
        "the verbs the doc really cites were reported: "
        + "; ".join(undispatched_claims(row)))

    claim = command_claims(invented)
    assert claim == [(1, "run-fixtures-eval", module, "run-fixtures-eval")], claim
    assert "run-fixtures-eval" not in known, (
        "the invented verb resolved against the real dispatch chain, so the "
        "report below proves nothing")
    reports = undispatched_claims(invented, "measurement.md")
    assert len(reports) == 1, reports
    assert "run-fixtures-eval" in reports[0] and "app/harness/supply_chain.py" \
        in reports[0], reports[0]

    # The inline form resolves the same chain, and reports the same way.
    assert command_claims(inline) == [(1, inline.split("`")[1], module, "fixtures")]
    assert undispatched_claims(inline) == []
    inline_bad = "Run `python -m app.harness.supply_chain run-fixtures-eval` now.\n"
    assert len(undispatched_claims(inline_bad)) == 1, undispatched_claims(inline_bad)
    assert undispatched_claims(
        "Run `app/harness/supply_chain.py` to measure it.\n") == [], (
        "a module cited with no verb was read as a command claim")


def test_a_forwarding_shim_resolves_to_the_module_it_forwards_to():
    """Clause 2: `regression_runner noise` passes through the 16-line shim.

    `scripts/automod/regression_runner.py` is 16 lines and 701 bytes: it imports
    `workers.sources.automod_regression` and calls its `main`. The verb lives at
    `workers/sources/automod_regression.py:2226`
    (`add_argument("command", choices=("run", "pending", "latest", "noise"))`)
    and `:2233` (`if args.command == "noise":`), so a check that read only the
    file the span names would report a correct doc as invented — the exact
    mistake #1792's triage names at `architecture/automod.md:3602`. The control
    below proves the hop is not a free pass.
    """
    shim = ROOT / "scripts/automod/regression_runner.py"
    target = ROOT / "workers/sources/automod_regression.py"
    assert shim.is_file() and target.is_file()
    assert len(shim.read_text(encoding="utf-8").splitlines()) == 16, (
        "the shim grew dispatch of its own, so this node no longer proves the "
        "hop and needs re-scoping")

    span = "python -m scripts.automod.regression_runner noise"
    claims = command_claims(f"Run `{span}` first.\n")
    assert claims == [(1, span, shim, "noise")], claims
    assert "noise" in dispatch_verbs(shim), (
        "`noise` did not resolve through the forwarder, so every doc citing the "
        "shim would be reported as inventing it")
    assert not _chain_of(shim)[0], "the shim dispatches locally now; the hop is unused"
    assert dispatch_verbs(shim) == dispatch_verbs(target), (
        "resolving through the shim produced a different chain than the target's "
        "own, so the verb set is not the one the CLI accepts")

    assert undispatched_claims(f"Run `{span}` first.\n") == [], (
        "the doc line the triage names as correct was reported as invented")

    # The hop is not a free pass: a verb the target does not dispatch is still
    # reported, and reported against the module the doc named.
    bogus = "`python -m scripts.automod.regression_runner regression-runner-bogus`\n"
    reports = undispatched_claims(bogus)
    assert len(reports) == 1, reports
    assert "regression-runner-bogus" in reports[0]
    assert "scripts/automod/regression_runner.py" in reports[0], reports[0]


#: Every spelling of "these are my subcommands" this tree uses, and the verbs
#: each is supposed to yield. A doc may cite a module that dispatches by any of
#: them; a resolver that read only one would report the others as invented,
#: which is the same mistake in the other direction.
_DISPATCH_SOURCES = {
    "add_parser": ('import argparse\n'
                   'sp = ap.add_subparsers()\n'
                   'sp.add_parser("audit")\n'
                   'sp.add_parser("re-audit")\n', {"audit", "re-audit"}),
    "positional-choices": ('ap.add_argument("command", choices=("run", "noise"))\n'
                           'ap.add_argument("--format", choices=("text", "json"))\n',
                           {"run", "noise"}),
    "comparison": ('if command == "scan":\n    pass\n'
                   'elif command != "deps":\n    pass\n', {"scan", "deps"}),
    "membership": ('if cmd in ("grade", "compare"):\n    pass\n',
                   {"grade", "compare"}),
    "match-statement": ('match args.command:\n'
                        '    case "prepare":\n        pass\n'
                        '    case _:\n        pass\n', {"prepare"}),
    # A stdlib-only script with no argparse: the verb is whichever positional of
    # the argument vector it likes, and both `argv` and `sys.argv` spellings occur
    # in this tree (`agent-services/rpc/lloyd_rpc.py:243` is the real one).
    "argv-positional": ('if len(argv) < 2 or argv[0] not in ("call", "map"):\n'
                        '    return 2\n', {"call", "map"}),
    "sys-argv-positional": ('if sys.argv[1] == "board-pass":\n    pass\n'
                            'elif sys.argv[2] in ("flush", "land"):\n    pass\n',
                            {"board-pass", "flush", "land"}),
    # The same subscript shape, compared against a flag: a module whose only
    # argv comparison is `--init` takes no subcommand, so its chain is empty and
    # the module is skipped — not graded against one flag. (`agent-services/
    # services/idle-worker/check-github-releases.py:184` is the real one.)
    "argv-flag-only": ('if len(sys.argv) > 1 and sys.argv[1] == "--init":\n'
                       '    initialize_state()\n', set()),
    # The `-h, --help` line is what argparse itself puts in the command column:
    # a flag standing where a verb would be, and not a subcommand.
    "usage-string": ('USAGE = """usage: thing.py <verb> [flags]\n'
                     '\n'
                     'commands:\n'
                     '  scan [--write-baseline]\n'
                     '  deps\n'
                     '  -h, --help  show this help message and exit\n'
                     '"""\n'
                     'if command not in USAGE:\n    print(USAGE)\n', {"scan", "deps"}),
}


def test_each_dispatch_spelling_yields_its_verbs(tmp_path):
    """The resolver reads the chain however the module spells it, and reads only
    the chain: a flag's `choices` are values, not subcommands, and a `--flag`
    sitting in the usage block's command column is not a verb either.

    Each module here is one the test writes, so a spelling that stopped being
    harvested fails on its own line rather than on a doc three months from now.
    """
    for name, (src, expected) in _DISPATCH_SOURCES.items():
        p = tmp_path / f"{name}.py"
        p.write_text(src, encoding="utf-8")
        verbs, forward = _chain_of(p)
        assert verbs == expected, (
            f"{name}: harvested {sorted(verbs)}, want {sorted(expected)}")
        assert forward is None, f"{name}: a module with verbs was read as a forwarder"
    flag_only = tmp_path / "flag-only.py"
    flag_only.write_text('ap.add_argument("--format", choices=("text", "json"))\n',
                         encoding="utf-8")
    assert _chain_of(flag_only)[0] == set(), (
        "a flag's values were harvested as subcommands, so a doc citing "
        "`--format json` would be graded as if `json` were a verb")


def test_a_module_with_no_dispatch_chain_is_not_graded():
    """The one thing that keeps this check off the back of a library: a module
    that dispatches nothing has no chain to be wrong about, so nothing beside it
    is claimed as a command.

    `app/paths.py` resolves data roots and takes no subcommand at all. A doc may
    bracket a function name beside it — `architecture/authority-surfaces.md:34`
    brackets `check_bash_command` beside `app/harness/safety.py` for exactly this
    reason — and the check that graded those as broken commands would be the
    second tool on this item's list of things that report a doc wrong when it is
    right.
    """
    paths = ROOT / "app/paths.py"
    assert dispatch_verbs(paths) == set(), (
        "app/paths.py has a dispatch chain now, so this node's example needs a "
        "module that genuinely takes no subcommand")
    line = "`app/paths.py` (`data`, `roots`)\n"
    assert [c[3] for c in command_claims(line)] == ["data", "roots"], (
        "the verbs were not even extracted, so the skip below proves nothing")
    assert undispatched_claims(line) == [], undispatched_claims(line)


def test_the_command_extractor_is_what_the_check_depends_on(tmp_path):
    """Clause 3: extraction is proven before its verdicts are trusted, the way
    `test_the_path_extractor_is_what_the_check_depends_on` does for paths.

    The positive half reads the real docs and fails the moment the span grammar
    stops matching what they actually contain, or a file moves out from under a
    claim; the negative half runs over text this test writes, so it cannot be
    satisfied by the corpus going quiet.
    """
    def claims_of(path):
        text = path.read_text(encoding="utf-8", errors="replace")
        return {(path.name, ln, v) for ln, s, m, v in command_claims(text)
                if dispatch_verbs(m)}

    graded = set().union(*(claims_of(ARCH / slug) for slug in NEW_DOCS))
    assert graded, ("the command extractor found no dispatchable command in the "
                    "four graded docs, so the check over them is vacuous — the "
                    "span grammar or the module spellings went stale")
    corpus = set().union(*(claims_of(p) for p in sorted(ARCH.glob("*.md"))))
    assert graded <= corpus, (
        "the graded docs' claims vanished inside a corpus-wide run of the same "
        "extractor, which means line numbers shifted under them")
    assert ("measurement.md", 73, "fixtures") in corpus, corpus

    tmp = tmp_path / "doc.md"
    tmp.write_text("no commands here, just `app/paths.py` and `--dry-run`\n",
                   encoding="utf-8")
    assert claims_of(tmp) == set(), (
        "the extractor reported a command in a file with none, so a non-empty "
        "aggregate would not have caught it going blind")

    tmp.write_text(
        "Inline: `python -m app.harness.supply_chain run-fixtures-eval`.\n"
        "Listed: `app/harness/supply_chain.py` (`run-fixtures-eval`).\n",
        encoding="utf-8")
    found = command_claims(tmp.read_text(encoding="utf-8"))
    assert [c[3] for c in found] == ["run-fixtures-eval", "run-fixtures-eval"], found
    assert all(c[2] == ROOT / "app/harness/supply_chain.py" for c in found), found
    assert all("run-fixtures-eval" not in dispatch_verbs(c[2]) for c in found)


def test_prose_and_fragment_flags_are_never_read_as_commands():
    """Clause 4: the non-commands are not claimed, and the graded docs pass
    unchanged.

    `keep/raise/revert` is a decision; `---` and `^---$` are separators and
    regexes; `--apply`, `--user`, `--dry-run` are flags cited out of band;
    `--hf-overrides` and `--limit-mm-per-prompt {"image": 20}` carry JSON
    values; `python3` is an interpreter, `npx vite build …` is not a module of
    this tree. All of these are spans in the corpus — the triage counted 215
    command-shaped ones across the 34 top-level docs — and none may reach the
    report.
    """
    not_commands = [
        "keep/raise/revert decisions per job class",
        "---",
        "^---$",
        "|---|---|---|",
        "--apply",
        "--user",
        "--dry-run",
        "--parallel 1",
        "--hf-overrides",
        '--limit-mm-per-prompt {"image": 20}',
        "python3",
        "npx vite build -c vite.chrome.config.ts --watch",
        "--help",
        "--arms",
        "paired(rows, base=\"summary_legacy\")",
        "kickoff = false",
        "POST /api/sessions/create",
        "server.py's own `except Exception` is a bare",
        "app/harness/safety.py",
        "app/paths.py:16",
        "eval/run_compaction_recall_eval.py --arms none",
    ]
    for span in not_commands:
        assert command_claims(f"x `{span}` y\n") == [], span
        assert command_claims(f"| a | `app/paths.py` | `{span}` |\n") == [], span

    # Four lines, each isolating one rule of the extractor. Break a rule and
    # the line that needs it goes red; that is the only reason they are here.
    #
    # A snake_case span in a module's own bracket is a symbol, not a verb, and
    # a span that is not a verb ends the list — so the `scan` behind it is not
    # read either. The corpus does this for real:
    # `architecture/infrastructure.md:343` brackets `check_deployed_copies`
    # beside `scripts/service_health_check.py`, and
    # `architecture/authority-surfaces.md:34` brackets `check_bash_command`.
    symbol = "`app/harness/supply_chain.py` (`check_deployed_copies`, `scan`)\n"
    assert command_claims(symbol) == [], command_claims(symbol)
    assert undispatched_claims(symbol) == [], undispatched_claims(symbol)

    # A bracket that does not open on the module is a parenthetical, not the
    # module's list of commands.
    elsewhere = "`app/harness/supply_chain.py` runs the scan (`scan-baseline`)\n"
    assert command_claims(elsewhere) == [], command_claims(elsewhere)

    # A verb-shaped word with ordinary prose behind it is prose that began on
    # the wrong foot, not `verb --flag value`.
    chatty = "`app/harness/supply_chain.py` (`scan-baseline the tree`)\n"
    assert command_claims(chatty) == [], command_claims(chatty)

    # A span does not go looking for a module; the module is the token the verb
    # follows, or every sentence naming a file would claim a subcommand.
    looked_up = "`see app/harness/supply_chain.py scan-baseline for the arm`\n"
    assert command_claims(looked_up) == [], command_claims(looked_up)

    # And the four graded docs, unchanged.
    for slug in NEW_DOCS:
        assert undispatched_claims(_text(slug), slug) == [], slug


# ── #1965: the egress posture's owner on guard-coverage.md is a live item ─────

def _guard_coverage_lines() -> list[str]:
    return (ARCH / "guard-coverage.md").read_text(encoding="utf-8").splitlines()


def _threat_model_row(row_id: str) -> str:
    """The `threat-model.md` table row whose first column is exactly `row_id` —
    located by id, not by line number, so the row cannot be renumbered out of
    this node's reach."""
    rows = [ln for ln in _text("threat-model.md").splitlines()
            if ln.startswith(f"| {row_id} |")]
    assert len(rows) == 1, f"{row_id} is not exactly one row of threat-model.md: {rows}"
    return rows[0]


def _egress_enforce() -> bool:
    """The shipped egress posture, read from the operand the docs describe: this
    tree's `config.yaml`, key `harness.egress_policy.enforce`.

    `agent_mcp/egress.py:224` arms the deny branch with
    `_env_flag("LLOYD_EGRESS_ENFORCE", _config_flag("enforce"))`. The three graded
    cells all state the *shipped* posture — what a fresh boot does with no
    process-specific override — so the config half is the operand, and the env
    half is deliberately not read here.
    """
    import yaml

    policy = ((yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
               or {}).get("harness") or {}).get("egress_policy") or {}
    enforce = policy.get("enforce")
    assert isinstance(enforce, bool), (
        f"harness.egress_policy.enforce is {enforce!r} in config.yaml, not a "
        "boolean: the graded cells state one of exactly two postures, and a value "
        "`_config_flag` refuses to arm on is neither of them")
    return enforce


#: How each graded cell has to read, per posture. The arm is looked up by the
#: parsed config value, never spelled out at the call site, so a landing that
#: armed the flag would have to reword all three cells and this file would tell it
#: which arm it was now grading (#2581: the §3 row said the key was one "no
#: `config.yaml` sets" a week after #2123 seeded `enforce: false` at
#: `config.yaml:712`, and every assertion in this node stayed green because none
#: of them opened `config.yaml`).
EGRESS_POSTURE_WORDING: dict[bool, dict[str, tuple[str, ...]]] = {
    False: {
        "guard-coverage egress row": ("is set `false`", "#2123"),
        "threat-model B8": ("records rather than refuses", "is set `false`"),
        "threat-model T-19": ("the measurement, not the gate", "false here"),
    },
    True: {
        "guard-coverage egress row": ("is set `true`", "#2123"),
        "threat-model B8": ("refuses rather than records", "is set `true`"),
        "threat-model T-19": ("the gate, not the measurement", "true here"),
    },
}

#: Wording no posture makes true, and both of these were in the corpus. The
#: first is the clause #2581 was filed to kill; the second is the shape a
#: well-meaning reword of it takes.
EGRESS_POSTURE_NEVER = ("no `config.yaml` sets", "not set in `config.yaml`")

#: Marks that are true of both arms, so they are never evidence *against* one.
#: #2123 seeded `harness.egress_policy` whichever way the flag is later set, so a
#: cell naming it stays correct after a landing arms the key — only the words
#: about the value discriminate, and treating a history citation as posture would
#: make the armed arm fail a cell that is merely more informative than it asks.
POSTURE_NEUTRAL_MARKS = {"#2123"}

#: Each cell's unarmed wording and its armed reading, paired. `_opposite_posture`
#: applies them in the direction the live value demands, so what the control
#: below checks is the row a landing that armed `enforce` would have to ship —
#: written here rather than smuggled into the doc.
_POSTURE_SWAPS = (
    ("is set `false`", "is set `true`"),
    ("records rather than refuses", "refuses rather than records"),
    ("the measurement, not the gate", "the gate, not the measurement"),
    ("false here", "true here"),
)


def _opposite_posture(text: str) -> str:
    """`text` rewritten to state the posture the live config does NOT set."""
    armed = _egress_enforce()
    for unarmed_wording, armed_wording in _POSTURE_SWAPS:
        text = text.replace(unarmed_wording if not armed else armed_wording,
                            armed_wording if not armed else unarmed_wording)
    return text


def _egress_posture_problems(cells: dict[str, str],
                            enforce: bool | None = None) -> list[str]:
    """Every way `cells` mis-states the posture. Empty means every cell reads for
    the arm under test and none carries the other arm's wording.

    `enforce` is the controls' only handle and is otherwise the live parsed
    value: passing it is how a control shows the verdict moves with the operand
    while the doc bytes do not.
    """
    arm = _egress_enforce() if enforce is None else enforce
    problems: list[str] = []
    for label, cell in cells.items():
        flat = " ".join(cell.split())
        for never in EGRESS_POSTURE_NEVER:
            if never in flat:
                problems.append(f"{label}: states {never!r}, true of neither posture")
        for mark in EGRESS_POSTURE_WORDING[arm][label]:
            if mark not in flat:
                problems.append(f"{label}: enforce={arm} requires {mark!r}")
        for mark in EGRESS_POSTURE_WORDING[not arm][label]:
            if mark in POSTURE_NEUTRAL_MARKS:
                continue
            if mark in flat:
                problems.append(f"{label}: carries {mark!r}, the wording of "
                                f"enforce={not arm}")
    return problems


def test_guard_coverage_cites_the_live_owner_of_the_egress_posture():
    """#1960 closed; a closed item is not an owner. The two ownership citations
    name #1965, the §3 row says where the posture is published, and the page's
    changelog sentence that records #1960 being *filed* is history and stays.

    #2581 added the edge this node never had. The posture the three graded cells
    state — `guard-coverage.md`'s §3 egress row, `threat-model.md`'s B8 and T-19 —
    is now graded against the parsed value of `harness.egress_policy.enforce` in
    `config.yaml`, the operand `enforce_on()` reads, rather than against a literal
    in this file. Before that the row could explain the unarmed deny branch as "a
    key **no `config.yaml` sets**" while `config.yaml:712` had said
    `enforce: false` since #2123 seeded it on 2026-10-04, and the whole node
    stayed green: a guard reading its own missing input."""
    lines = _guard_coverage_lines()
    row = [ln for ln in lines if ln.startswith("| `agent_mcp/egress.py` |")]
    assert len(row) == 1, row
    assert "#1965" in row[0] and "#1960" not in row[0], row[0]
    for needle in ("egress.network_report()", "policy.enforce", "GET /api/dashboard",
                   "network.policy", "enforcing", "recording only"):
        assert needle in row[0], f"the egress row no longer names {needle!r}"

    unarmed = [ln for ln in lines if "destination table (unarmed" in ln]
    assert len(unarmed) == 1 and "#1965" in unarmed[0] and "#1960" not in unarmed[0]

    still_1960 = [ln for ln in lines if "#1960" in ln]
    assert len(still_1960) == 1 and "Filed #1959, #1960" in still_1960[0], still_1960

    cells = {
        "guard-coverage egress row": row[0],
        "threat-model B8": _threat_model_row("B8"),
        "threat-model T-19": _threat_model_row("T-19"),
    }
    enforce = _egress_enforce()
    problems = _egress_posture_problems(cells)
    assert problems == [], (
        f"harness.egress_policy.enforce parses to {enforce} in config.yaml, and the "
        f"graded cells do not state that posture: {problems}")

    # Clause 1's own scope, widened to the corpus the sweep grades: neither of the
    # two wordings that are false for every arm survives anywhere in
    # `architecture/`. The count beside it is the vacuity guard this file uses
    # everywhere — a glob that found no corpus would report a clean sweep of
    # nothing, which is the same blind spot #2581 is about.
    docs = sorted(p.name for p in ARCH.glob("*.md"))
    assert len(docs) == ARCH_DOC_SURFACE, (
        f"the sweep read {len(docs)} top-level architecture docs, want "
        f"{ARCH_DOC_SURFACE} — see the sweep node for why the count is the guard")
    offenders = [(name, never) for name in docs for never in EGRESS_POSTURE_NEVER
                 if never in " ".join((ARCH / name).read_text(encoding="utf-8").split())]
    assert offenders == [], (
        f"these docs state the posture in words no arm of config.yaml makes true: "
        f"{offenders}")

    # Edge onto the operand, in one direction: these three cells, byte for byte
    # unchanged, have to fail the moment the config value flips. An assertion
    # that only ever compared doc text to doc text would pass this control's
    # subject for either value, which is exactly how the false clause survived.
    flipped = _egress_posture_problems(cells, not enforce)
    assert flipped != [], (
        f"the same cells pass for enforce={not enforce} as well, so the assertion "
        "above grades wording and not the config value")

    # And in the other direction, in this file's existing counterfactual style:
    # text this file writes, worded for the opposite posture, fails the predicate
    # that the live value selects. Each cell has to actually change, or the swap
    # table stopped describing how these cells are worded.
    for label, cell in cells.items():
        opposite = _opposite_posture(cell)
        assert opposite != cell, (
            f"{label}: the swap table rewrites nothing here, so this control could "
            "not tell the two postures apart")
        assert _egress_posture_problems({label: opposite}) != [], (
            f"{label} worded for the opposite posture still passes, so the arm is "
            "not being selected by the config value")

    # The regression itself: put #2581's pre-fix clause back into the row and the
    # posture check has to refuse it, because the key is set, to `false`, at
    # `config.yaml:712` — a reviewed decision whose comment closes "Arming
    # `enforce` is a separate decision", not a default a reader could flip.
    prefix = row[0].replace("is set `false`", "a key **no `config.yaml` sets**", 1)
    assert prefix != row[0], (
        "the §3 row no longer says the key `is set `false``, so there is nothing "
        "here to put the pre-#2581 clause back into")
    assert _egress_posture_problems({"guard-coverage egress row": prefix}) != [], (
        "'a key **no `config.yaml` sets**' passes as a posture, which is the false "
        "claim #2581 was filed to kill")

    from agent_mcp import egress
    import inspect
    assert '"enforce": enforce_on()' in inspect.getsource(egress.network_report)


# ── #4293: the Bash recorder's posture is a config value, and the docs must read it ──

#: Wording no arm of `bash_record` makes true once the recorder is armed. The first two
#: are exactly what the three graded cells said before #4293 armed the key; the second
#: two are the same claim without the backticks, which is how a reword keeps the lie.
BASH_RECORD_NEVER = ("ships `false`", "shipped `false`", "ships false", "shipped false")

#: What each graded cell has to contain while the recorder is armed. Marked by parsed
#: config value rather than spelled at the call site, so a landing that flips the flag
#: back is told by this file which arm it is now grading (#2581's lesson, applied to the
#: third egress switch: the `enforce` node above reads `config.yaml`, and before it did
#: not, a row explained an unarmed branch as a key "no `config.yaml` sets").
BASH_RECORD_ARMED_MARKS: dict[str, tuple[str, ...]] = {
    "config.yaml comment": ("It is ARMED", "#4293"),
    "harness.md switch list": ("ARMED for the #4293 observation week",),
    "guard-coverage egress row": ("armed for the #4293 observation week",),
}


def _bash_record_armed() -> bool:
    """`harness.egress_policy.bash_record` as parsed out of THIS tree's `config.yaml`.

    The operand is the file, not a literal in this file: `agent_mcp/egress.py` arms the
    recorder with `_env_flag("LLOYD_EGRESS_BASH_RECORD", _config_flag("bash_record"))`,
    so the shipped posture the three cells state IS this key's parsed value (the env half
    is a per-process override and is deliberately not read here, exactly as the `enforce`
    node above leaves `LLOYD_EGRESS_ENFORCE` alone).
    """
    import yaml

    policy = ((yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
               or {}).get("harness") or {}).get("egress_policy") or {}
    armed = policy.get("bash_record")
    assert isinstance(armed, bool), (
        f"harness.egress_policy.bash_record is {armed!r} in config.yaml, not a boolean: "
        "the graded cells state one of exactly two postures, and `_config_flag` refuses "
        "to arm on a quoted string (#1965)")
    return armed


def _bash_record_cells() -> dict[str, str]:
    """The three cells that state the posture, each located by its own text.

    None is found by line number, so a reflow or a renumbering cannot quietly narrow what
    this node grades — the same reason the `enforce` node looks its row up by its
    leading pipe-and-module-name rather than by a line number.
    """
    cfg = (ROOT / "config.yaml").read_text(encoding="utf-8").splitlines()
    key = [i for i, ln in enumerate(cfg) if ln.strip().startswith("bash_record:")]
    assert len(key) == 1, f"bash_record is set {len(key)} times in config.yaml: {key}"
    start = key[0]
    while start and cfg[start - 1].lstrip().startswith("#"):
        start -= 1
    comment = " ".join(ln.strip().lstrip("#").strip() for ln in cfg[start:key[0]])
    assert comment, "the key has no comment block above it to state its posture"

    harness = (ARCH / "harness.md").read_text(encoding="utf-8").split("\n\n")
    named = [p for p in harness if "`egress_policy.bash_record`" in p]
    assert len(named) == 1, (
        f"`egress_policy.bash_record` is stated by {len(named)} paragraphs of "
        f"harness.md, want exactly 1: {[p[:60] for p in named]}")

    row = [ln for ln in _guard_coverage_lines()
           if ln.startswith("| `agent_mcp/egress.py` |")]
    assert len(row) == 1, row
    return {"config.yaml comment": comment,
            "harness.md switch list": named[0],
            "guard-coverage egress row": row[0]}


def _bash_record_problems(cells: dict[str, str],
                          armed: bool | None = None) -> list[str]:
    """Every way `cells` mis-states the recorder's posture. Empty means each cell reads
    for the arm under test and none still says the arm ships disarmed.

    `armed` is the controls' only handle; otherwise it is the live parsed value. Passing
    it is how a control shows the verdict moves with the operand while the doc bytes do
    not move at all.
    """
    arm = _bash_record_armed() if armed is None else armed
    problems: list[str] = []
    for label, cell in cells.items():
        flat = " ".join(cell.split())
        if arm:
            for never in BASH_RECORD_NEVER:
                if never in flat:
                    problems.append(f"{label}: states {never!r} while "
                                    "bash_record is true in config.yaml")
            for mark in BASH_RECORD_ARMED_MARKS[label]:
                if mark not in flat:
                    problems.append(f"{label}: bash_record=True requires {mark!r}")
        else:
            for mark in BASH_RECORD_ARMED_MARKS[label]:
                if mark in flat:
                    problems.append(f"{label}: carries {mark!r}, the wording of an "
                                    "armed recorder, while bash_record is false")
    return problems


def test_the_bash_record_docs_state_the_posture_config_yaml_actually_sets():
    """#4293 armed the Bash recorder; these three cells said it ships `false`.

    None of them was pinned before this node: the drift was silent, which is the failure
    shape this file exists to close. The posture now travels with the parsed value of
    `harness.egress_policy.bash_record` — the operand `bash_record_on()` reads — and a
    tree that keeps the armed key beside "ships false" prose, or the disarmed key beside
    "ARMED for the #4293 observation week" prose, fails here.

    The three sites: `config.yaml`'s own comment block above the key,
    `architecture/harness.md`'s four-off-switches paragraph, and
    `architecture/guard-coverage.md`'s `agent_mcp/egress.py` row. The clause's other half —
    that `enforce` remains off by decision — is graded by the `enforce` node above against
    its own operand, so this node does not duplicate it; what it does require is that
    arming the recorder did not quietly reword the gate's posture.
    """
    cells = _bash_record_cells()
    armed = _bash_record_armed()
    problems = _bash_record_problems(cells)
    assert problems == [], (
        f"harness.egress_policy.bash_record parses to {armed} in config.yaml, and the "
        f"graded cells do not state that posture: {problems}")

    # The clause's own demand, in the armed direction: a cell that reverts to the
    # pre-#4293 sentence has to be refused while the key is true. Written into the cell
    # by this node, byte for byte as the corpus said it, not paraphrased.
    if armed:
        stale = {label: cell + " It ships `false` and stays false until a week of real "
                               "traffic has been read." for label, cell in cells.items()}
        assert _bash_record_problems(stale) != [], (
            "a cell that still says the recorder ships false passes while the key is "
            "true, which is the drift this node was added to refuse")

    # Edge onto the operand: the same bytes, unchanged, must fail for the other arm. An
    # assertion that only compared doc text to doc text would pass for either value.
    flipped = _bash_record_problems(cells, not armed)
    assert flipped != [], (
        f"these cells pass for bash_record={not armed} as well, so the assertion above "
        "grades wording and not the config value")


# ── #2024: the file-gated safety-state table names real edges and real events ─

def test_guard_coverage_tabulates_every_file_gated_flag_with_both_edges():
    """One row per flag, and each event the row names is the constant the code
    appends — so a renamed event or a dropped row fails here, not in a reader."""
    import sys

    from scripts.automod import state as S
    sys.path.insert(0, str(ROOT / "agent-services" / "guardian"))
    import gstate

    text = (ARCH / "guard-coverage.md").read_text(encoding="utf-8")
    start = text.index("## File-gated safety state")
    section = text[start:text.index("\n## ", start + 1)]
    rows = {ln.split("|")[1].strip().strip("`"): ln
            for ln in section.splitlines()
            if ln.startswith("| `")}
    assert set(rows) == {"BROKEN", "pause", "promotions-halted",
                         "rollback_request.json"}, sorted(rows)
    for flag, path in (("BROKEN", S.BROKEN_PATH), ("pause", S.PAUSE_PATH),
                       ("promotions-halted", S.HALTED_PATH),
                       ("rollback_request.json", S.ROLLBACK_REQUEST_PATH)):
        assert path.name == flag, f"{flag} is not the file the code gates on"
        assert len([c for c in rows[flag].split("|") if c.strip()]) == 4, (
            f"the {flag} row lost a column (readers, create edge, remove edge)")

    expected = {
        "BROKEN": (gstate.BROKEN_SET_EVENT, S.BROKEN_CLEAR_EVENT),
        "pause": (S.PAUSE_SET_EVENT, S.PAUSE_CLEAR_EVENT),
        "promotions-halted": (S.HALT_SET_EVENT, S.HALT_CLEAR_EVENT),
        "rollback_request.json": ("rollback_requested", S.ROLLBACK_CLEAR_EVENT),
    }
    for flag, (created, removed) in expected.items():
        cells = [c for c in rows[flag].split("|") if c.strip()]
        assert f"`{created}`" in cells[2], f"{flag}: create edge names no {created}"
        assert f"`{removed}`" in cells[3], f"{flag}: remove edge names no {removed}"
    assert "rollback_requested" in Path(S.__file__).read_text(encoding="utf-8")


# ── #1963: the guard-by-path section points at the derivation, and agrees ────

def test_guard_coverage_names_the_matrix_script_and_states_what_it_prints():
    """The page links the derived set from the section a person reads, beside
    the one-gate citation — and the facts it quotes from the script's output are
    re-derived here, so the paragraph cannot outlive the tree."""
    from app.harness import guard_arm_matrix as G

    text = (ARCH / "guard-coverage.md").read_text(encoding="utf-8")
    start = text.index("## The guards, and where each one is wired")
    section = text[start:text.index("\n## ", start + 1)]
    assert "python scripts/maintenance/guard_arm_matrix.py" in section
    assert (ROOT / "scripts" / "maintenance" / "guard_arm_matrix.py").is_file()
    assert "def stale_gate_arm_points" in section, "the one-gate citation stays"
    assert section.index("def stale_gate_arm_points") < section.index(
        "scripts/maintenance/guard_arm_matrix.py")
    for guard in G.GUARDS:
        assert f"`{guard}`" in section, f"the section does not name {guard}"

    matrix = G.guard_arm_matrix(ROOT)
    assert all(matrix["app/routers/turn_options.py"].values())
    # Since #4129 both dispatch paths arm the floor, so each row reads the same
    # three guards deep as the worker builder's: the floor, the grant gate, and the
    # payload gate the floor's body arms. Only the reviewer is missing, because none
    # of the three reaches a turn with no person reading it.
    for rel in ("app/autonomy.py", "workers/sources/_common.py"):
        assert matrix[rel] == {"safety": True, "policy": True,
                               "outbound_content": True, "action_review": False}, (
            f"{rel} no longer arms what the page says it arms: {matrix[rel]}")
    assert matrix["agent_mcp/builtin_task.py"]["action_review"] is False


# --------------------------------------------------------------------------- #
# guard-coverage.md §4.5: the resolver-miss count is derived, not grep lines (#2022)
# --------------------------------------------------------------------------- #

def _guard_coverage_resolver_passage() -> tuple[str, list[str]]:
    """§4's fifth exclusion — prose, and the commands of the block that closes it."""
    section = _section(_text("guard-coverage.md"), "4. `_injection_probe`'s own exclusions")
    start = section.index("5. **Background sessions only.**")
    fence = section.index("```\n", start)
    end = section.index("```", fence + 4)
    cmds = [l for l in section[fence + 4:end].splitlines() if l.strip()]
    return " ".join(section[start:fence].split()), cmds


def _run(cmd: str) -> list[str]:
    out = subprocess.run(cmd, shell=True, cwd=ROOT, capture_output=True, text=True)
    return out.stdout.strip().splitlines()


def test_the_resolver_miss_count_is_three_and_names_each_guard():
    """#2022 clause 1. "The other four" was the line count of one grep over
    `agent_mcp/main.py`: one of those lines is the probe the sentence contrasts
    with, one is the denial journal, and install provenance is not among them."""
    prose, _ = _guard_coverage_resolver_passage()
    assert "other four" not in _text("guard-coverage.md")
    assert "Three other guards" in prose
    for name in ("**desktop**", "**service control**", "**install provenance**",
                 "agent_mcp/main.py", "app/harness/service_control.py",
                 "app/harness/supply_chain.py"):
        assert name in prose, f"§4.5 does not name {name}"


def test_the_resolver_miss_block_derives_the_three_from_the_tree():
    """#2022 clause 2: the block names `app/harness/safety.py` and running it prints
    the fan-out to the two helpers; `classify_session(` is called from exactly the
    three guards' files. Every command in the block must hit."""
    _, cmds = _guard_coverage_resolver_passage()
    for cmd in cmds:
        assert cmd.startswith("git grep -n "), cmd
        assert _run(cmd), f"a proving command prints nothing: {cmd}"
    fan_out = next(c for c in cmds if "app/harness/safety.py" in c)
    lines = _run(fan_out)
    # Names, never a count. The block's grep matches `parent_of=parent_of`, so a
    # sixth session-scoped lane lands on it too (#2604 added one), and a literal
    # line count fails on a change that left the guards the doc describes exactly
    # as they were. What §4.5 claims is *which* guards `check_bash_command` feeds
    # the resolver, so the three names are what is pinned — and each has to appear
    # on a printed line, which is the one property a count was standing in for.
    for guard in ("check_service_control(", "check_install_provenance(",
                  "check_live_git_writes("):
        assert any(guard in l for l in lines), (guard, lines)

    callers = next(c for c in cmds if "classify_session(" in c)
    calls = [l for l in _run(callers)
             if "def classify_session" not in l and "return classify_session(parent" not in l]
    assert sorted(l.split(":")[0] for l in calls) == [
        "agent_mcp/main.py", "app/harness/service_control.py",
        "app/harness/supply_chain.py"], calls


def test_the_passage_says_what_each_resolver_consumer_does_on_a_miss():
    """#2022 clauses 3 and 4: the probe keeps False, the journal is bookkeeping and
    never asks the resolver about a `task:` id, and the logging claim is bounded to
    the guards `classify_session` feeds — `_record_miss` has no other caller, so
    the probe's own miss is silent."""
    prose, cmds = _guard_coverage_resolver_passage()
    assert "keeps `False`" in prose and "one shadow row lost" in prose
    assert "bookkeeping" in prose and "never a guard" in prose
    assert "Every miss logs" not in prose
    assert "`classify_session`-fed guards" in prose and "**silent**" in prose

    order = _run(next(c for c in cmds if "denial_journal.py" in c))
    early = next(i for i, l in enumerate(order) if 'startswith("task:")' in l)
    asks = next(i for i, l in enumerate(order) if "is_background_session(" in l)
    assert early < asks, order

    misses = _run(next(c for c in cmds if "_record_miss(" in c))
    assert misses and all(l.startswith("app/harness/service_control.py:") for l in misses)
    src = (ROOT / "app/harness/service_control.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    owners = {fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
              for n in ast.walk(fn)
              if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_record_miss"}
    assert owners == {"classify_session"}, owners
    # The one caller outside `classify_session` is the read-only sandbox (#2025),
    # which logs its own miss; the probe still has none.
    elsewhere = subprocess.run(["git", "grep", "-l", "_record_miss(", "--", "agent_mcp"],
                               cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert elsewhere == ["agent_mcp/_tool_sandbox.py"], elsewhere


#: One dated full re-run, as the page writes them: `Re-run in full on <date> at
#: `<sha>``. The dated form is what separates a re-run that counted what it ran from
#: the earlier prose stamps, which named a sha mid-sentence and said "all blocks still
#: hit" with no denominator to age.
_STAMP = re.compile(r"Re-run in full on (\d{4}-\d{2}-\d{2}) at `([0-9a-f]{8})`")

#: One fenced block. One definition, shared by the count the stamp's denominator is
#: checked against and the pairs the content check compares, so the two cannot be
#: measuring different things and calling it agreement.
_FENCE = re.compile(r"^```\n.*?^```$", re.S | re.M)


def _fenced_blocks(text: str) -> list[str]:
    blocks = _FENCE.findall(text)
    assert blocks, "no fenced block extracted — the pattern matched nothing at all"
    return blocks


def _fenced_blocks_at(rev: str) -> list[str]:
    """The page's fenced blocks as of one revision, via `git show` rather than the
    working tree: the whole question a stamp answers is what the tree at the sha it
    names contained, and the working tree is the thing being vouched for."""
    out = subprocess.run(["git", "-C", str(ROOT), "show",
                          f"{rev}:architecture/guard-coverage.md"],
                         capture_output=True, text=True)
    assert out.returncode == 0, (
        f"`git show {rev}:architecture/guard-coverage.md` exited {out.returncode} — a "
        f"stamp has to name a commit this repo can resolve")
    return _fenced_blocks(out.stdout)


def _differing_blocks(a: list[str], b: list[str]) -> list[int]:
    """1-based indices of the blocks that are not byte-identical. A page that grew or
    lost a block differs here too, which is the same drift a stamp hides."""
    if a == b:
        return []
    return [i + 1 for i in range(max(len(a), len(b)))
            if (a[i] if i < len(a) else None) != (b[i] if i < len(b) else None)]


def _newest_stamp(stamp: str) -> tuple[str, str, str]:
    """The LAST dated re-run in a stamp paragraph, as `(date, sha, text from there on)`.

    #2391 clause 3, and the reason is the page's own shape: the stamps are a log, older
    lines stay as history, so the FIRST match is always the stalest sha on the page and
    grading it is how a re-run from 2026-10-06 kept passing a page whose commands had
    been rewritten twice since. The paragraph is wrap-normalised because a reflow is not
    a change of claim, and the tail comes back too so the denominator is read from the
    stamp that is being graded rather than from whichever `**N fenced blocks**` appears
    first.
    """
    norm = " ".join(stamp.split())
    found = list(_STAMP.finditer(norm))
    assert found, "the stamp paragraph carries no `Re-run in full on <date> at <sha>` line"
    date, sha = found[-1].group(1), found[-1].group(2)
    return date, sha, norm[found[-1].start():]


def _stamp_denominator(stamp: str) -> int:
    """The block denominator a stamp's own prose states. A re-run that counts
    nothing cannot age, so #2301 requires the number be written down."""
    m = re.search(r"\*\*(\d+) fenced blocks\*\*", " ".join(stamp.split()))
    assert m, "the stamp states no block denominator"
    return int(m.group(1))


def test_the_stamp_line_names_an_existing_commit_and_what_the_old_one_vouched_for():
    """#2391 clause 1, holding #2022 clause 5 and #2301 clauses 1 and 2 inside it: the
    page's newest dated re-run line names a commit that exists in this repo, states the
    denominator it counted — `**20 fenced blocks**`, the blocks the page actually carries,
    not the open-ended `>= 18` that let a page grow past its own stamp — and says plainly
    that the `ed1cecfd` line above it vouched for two commands the page no longer prints,
    naming both.

    A date alone is not a finding. The reason #2301's stamp misleads is specific — the
    matrix block ran on the system `python`, which has no `httpx`, and §4's family count
    grepped the tuple shape `FAMILIES` had before #1959 — and both were repaired in the
    commit that wrote the stamp, so the sha it names describes commands nobody runs any
    more. A reader who is not told that repeats the mistake on the next re-run.
    """
    text = _text("guard-coverage.md")
    how = _section(text, "How to read this page")
    assert "`219e1314` (2026-10-01)" in how and "all 18 blocks still hit" in how
    assert subprocess.run(["git", "cat-file", "-e", "219e1314^{commit}"], cwd=ROOT).returncode == 0
    blocks = _fenced_blocks(text)
    assert len(blocks) == 20, f"the page carries {len(blocks)} fenced blocks"

    date, stamped, newest = _newest_stamp(how)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", date), f"{date} is not a dated re-run line"
    assert subprocess.run(["git", "cat-file", "-e", f"{stamped}^{{commit}}"],
                          cwd=ROOT).returncode == 0, f"{stamped} is not a commit here"
    assert _stamp_denominator(newest) == len(blocks) == 20, (
        "the stamp counted a different number of blocks than the page carries")

    assert "vouched for two commands this page no longer carries" in newest, (
        "the stamp does not say plainly that the `ed1cecfd` line above it vouched for "
        "commands the page does not print")
    assert "system `python`" in newest and "family count" in newest, (
        "the stamp names neither of the two commands it says were repaired under the old "
        "stamp: the matrix's interpreter line and §4's family count")


def test_the_stamp_extractor_grades_the_last_re_run_line_and_not_ed1cecfd():
    """#2391 clause 3: with the superseded stamp still on the page, the sha extracted is
    the newest one.

    The paragraph carries `ed1cecfd` first and this round's stamp second, deliberately:
    #2301's line is history worth keeping, and the defect being closed is that a
    `re.search` over that paragraph returns the FIRST match, which since #2391 is always
    the stalest sha on the page. Grading that stale sha is how a re-run dated 2026-10-06
    kept passing a page whose commands had been rewritten twice since.

    The date order is pinned beside the extractor because the two are one claim: "the
    last line" answers "the newest re-run" only while stamps are appended in date order,
    and an editor who pasted an older re-run underneath a newer one would move the graded
    sha back onto a tree whose blocks no longer match — the same defect, arriving by a
    route no node had re-measured. `sorted` over ISO dates is the comparison.
    """
    text = _text("guard-coverage.md")
    how = _section(text, "How to read this page")
    dated = _STAMP.findall(" ".join(how.split()))  # wrap-insensitive on purpose
    assert len(dated) >= 2, (
        f"{len(dated)} dated re-run line(s) on the page; with one, a last-match extractor "
        f"could not be told apart from a first-match one")
    assert ("2026-10-06", "ed1cecfd") in dated, (
        "the #2301 stamp line is gone from the page, so this node can no longer show the "
        "extractor passing the stale sha by")
    dates = [d for d, _ in dated]
    assert dates == sorted(dates), (
        f"the page's stamps run {dates}, so its LAST match is not its newest re-run and "
        f"the sha being graded is an older tree's")

    date, stamped, newest = _newest_stamp(how)
    assert stamped != "ed1cecfd", (
        "the graded sha is the 2026-10-06 stamp, so the extractor is reading the first "
        "match again and the newest re-run on the page goes ungraded")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", date), f"{date} is not a dated re-run line"

    # The denominator is read from the stamp being graded, not from whichever
    # `**N fenced blocks**` sits earliest on the page.
    two = ("Re-run in full on 2026-10-06 at `ed1cecfd` (#2301) older prose. "
           "Re-run in full on 2026-11-02 at `deadbeef` (#9999): **21 fenced blocks**.")
    assert _newest_stamp(two)[1] == "deadbeef", "the extractor is not reading the last line"
    assert _stamp_denominator(_newest_stamp(two)[2]) == 21, (
        "the denominator was read from the older stamp, so a growing page would keep "
        "its stale count green")
    assert _stamp_denominator("re-run at `abc12345`: **7 fenced blocks**") == 7


def test_the_stamped_tree_s_fenced_blocks_are_the_page_s_and_ed1cecfd_s_are_not():
    """#2391 clause 2: the stamped tree's fenced blocks are byte-identical to the page's,
    all 20 pairs, which is what lets the stamp be said to have vouched for the commands
    this page prints.

    This is also the check that keeps this item honest about its own diff: #2391 adds a
    prose paragraph and may not touch a block, because editing a block would make the sha
    it stamps a tree that does not contain that text. The 2026-10-06 stamp is the rejecting
    case and it is on the page to be read: two of `ed1cecfd`'s blocks are not the page's
    (the matrix's `.venvs/lloyd/bin/python` interpreter line, §4's dict-shaped family
    count), so at the sha that stamp vouches for, two of the commands presented here do
    not exist.
    """
    text = _text("guard-coverage.md")
    how = _section(text, "How to read this page")
    _, stamped, _ = _newest_stamp(how)
    page = _fenced_blocks(text)
    assert len(page) == 20, f"the page carries {len(page)} fenced blocks"

    at_stamp = _fenced_blocks_at(stamped)
    assert len(at_stamp) == len(page) == 20
    assert _differing_blocks(at_stamp, page) == [], (
        f"the stamp names {stamped}, but its fenced blocks differ from the page's at the "
        f"indices above: the re-run vouched for commands this page no longer prints")

    # Clause 2's invariant, read the way the page tells a reader to read everything.
    miss = subprocess.run(["git", "grep", "-n", "other four", "--",
                           "architecture/guard-coverage.md"],
                          cwd=ROOT, capture_output=True, text=True)
    assert miss.returncode != 0 and not miss.stdout, (
        f"`other four` is back on the page ({miss.stdout.strip()}): the hand-counted line "
        f"total #2022 replaced with the three guards it derives")


def test_the_content_check_rejects_ed1cecfd_and_the_hand_carried_ancestor_is_gone():
    """#2391 clause 4: the check that passes the new stamp fails `ed1cecfd`, and the
    hand-carried constant it replaced stays deleted.

    The ancestor node that used to sit here asked whether the stamped sha was a descendant
    of a hand-typed sha, which #2301's own landing showed is not the claim anyone wanted:
    that commit wrote the stamp and repaired two fenced blocks in the same commit, so the
    sha it named was a flawless descendant of text that did not exist yet. A descent
    assertion cannot see a fenced-block edit at the sha it grades; a content comparison can,
    and `ed1cecfd` is the measured example — blocks 4 and 13, nothing else.

    The deletions are part of the clause, so the evidence is this file's own text. Each
    needle is built from two pieces on purpose: written whole it would be sitting in the
    text being searched, and the assertion could then never come out green.
    """
    page = _fenced_blocks(_text("guard-coverage.md"))
    stale = _differing_blocks(_fenced_blocks_at("ed1cecfd"), page)
    assert stale == [4, 13], (
        f"ed1cecfd differs from the page at {stale}, not at blocks 4 and 13 — the matrix "
        f"interpreter line and §4's family count the page says were repaired under that "
        f"stamp. Either the check has stopped seeing a stale stamp or the page's account "
        f"of what #2301 repaired is wrong")

    here = Path(__file__).read_text(encoding="utf-8")
    hand_carried = "GUARD_COVERAGE_" + "LAST_EDIT"
    descent = "merge" + "-base"
    assert hand_carried not in here, (
        "the hand-carried stamp ancestor is back, and with it a freshness check that "
        "cannot see a fenced block edit at the sha it grades")
    assert descent not in here, (
        "a descent assertion on the stamped sha is back beside the content check")


#: The one command on this page that is supposed to print nothing: §3's absence grep
#: for the harness event the reviewer does not branch on. Named by pattern and not by
#: block index, so a reflow of §3 cannot quietly move the only silence a run may allow.
DOCUMENTED_ZERO = "text_delta"

#: …and the file its positive control reads, per the page's own convention that every
#: absence command rides a control that must hit.
ZERO_CONTROL = "app/harness/events.py"


def _block_commands(block: str) -> list[str]:
    """One fenced block's commands: backslash continuations joined into the command
    they are written as, and the trailing `# note` the page rides a line with split off
    so the runner gets a command and not a comment.

    An unquoted `#` anywhere else is refused rather than partitioned, because a
    truncated command that happens to print something is the one result worse than a
    failing one: it would look like the page verifying itself.
    """
    body = block.split("\n", 1)[1][:-4]
    assert not body.endswith("\\"), f"a block ends on a continuation: {block!r}"
    cmds, buf = [], ""
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        buf = f"{buf} {line}".strip() if buf else line
        if buf.endswith("\\"):
            buf = buf[:-1].rstrip()
            continue
        code, mark, _note = buf.partition("  # ")
        assert mark or "#" not in code, f"an unquoted '#' in a command: {buf}"
        cmds.append(code.strip())
        buf = ""
    assert not buf, f"a block ends mid-command: {block!r}"
    assert cmds, f"a fenced block carries no command: {block!r}"
    return cmds


def _run_block(block: str) -> list[tuple[str, int, list[str]]]:
    """Run one block's commands from the repository root — the way the page's own
    stamp paragraph tells a reader to run them — and return one
    `(command_as_run, exit status, stdout lines)` entry per command.

    `.venvs/lloyd/bin/python` becomes `sys.executable` because `.venvs/` is
    git-ignored and so absent from a round worktree: the page's interpreter line is
    the claim being run, not decoration, and left alone it dies at exit 127 with
    `No such file or directory` — which is how #2301's re-run first misread a working
    matrix script as a broken one. Every other command is run exactly as written.
    """
    runs = []
    for cmd in _block_commands(block):
        runnable = cmd.replace(".venvs/lloyd/bin/python", sys.executable)
        out = subprocess.run(runnable, shell=True, cwd=ROOT, capture_output=True,
                             text=True, timeout=600)
        runs.append((runnable, out.returncode, out.stdout.strip().splitlines()))
    return runs


def test_every_fenced_block_on_the_guard_coverage_page_prints_when_run():
    """#2391 clause 5. The page opens with "Run the command; do not trust the
    sentence", and until this node nothing in the suite did: the stamp node checked
    that a sha existed and the §4 nodes ran two commands, while eighteen blocks went
    unexecuted since whoever last typed them. Every fenced block is now extracted, its
    continuations joined, and run from the repository root, and each block has to put
    at least one line on stdout.

    What this can see that a stamp cannot: at `ed1cecfd` the matrix block died on
    `ModuleNotFoundError` under the system `python` and §4's family count printed
    nothing on a grep that had outlived the shape of `FAMILIES` — both under a stamp
    line saying every block hit. A stamp records that a re-run happened somewhere; this
    runs the commands in the tree the reader is standing in, on the interpreter the
    test is running under.

    One silent command is allowed, and only the documented one: §3's
    `git grep -c "text_delta" -- app/harness/action_review.py` is an absence claim, so
    the page's convention requires it ride a positive control, and this node accepts
    the zero only while `git grep -c text_delta -- app/harness/events.py` is printing.
    A zero whose control has gone quiet is a typo, which is the case the control exists
    to catch."""
    blocks = _fenced_blocks(_text("guard-coverage.md"))
    assert len(blocks) == 20, f"the page carries {len(blocks)} fenced blocks"

    runs_by_block: dict[int, list[tuple[str, int, list[str]]]] = {}
    for i, block in enumerate(blocks, 1):
        runs = runs_by_block[i] = _run_block(block)
        broke = [(c, rc) for c, rc, _ in runs if rc not in (0, 1)]
        assert not broke, (
            f"block {i} did not answer, it broke: {broke}. Only a `git grep` miss "
            f"exits 1 here; anything else is a command the page cannot run")
        printed = [ln for _, _, lines in runs for ln in lines]
        assert printed, f"block {i} printed nothing at all: {block!r}"
        silent = [(c, rc) for c, rc, lines in runs if rc == 1 and not lines]
        for cmd, _rc in silent:
            assert DOCUMENTED_ZERO in cmd, (
                f"block {i} carries an undocumented zero: {cmd!r} exits 1 and prints "
                f"nothing, and this page documents exactly one such command — §3's "
                f"`{DOCUMENTED_ZERO}` absence grep")
        if silent:
            assert len(silent) == 1, f"block {i} went quiet twice: {silent}"
            control = [(rc, lines) for c, rc, lines in runs if ZERO_CONTROL in c]
            assert control and control[0][1], (
                f"block {i}'s zero is unpaired: the page says an absence grep rides a "
                f"control that must hit, and nothing naming {ZERO_CONTROL} printed")

    # The matrix block on its own, because it is the one block whose interpreter is
    # git-ignored: it proves the substitution above ran rather than merely was written.
    matrix_at = [i for i, b in enumerate(blocks, 1) if "guard_arm_matrix.py" in b]
    assert len(matrix_at) == 1, (
        f"{len(matrix_at)} blocks name the guard-arm matrix, so the block graded below "
        f"is not the one the page presents as the arm table")
    assert ".venvs/lloyd/bin/python" in blocks[matrix_at[0] - 1], (
        "the matrix block stopped naming the git-ignored interpreter, so this node is "
        "no longer exercising the substitution it exists for")
    at_matrix = runs_by_block[matrix_at[0]]
    assert at_matrix[0][1] == 0, f"the matrix block exited {at_matrix[0][1]}"
    rows = [ln for _, _, lines in at_matrix for ln in lines if ln.startswith("| `")]
    assert rows, (
        f"the matrix printed no dispatch row (only {at_matrix[0][2][:2]!r}), so there is "
        f"no arm table on the page — the script's own failure mode is to print its header "
        f"over nothing")
    assert not any("Traceback" in ln or "No module named" in ln
                   for _, _, lines in at_matrix for ln in lines)

    # The runner can see a silent command at all, which is the whole worth of the
    # assertions above. Proved on a grep of a sentinel no source carries, so it costs
    # one subprocess rather than the page.
    quiet = _run_block("```\ngit grep -c 'lloyd-2391-no-such-sentinel' -- app\n```")
    assert quiet[0][1] == 1 and not quiet[0][2], (
        "the runner reports output for a command that printed nothing, so 'every block "
        "prints' would pass on a page of dead greps")
    joined = _block_commands("```\ngit grep -n foo \\\n-- app\n```")
    assert joined == ["git grep -n foo -- app"], (
        f"continuations are not being joined, so a wrapped command runs as two: {joined}")
    noted = _block_commands('```\ngit grep -c x -- app   # nothing, exit 1\n```')
    assert noted == ["git grep -c x -- app"], (
        f"a command still carries its trailing note, so the runner is executing a "
        f"comment: {noted}")


# --------------------------------------------------------------------------- #
# guard-coverage.md §4 opener: the family count has to print, and print the set
# the section names (#2301)
# --------------------------------------------------------------------------- #

def _guard_coverage_probe_limits() -> tuple[str, list[str]]:
    """§4's opener block's commands, plus the prose a reader brings to it: the
    sentence over the block, any comment riding a command, and exclusion 4 — the
    one whose number the block is read against. Item 4 sits *below* the block, so
    a helper that stopped at the fence would grade the command against prose that
    never mentions families at all."""
    section = _section(_text("guard-coverage.md"), "4. `_injection_probe`'s own exclusions")
    fence = section.index("```\n")
    end = section.index("```", fence + 4)
    cmds, comments = [], []
    for raw in section[fence + 4:end].splitlines():
        line = raw.strip()
        if not line:
            continue
        code, mark, tail = line.partition("  # ")
        assert mark or "#" not in code, f"an unquoted '#' in a command: {line}"
        cmds.append(code.strip())
        comments.append(tail.strip())
    assert cmds, "§4's opener block is empty — nothing was extracted"
    i4 = section.index("Eight regex families")
    i5 = section.index("Background sessions only")
    prose = " ".join(section[:fence].split() + comments + section[i4:i5].split())
    return prose, cmds


def test_the_family_count_command_prints_and_names_the_set_it_counts():
    """#2301 clause 3. `FAMILIES` moved to `agent_mcp/_injection_patterns.py` in
    #1959 and arrived dict-shaped, so the page's `'^    ("'` grep — the tuple
    shape the probe's own table used — matched nothing and `git grep -c` printed
    nothing and exited 1. A command this page presents as "the family count" was
    silent, and a stamp that only asks whether blocks *hit* cannot see a
    command/output mismatch. The command now counts the shared table's dict keys
    (13: the probe's 8 plus the gate's 6, `invisible_chars` read by both), and
    the prose says the eight belong to `PROBE_FAMILIES`, so the two numbers
    cannot be read as contradicting each other."""
    prose, cmds = _guard_coverage_probe_limits()
    family = next(c for c in cmds if "re.compile" in c)
    assert "agent_mcp/_injection_patterns.py" in family, family
    out = _run(family)
    assert out, f"the family-count command prints nothing: {family}"
    counts = {l.rsplit(":", 1)[0]: int(l.rsplit(":", 1)[1]) for l in out}
    assert counts == {"agent_mcp/_injection_patterns.py": 13}, counts

    ids = set(re.findall(r'"([a-z_]+)"',
                         " ".join(_run("git grep -A4 'PROBE_FAMILIES: tuple' "
                                      "-- agent_mcp/_injection_probe.py"))))
    assert len(ids) == 8, ids
    assert "Eight regex families" in prose, "§4 stopped stating the probe's count"
    assert "PROBE_FAMILIES" in prose and "thirteen" in prose, (
        "the prose the command sits under must name which set the 13 counts, or "
        "the command reads as contradicting 'Eight regex families'")
    for cmd in cmds:
        assert cmd.startswith("git grep "), cmd
        assert _run(cmd), f"a proving command prints nothing: {cmd}"


#: The docs #2329 reworded, and the recovery-command shape they now name. A
#: fixed historical set, typed here rather than harvested from the docs: a node that
#: read the commands out of the prose it is grading would pass on docs that named
#: none, which is exactly the state the round started in.
RECOVERY_DOCS = ("autonomy-jobs.md", "arch-review.md", "index.md")
RECOVERY_CMD = re.compile(r"`git show ([0-9a-f]{7,40})\^:(architecture/[^`]*)`")


def _git_lines(*args: str) -> list[str]:
    out = subprocess.run(["git", "-C", str(ROOT), *args],
                         capture_output=True, text=True)
    assert out.returncode == 0, f"git {' '.join(args)} exited {out.returncode}"
    return [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]


def test_every_archive_recovery_command_the_docs_name_resolves():
    """#2329 clause 5. Each of the #2329 docs now tells a reader how to get a
    retired doc back, and a recovery command that does not resolve is a second dead
    pointer wearing the clothes of a fix — the failure this whole item exists to
    close, since the sentence it replaced pointed at a directory that is not in the
    tree.

    So every backticked `git show <rev>^:architecture/…` those docs carry is
    run, not admired. A `<slug>` template is expanded over the roster git itself
    records for that retirement — the copies tracked at that commit's parent for
    the `.archive/` one, the files that commit deleted from `architecture/` for the
    other — so the check proves the command works for every doc it is offered for,
    not just for the one name someone happened to try.
    """
    found: dict[tuple[str, str], None] = {}
    for slug in RECOVERY_DOCS:
        found.update({m: None for m in RECOVERY_CMD.findall(_text(slug))})
    assert len(found) >= 3, (
        f"only {len(found)} recovery command(s) named across {RECOVERY_DOCS}; the "
        "docs are supposed to name a way back for each retirement, so a thin "
        "harvest means the pointers went away rather than getting fixed")
    archive_roster = [Path(p).stem for p in
                      _git_lines("ls-tree", "--name-only", "f80c9d00^",
                                 "architecture/.archive/")]
    # Stems, not paths: a doc offers the command as
    # `git show b94be171^:architecture/<slug>.md`, so the thing being substituted
    # into `<slug>` is the doc name with its directory and extension already taken
    # off — which is also how the Retired section lists the same eleven.
    deleted_roster = [Path(ln.split("\t")[1]).stem for ln in
                      _git_lines("show", "--name-status", "--format=", "b94be171")
                      if ln.startswith("D\tarchitecture/")]
    assert len(archive_roster) == 5, archive_roster
    assert len(deleted_roster) == 11, deleted_roster
    for sha, path in found:
        if "<slug>" not in path:
            targets = [path]
        elif ".archive/" in path:
            targets = [path.replace("<slug>", s) for s in archive_roster]
        else:
            targets = [path.replace("<slug>", s) for s in deleted_roster]
        for target in targets:
            probe = subprocess.run(
                ["git", "cat-file", "-e", f"{sha}^:{target}"],
                cwd=ROOT, capture_output=True)
            assert probe.returncode == 0, (
                f"a doc names `git show {sha}^:{target}` and it does not resolve: "
                f"{probe.stderr.strip() or 'no such path at that rev'}")


def test_the_reworded_docs_gain_no_unresolvable_path_citation():
    """#2329 clause 2's mechanical half. These docs are in the corpus the
    citation check above grades, and its exemption list is `git_ignored()` — which
    is precisely why `architecture/.archive/` never went red there even while it was
    being asserted as current (`.gitignore` carries `/architecture/.archive/`). That
    exemption must not become a licence for the fix.

    Measured as a delta against `ad6ab9f4`, the commit this round started from: a
    reworded doc may cite fewer resolvable paths than it did (the dead ones are the
    point of the change) and may never cite more, so a sentence that sends a reader
    at a file which does not exist fails here whatever `.gitignore` says about the
    directory it mentions.
    """
    base = "ad6ab9f4"
    for slug in RECOVERY_DOCS:
        before = subprocess.run(["git", "-C", str(ROOT), "show", f"{base}:architecture/{slug}"],
                                capture_output=True, text=True)
        assert before.returncode == 0, f"{base}:architecture/{slug} does not exist"
        unres_now = {str(p) for p in unresolved_citations(cited_paths(_text(slug)))}
        unres_base = {str(p) for p in unresolved_citations(cited_paths(before.stdout))}
        assert len(unres_now) <= len(unres_base), (
            f"architecture/{slug} cites {len(unres_now)} unresolvable paths against "
            f"{len(unres_base)} at {base}: the reword added a pointer instead of "
            f"removing one — new: {sorted(unres_now - unres_base)}")


def test_arch_review_states_the_archive_directory_is_absent_here():
    """#2329 clause 2. The opening paragraph used to say 17 docs were retired, "of
    which **12 are still in the gitignored `.archive/`**" — present tense, and the
    box has no such directory (`ls -d architecture/.archive` is a `No such file`
    error), so the sentence sent a reader to a path that is not there while the
    number in it was already stale: only five retired copies were ever tracked, and
    the commit the same paragraph cites for deleting five is the one that untracked
    all five.

    Pinned against git's own record rather than against a second copy of the
    paragraph: the five `D` lines `f80c9d00` carries under `.archive/` are the
    denominator the sentence now states, so the prose cannot drift from the commit
    it names without this failing.
    """
    text = _text("arch-review.md")
    flat = _flat(text)
    assert "still in the gitignored" not in flat, (
        "the paragraph asserts retired docs are still sitting in .archive/, which "
        "is not in this checkout and holds nothing tracked")
    assert "are still in" not in flat, (
        "some sentence in arch-review.md again puts the retired docs in a place a "
        "reader can open")
    assert "does not exist here" in flat, (
        "the paragraph no longer says outright that architecture/.archive/ is "
        "absent, which is the fact a reader needs before the recovery commands")
    assert "`f80c9d00` is the commit that untracked all five" in flat, (
        "the paragraph must name which commit ended the tracked copies, or the "
        "five it counts have no owner and the count is folklore")
    deletions = [ln for ln in _git_lines("show", "--name-status", "--format=",
                                         "f80c9d00")
                 if ln.startswith("D\tarchitecture/.archive/")]
    assert len(deletions) == 5, (
        f"f80c9d00 carries {len(deletions)} deletions under architecture/.archive/, "
        "not the five the paragraph counts")
    for command in ("`git show f80c9d00^:architecture/.archive/<slug>.md`",
                    "`git show b94be171^:architecture/<slug>.md`"):
        assert command in text, (
            f"arch-review.md no longer offers {command}; saying the copies are gone "
            "without a way back leaves the reader exactly where the old sentence did")


#: #2362 clause 5: the rail's own page has to say how many surfaces it holds. The
#: heading and the bold sentence beneath it are the two places a reader looks, and
#: the lane census is the part that stops the next reader re-filing `memory_add`
#: as an open door: that tool's `file` argument is grammar-bound and cannot name a
#: task file, while Write/Edit and a Bash child genuinely can.
_AUTONOMY_SURFACE_HEADING = (
    "### The dispatch-affecting fields, and the three surfaces that write them")
_GRAMMAR_BOUND = "MEMORY.md|USER.md|topics/<slug>"


def test_the_dispatch_fields_page_names_every_surface_the_rail_holds():
    """source: architecture/autonomy.md § The dispatch-affecting fields.
    claim: the heading says "three surfaces", the sentence under it names
           `vault_write`, and the page records that `Write`/`Edit` and a Bash child
           stay open while `memory_add` is not a lane at all.
    verdict: #2362 closed the third door and rewrote both places; the census is
             what keeps "the rail holds them all" from meaning "nothing else can
             write a task file", which is not true and was never claimed.

    The count in the heading is load-bearing in a way a normal heading is not: a
    page that says "two surfaces" is a page that tells the next reader there are
    exactly two, and the two it named are the two that were already shut.
    """
    text = (ARCH / "autonomy.md").read_text(encoding="utf-8")
    assert _AUTONOMY_SURFACE_HEADING in text, (
        "the heading still counts two surfaces, so the page re-opens the question "
        "#2362 closed by answering it")
    assert "and the two surfaces that write them" not in text, (
        "a second heading or cross-reference still claims two surfaces")

    heading = text.index(_AUTONOMY_SURFACE_HEADING)
    paragraph = text[heading:heading + 1600]
    assert "`vault_write`" in paragraph, (
        "the sentence under the heading must name the surface #2362 added, not "
        "just raise the number in the heading")
    assert "autonomy_write_task" in paragraph and "vault-round landing route" in paragraph

    census = text[text.index("**What the rail does not reach"):]
    assert "`Write`/`Edit`" in census, census[:200]
    assert "agent_mcp/builtin_fs.py" in census, (
        "the open lane must be named by the module that carries no autonomy guard")
    assert "_path_sandbox.py" in census and "PROTECTED_WRITE_ROOTS" in census, (
        "the Bash child is open because its read-only bind list omits the autonomy "
        "dir; the census has to say which list, or the next reader re-derives it")
    assert _GRAMMAR_BOUND in census, (
        "naming memory_add as an open lane is the error this clause exists to "
        "stop; the census must show why it cannot reach a task file")
    assert "cannot name a task file" in census, census[:200]


def test_the_tools_page_points_at_the_renamed_heading():
    """source: architecture/tools.md § the dispatch guard cross-reference.
    claim: tools.md's pointer to the autonomy page says two more surfaces and
           quotes the heading as it now reads.
    verdict: #2362 renamed the heading, so a page that quotes its old wording
             points at a section that does not exist.

    A cross-reference is graded here rather than left to a human because it fails
    silently: nothing in the vault breaks, and the reader who follows it finds a
    heading three surfaces away from the one the pointer promised.
    """
    text = (ARCH / "tools.md").read_text(encoding="utf-8")
    start = text.index("`autonomy_write_task` call that moves")
    window = text[start:start + 900]
    assert "the three\n   surfaces that write them" in window, (
        "the pointer still quotes the two-surfaces heading that no longer exists")
    assert "vault_write" in window and "(#2362)" in window, (
        "the pointer still says one more surface than the tool, not two")


# --------------------------------------------------------------------------- #
# guard-coverage.md §3: the sentence under the probe's wiring grep names the
# files that grep prints (#2392)
# --------------------------------------------------------------------------- #

#: The fenced command §3 offers as the answer to "where is the probe wired?", and
#: the command the sentence under it cites for the one-call-site claim. Both are
#: typed here rather than read back out of the page: a node that extracted its own
#: needle would stay green on a page that carried neither, which is the vacuity
#: this file's header forbids. Verbatim, including the quoting — `git` reads a
#: differently-quoted pathspec as a different pattern.
PROBE_WIRING_GREP = "git grep -ln \"_injection_probe\" -- \"*.py\" ':!tests/*'"
PROBE_CALLSITE_GREP = 'git grep -n "_injection_probe.apply(" -- agent_mcp/main.py'

#: The three files `PROBE_WIRING_GREP` prints, with the role each mention plays.
#: A file set, not a line set: `agent_mcp/main.py` carries three mentions of one
#: wiring (the import, the `PROBED_TOOLS` gate and the `apply(` call), so a
#: line-count comparison would fail on a reflow of `main.py` and pass on a second
#: wiring.
PROBE_WIRING_FILES = {
    "agent_mcp/main.py": ("dispatch", "call site"),
    "agent_mcp/_injection_patterns.py": ("docstring", "cross-reference"),
    "app/harness/guard_arm_matrix.py": ("prose",),
}

_CODE_SPAN = re.compile(r"`([^`]*)`")
_SHELL_COMMAND = re.compile(
    r"\A\s*(?:git|grep|rg|sed|awk|ls|cat|find|python|pytest|bash|sh)\b")
_CITED_PY_PATH = re.compile(r"\b[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-/]*\.py\b")


def _section_3_wiring_paragraph() -> str:
    """§3's prose, from just under its wiring grep to the next blank line.

    Wrap-normalised for the same reason the stamp node normalises its stamp line:
    a reflow of the paragraph is not a change of claim, and an extractor that
    broke on one would be grading line lengths instead of the sentence.
    """
    text = _text("guard-coverage.md")
    assert PROBE_WIRING_GREP in text, (
        "§3 no longer carries the fenced `git grep -ln \"_injection_probe\"` block "
        "this group grades — the nodes below would be reading a paragraph that is "
        "not the one the page presents as its wiring answer")
    close = text.index("```", text.index(PROBE_WIRING_GREP))
    body = text[close + 3:].lstrip("\n")
    paragraph = body.split("\n\n", 1)[0]
    assert paragraph.strip(), "nothing follows the §3 wiring fence"
    return " ".join(paragraph.split())


def _files_named_by(paragraph: str) -> set[str]:
    """Repo-relative `.py` paths a paragraph cites, command spans excluded.

    A span opening with a shell verb is a *command*, not a filename, and is
    dropped before the scan. Without that rule the `agent_mcp/main.py` riding
    inside the cited `git grep -n "_injection_probe.apply(" -- agent_mcp/main.py`
    counts as a citation, and the set check would hold on prose that named no file
    at all — the exact page this item is fixing, plus a command.
    """
    prose = _CODE_SPAN.sub(
        lambda m: "" if _SHELL_COMMAND.match(m.group(1)) else m.group(1), paragraph)
    return set(_CITED_PY_PATH.findall(prose))


def _clause_about(paragraph: str, path: str) -> str:
    """The stretch of prose a reader attributes to one cited path: from that path
    up to the next path the paragraph cites."""
    i = paragraph.index(path)
    later = [paragraph.find(p, i + len(path)) for p in PROBE_WIRING_FILES]
    stops = [j for j in later if j > i]
    return paragraph[i + len(path):min(stops) if stops else len(paragraph)]


def test_guard_coverage_section_3_names_every_file_the_wiring_grep_prints():
    """source: architecture/guard-coverage.md §3, the paragraph under the
    `_injection_probe` wiring grep.
    claim: it names all three files that grep prints and says what each mention
           is — `agent_mcp/main.py` the dispatch wiring,
           `agent_mcp/_injection_patterns.py` a docstring cross-reference from the
           shared pattern table, `app/harness/guard_arm_matrix.py` a prose mention
           in the guard-arm matrix — and no longer says the answer names one file.
    verdict: #1959 moved `FAMILIES` into `agent_mcp/_injection_patterns.py` and
             #1963 added the guard-arm matrix, so "the only file" went false on the
             page while the suite stayed green; the fix is naming, because none of
             the three is a second wiring.

    The role words are graded with the paths because a bare list of three files is
    a different false claim: it reads as three places that screen content, and
    sends a reader looking for two more probes.
    """
    paragraph = _section_3_wiring_paragraph()
    assert "only file that answer names" not in _text("guard-coverage.md"), (
        "§3 still claims the wiring grep names one file, which has been false "
        "since #1959 and #1963 added the other two mentions")
    assert _files_named_by(paragraph) == set(PROBE_WIRING_FILES), paragraph

    assert len(PROBE_WIRING_FILES) == 3, (
        "the expected set stopped being three files, so this node is no longer "
        "grading the mismatch #2392 is about")
    for path, roles in PROBE_WIRING_FILES.items():
        clause = _clause_about(paragraph, path)
        assert clause.strip(), f"§3 cites {path} with no prose around it"
        for role in roles:
            assert role in clause, (
                f"§3 cites {path} without saying what the mention is ({role!r} "
                f"missing) — an unlabelled mention is what makes a docstring read "
                f"like a second wiring")


def test_guard_coverage_section_3_keeps_the_one_call_site_and_cites_its_command():
    """source: architecture/guard-coverage.md §3, same paragraph.
    claim: the one-tool-dispatch-call-site claim survives the correction, and it
           cites `git grep -n "_injection_probe.apply(" -- agent_mcp/main.py`
           rather than a hand-typed line number.
    verdict: the claim was never the problem — only the word "file" was. The
             command prints exactly one line at HEAD, which is the whole content of
             the claim, and a typed `:714` would rot on the next edit to `main.py`
             while this node stayed green.
    """
    paragraph = _section_3_wiring_paragraph()
    assert PROBE_CALLSITE_GREP in paragraph, (
        "§3 no longer cites the command that establishes the one-call-site claim; "
        "a line number typed in its place moves with every edit to main.py")
    assert "tool-dispatch call site" in paragraph, (
        "the paragraph stopped asserting the single call site, which is the claim "
        "#2392 exists to preserve while fixing the file count")
    assert not re.search(r"main\.py:\d+", paragraph), (
        "§3 pins a hand-typed line number for the dispatch site; cite the "
        "command instead")

    printed = _run(PROBE_CALLSITE_GREP)
    assert len(printed) == 1, (
        f"the call-site claim is false, not the wording: the command printed "
        f"{len(printed)} lines — {printed}")
    assert printed[0].startswith("agent_mcp/main.py:"), printed


def test_the_files_section_3_names_are_the_files_the_wiring_grep_prints():
    """source: architecture/guard-coverage.md §3, same paragraph.
    claim: the set of source files the paragraph names equals the set
           `git grep -ln "_injection_probe" -- "*.py" ':!tests/*'` prints.
    verdict: this is the rung that was missing. Three earlier rounds touched the
             page or the symbol (#1948, #1959, #1963) and none compared the
             sentence to its own command, so the page carried a stale count under a
             green suite; from here a fourth mention — a new guard module naming
             the probe — reddens the suite instead of quietly widening the set.

    Compared as file sets, never line sets: `main.py` carries three mentions of
    the one wiring, so lines would count reflows rather than guardrails.
    """
    printed = _run(PROBE_WIRING_GREP)
    assert printed, (
        f"{PROBE_WIRING_GREP} printed nothing, so there is no set to compare and "
        f"an equality against an empty set would prove nothing")
    assert _files_named_by(_section_3_wiring_paragraph()) == set(printed), (
        "the page's §3 paragraph and its own wiring grep disagree about which "
        "files mention the probe")

    # The check can fail, and fails for both directions of drift — on text this
    # file writes, not on the page.
    stale = "The only file that answer names is `agent_mcp/main.py`."
    assert _files_named_by(stale) == {"agent_mcp/main.py"}, (
        "the extractor found nothing in the stale sentence, so it cannot fail on "
        "the very wording this item replaced")
    grown = stale + " Also `app/harness/a_new_guard.py` now mentions it."
    assert "app/harness/a_new_guard.py" in _files_named_by(grown), (
        "a file added to the prose is invisible to the extractor")
    command_only = "Run `git grep -ln x -- agent_mcp/main.py` instead."
    assert _files_named_by(command_only) == set(), (
        "a filename inside a cited command is being read as a citation, which is "
        "how the set check would pass on prose that names no file")


# --------------------------------------------------------------------------- #
# #2517 clause 4: the 06:38:16Z refusal is quoted against committed bytes.
#
# The page quotes two refusals out of the live denial journal and, for #2190's, names the
# witness copy under `backlog/data/` beside the live path. #2362's refusal — the
# `autonomy_write_task` denial that proves the `vault_write` door was open — was cited
# against the live file alone, and that file is bounded by nothing: it is not one of the
# groundskeeper sweep's seventeen stores, and it has grown from the 63 rows #2190 extracted
# to 203. A citation whose denominator moves has no history, so the paragraph now names
# `backlog/data/denials.2362.witness.jsonl` beside it, the way the #2190 sentence above
# already names `backlog/data/denials.jsonl`.
#
# Graded as a citation of the same kind as every other assertion in this file: the row/byte
# figures the paragraph prints are extracted from the prose and compared to the committed
# files, so the failure this catches is the doc drifting from the bytes, not a sentence
# being reworded.
# --------------------------------------------------------------------------- #

#: Where the paragraph says the refusal happened. The anchor is the timestamp because it is
#: the only string in the section that identifies which row is being quoted.
_DENIAL_QUOTE_ANCHOR = "was refused at 06:38:16Z"

#: The live store, which stays cited. The witness supplements it; it does not replace it.
_DENIAL_LIVE_PATH = "`~/lloyd-data/safety/denials.jsonl`"
_DENIAL_WITNESS_PATH = "backlog/data/denials.2362.witness.jsonl"
_FROZEN_DENIALS_PATH = "backlog/data/denials.jsonl"

#: "63 rows / 32,504 bytes", as the paragraph prints it, singular or plural.
_QUOTED_COUNT = re.compile(r"([\d,]+)\s+rows?\s*/\s*([\d,]+)\s+bytes")


def _denial_quote_window(text: str) -> str:
    """The flat prose from the 06:38:16Z refusal through its citation.

    Flat because the page is hand-wrapped at ~78 columns and the sentence whose counts
    matter spans four source lines — the same reason #2362 clause 5 uses `_flat`.
    """
    flat = _flat(text)
    start = flat.find(_DENIAL_QUOTE_ANCHOR)
    assert start >= 0, (
        "the paragraph quoting the 2026-10-05T06:38:16Z refusal no longer says it in the "
        "words this extractor anchors on, so the citation check below read nothing")
    return flat[start:start + 1200]


def _quoted_counts(window: str) -> list[tuple[int, int]]:
    """Every `(rows, bytes)` pair the prose prints, thousands separators stripped."""
    return [(int(a.replace(",", "")), int(b.replace(",", "")))
            for a, b in _QUOTED_COUNT.findall(window)]


def _measured_witness(name: str) -> tuple[int, int]:
    """`wc -l -c` over a committed `backlog/data/` file, in the vault under test."""
    from tests.board_presence import vault_root

    raw = (vault_root() / "backlog" / "data" / name).read_bytes()
    return len(raw.splitlines(keepends=True)), len(raw)


def test_the_refused_write_is_cited_against_committed_bytes():
    """source: architecture/autonomy.md § The dispatch-affecting fields, third surface.
    claim: the paragraph quoting the 2026-10-05T06:38:16Z refusal names
           `backlog/data/denials.2362.witness.jsonl` beside the live journal path, and every
           row/byte figure it prints for the two witnesses equals that file as committed.
    verdict: #2517 landed the witness; the counts are the half that stops the citation
             decaying into a path nobody can open.

    The live path is asserted present as well as the witness because the clause is "beside",
    not "instead of": the journal is where a reader checks the row is still the row, and the
    copy is what makes the quote outlive a store nothing bounds.
    """
    window = _denial_quote_window(_text("autonomy.md"))
    assert _DENIAL_LIVE_PATH in window, (
        "the paragraph no longer cites the live journal at all, which leaves the copy as the "
        "only source and drops the store the row was actually written to")
    assert _DENIAL_WITNESS_PATH in window, (
        "the 06:38:16Z refusal is quoted against `~/lloyd-data/safety/denials.jsonl` only, "
        "which is the state #2517 was filed to end — the live journal is bounded by nothing")
    assert _FROZEN_DENIALS_PATH in window, (
        "the paragraph justifies the separate witness by way of #2190's frozen extract, so it "
        "has to name that file for the distinction to be checkable")

    counts = _quoted_counts(window)
    assert counts, (
        "no `N rows / M bytes` figure was extracted from the refusal paragraph, so the "
        "citation was graded for a path and not for the numbers a reader re-derives")
    witness_measured = _measured_witness("denials.2362.witness.jsonl")
    frozen_measured = _measured_witness("denials.jsonl")
    assert witness_measured in counts, (
        f"the paragraph prints {counts} but the committed #2362 witness is "
        f"{witness_measured}: the quote and the bytes it cites disagree, which is the drift "
        "a bare path cannot show")
    assert frozen_measured in counts, (
        f"the paragraph prints {counts} but #2190's frozen extract is {frozen_measured}")


def test_the_committed_bytes_check_can_fail_on_a_stale_figure():
    """The check above fails on a moved number and on a dropped path, not on a rewording.

    Driven on text this file writes, with the same extractor, so a green citation check is
    never an extraction that quietly found nothing to compare.
    """
    window = _denial_quote_window(_text("autonomy.md"))
    counts = _quoted_counts(window)
    assert len(counts) >= 2, counts

    stale = window.replace("678 bytes", "6,780 bytes")
    assert stale != window, "the fixture did not change the figure, so nothing was tested"
    assert _measured_witness("denials.2362.witness.jsonl") not in _quoted_counts(stale), (
        "a witness figure with one digit moved is invisible to the extractor, so the "
        "comparison above would pass on any number the prose printed")

    dropped = window.replace(_DENIAL_WITNESS_PATH, "a witness copy")
    assert _DENIAL_WITNESS_PATH not in dropped, "the fixture did not drop the witness"
    assert _DENIAL_LIVE_PATH in dropped, (
        "the fixture lost the live path too, so the path assertion would have failed for the "
        "wrong reason and proved nothing about the witness")

    reworded = window.replace(_DENIAL_QUOTE_ANCHOR, "was denied that morning")
    assert _DENIAL_QUOTE_ANCHOR not in reworded, (
        "the anchor survives its own replacement, so the extractor's vacuity guard in "
        "_denial_quote_window would never fire")


# ── #2604 clause 5: rail 4 must name the check, not just assert the property ───

_RAIL4_ANCHOR = "the model never runs `git`"


def test_arch_review_rail_4_names_the_thing_that_enforces_it():
    """Rail 4 of `architecture/arch-review.md` asserts that the model never runs
    `git`, and for its first months the sentence was the whole enforcement: `Bash`
    is kept in the review's tool set by design, `tool_tier("Bash", "git -C <live>
    commit …")` is 1 — the tier of the `git log` the same prompt orders — and
    `DISALLOWED` never names the verb. #2604 made it a lane, and a rail that names
    its checker is the difference between a claim a reader can re-test and a claim
    a reader has to trust.

    So this node asks for the module and function by name, for the event key that
    says when the property broke anyway, and for the sentence to say which of the
    two halves rests on what. It does NOT re-test the behaviour — that is
    `tests/test_safety_gate_discrimination.py`, which is where a wrong answer costs
    anything.
    """
    text = (ARCH / "arch-review.md").read_text()
    assert _RAIL4_ANCHOR in text, (
        "rail 4's headline sentence was reworded away; the node and the rail need "
        "re-reading together")
    rail4 = text[text.index(_RAIL4_ANCHOR):text.index(_RAIL4_ANCHOR) + 1800]

    assert "check_live_git_writes" in rail4, (
        "rail 4 asserts the no-git property without naming the check that enforces "
        "it, which is the state #2604 was filed about")
    assert "app/harness/live_git_writes.py" in rail4, rail4[:200]
    assert "live_head_moved" in rail4, (
        "rail 4 does not say what the run event reports when the property broke "
        "anyway, so the report is undiscoverable from the doc that promises it")
    # Which half rests on what: the commit arrives through the blob check, the
    # no-git rule through the new lane. Both must be attributable, and the node
    # must not pass on a paragraph that merely contains both words.
    assert "commit_reviewed" in rail4, rail4[:200]
    assert "#2604" in rail4, (
        "the rail does not say when the sentence stopped being a prompt rule")

    # And the other half of clause 5: naming a rail is only honest if the same doc
    # says what the rail does *not* cover. `check_live_git_writes` refuses twelve
    # git verbs in one directory; a turn can still dirty production with `sed -i`
    # or a redirected `cp`, and a reader who was told "the model never runs git,
    # there is a lane" will not go looking for the hole the lane left. So the doc
    # has to carry that sentence, name at least one verb that survives the lane,
    # and name what still reports it — otherwise the paragraph is reassurance.
    anchor = "What still rests on the prompt"
    assert anchor in text, (
        "rail 4 gained a rail and the doc never said which part of the sentence "
        "still rests on the model's compliance")
    residual = text[text.index(anchor):text.index(anchor) + 1200]
    assert ("`sed -i`" in residual or "`cp`" in residual), residual[:300]
    for reporter in ("revert_live_ledger_writes", "live_strays"):
        assert reporter in residual, (reporter, residual[:300])


# ── #2640: autonomy.md documented the retry disagreement instead of a default ──
#
# `architecture/autonomy.md` was the artifact that MADE this bug survivable. Its
# failure section said, in print, that "`_DEFAULT_MAX_RETRIES` is 5", that 33 of
# the 39 task files carry `max_retries: 3`, and that on the five files carrying no
# key "the scheduler and the board disagree by definition" — a true sentence that
# described two numbers where one was due, and the reason the wrong one could
# stand for years: the doc, the board, the MCP row and Mission Control all agreed
# with each other on 3, and only the recorder disagreed. #2640 collapsed them onto
# one constant, so the section had to stop narrating a disagreement and state a
# default. What this node pins is that it states the default the CODE has, not a
# number the prose remembers: the expected value is read out of `app/autonomy.py`,
# so a later change to the constant that forgets the page goes red here rather
# than re-creating the drift with the doc now one step further from the truth.

def _keyless_retry_default_ids() -> set[str]:
    """Every autonomy task whose own file declares no `max_retries:` key, as `#NN`.

    Measured, not remembered. This node carried five literal ids — the key-less set on
    the day #2640 landed — and the fleet has moved since without the page being wrong:
    #82 and #86 now declare the key, and #104, #105 and #108 joined the set when they
    were filed. The arch cadence rewrites the page on its own schedule and cannot know
    a list held in a test, so literal ids here redden on a fleet change rather than on
    a doc defect — which is the wrong thing to be red for, and the reason the expected
    set is read from disk like the expected retry default is.

    The front matter is the measurement because it is what the scheduler reads:
    `max_retries_budget()` takes the key out of it, so "no `max_retries:` line in the
    front matter" is exactly the state the page's sentence is about. A file with no
    parseable front matter is not counted either way — that file's own node (#1932's)
    grades it.
    """
    from tests.board_presence import vault_root
    found = set()
    for note in (vault_root() / "autonomy").glob("*.md"):
        head = re.match(r"(\d+)-", note.name)
        if not head:
            continue
        front = re.match(r"\A---\n(.*?)\n---\n",
                         note.read_text(encoding="utf-8", errors="replace"), re.S)
        if front and not re.search(r"^max_retries:", front.group(1), re.M):
            found.add("#" + str(int(head.group(1))))
    return found


def _keyless_ids_stated(section: str) -> set[str]:
    """The ids the page itself names as the files carrying no key.

    Cut from the phrase to the first `;`, full stop or blank line, not over the whole
    section: the surrounding prose cites item ids (#2640, #1086, #75) that are nobody's
    key-less file, and a window wide enough to notice one id leaving would swallow
    those too and never notice.
    """
    at = section.find("carry none")
    if at < 0:
        return set()
    head = section[at:]
    stops = [head.find(ch) for ch in (";", ".", "\n\n")]
    stop = min(x for x in stops if x > -1)
    return set(re.findall(r"#\d+", head[:stop]))


def test_the_autonomy_page_states_one_retry_default_rather_than_a_disagreement():
    text = _text("autonomy.md")
    section = _section(text, "Failure is a state machine, not a log line")
    code = (ROOT / "app" / "autonomy.py").read_text(encoding="utf-8")

    code_m = re.search(r"^_DEFAULT_MAX_RETRIES = (\d+)$", code, re.MULTILINE)
    assert code_m, (
        "the retry default is no longer a plain module constant, so this node is "
        "no longer reading the number the scheduler uses — re-point it, do not "
        "delete it")
    default = int(code_m.group(1))

    doc_m = re.search(r"`_DEFAULT_MAX_RETRIES` is (\d+)", section)
    assert doc_m, (
        "the failure section no longer states the default beside its own constant "
        "name, which is the form that can be checked against the code at all")
    assert int(doc_m.group(1)) == default, (
        f"the page says {doc_m.group(1)} while `app/autonomy.py` says {default}: "
        "the doc has drifted from the scheduler, which is the #2640 defect in its "
        "newest form")

    # One computation, named, and the two projections that now call it. Naming
    # the function is what keeps a reader from re-typing a default again: the
    # sentence has to point at something that exists.
    assert "max_retries_budget" in section, (
        "the page does not name the one function that turns a task dict into a "
        "budget, so the next editor has nothing to call")
    assert "def max_retries_budget(" in code, (
        "the page names a function the scheduler does not have (#1520's defect)")
    for surface in ("app/routers/autonomy.py", "agent_mcp/autonomy.py"):
        assert surface in section, (
            f"the page does not say which projection reads the budget from "
            f"`{surface}`, so its claim of one number is unlocated")

    # The disagreement is gone from the present tense. `disagree` is banned
    # outright because every form of that sentence — "disagree by definition",
    # "the two surfaces disagree" — is the doc giving up rather than fixing;
    # `fm.get` is banned because quoting the reader's own default was how the old
    # paragraph told the story. Past tense about the retired bug is allowed: a
    # page that silently forgets why a constant is shared invites someone to
    # "simplify" it back into a literal.
    assert "disagree" not in section, (
        "the section is back to describing two numbers as a standing state")
    assert "fm.get" not in section, (
        "the section quotes a reader-local default again")
    assert not re.search(r"prints?\s+\*\*3\*\*|\bprint\w*\s+3\b", section), (
        "the section still tells a reader that a surface prints the old default")

    # And the five key-less files are described by what they now show. Before
    # #2640 the same five ids appeared as the exception list that proved the
    # disagreement; the ids staying put while the claim about them flips is the
    # whole of the fix, so the ids are pinned too — a rewrite that quietly drops
    # them would leave no record of which files the property is about.
    assert re.search(r"(?:declaring|carries?|carry) no(?: `max_retries:`)? key",
                     section) or "carry none" in section, (
        "the page no longer describes what happens to a file with no key")

    # Which files those are is read from the fleet, not from this file. The five ids
    # pinned here literally were the key-less set on the day #2640 landed; #82 and #86
    # have since declared the key and #104, #105 and #108 have joined the set, so the
    # literals reddened the node on a fleet change while the page's sentence stayed
    # true. What still has to hold, and is the whole of #2640's claim about these
    # files, is that the page names the set that exists — showing the default, never
    # remembered as an exception.
    measured = _keyless_retry_default_ids()
    assert measured, (
        "no autonomy task file reads as key-less at all: either the fleet is empty or "
        "this reader stopped matching front matter, and the comparison below would "
        "otherwise pass on a page that names nothing")
    stated = _keyless_ids_stated(section)
    assert stated == measured, (
        f"the page names {sorted(stated)} as the files carrying no `max_retries:` key "
        f"while the vault holds {sorted(measured)} — one of the two is out of date, and "
        "a reader following the sentence to a file that declares the key learns "
        "nothing about the default")

    # The equality above is an id-for-id comparison, so it has to be able to see an id
    # leave the sentence: delete one from the live text and the stated set loses
    # exactly that one. Without this the comparison could be matching on the phrase
    # alone and pass a page whose list had emptied.
    one = sorted(stated)[0]
    seeded = section.replace(one, "", 1)
    assert seeded != section, (
        f"{one} is not in the page's own sentence, so the extractor is not reading the "
        "ids and the equality above proves nothing about them")
    assert _keyless_ids_stated(seeded) == stated - {one}, (
        f"deleting {one} from the sentence left the stated set unchanged, so it is not "
        "being read off the list")
    assert re.search(r"no key is retired at\s+`_DEFAULT_MAX_RETRIES`", section), (
        "the page does not say a key-less file is retired AT the default it "
        "shows, which is the sentence the other four clauses exist to make true")


#: What the thirteen `stale:` path-citation exemptions were at `ef7ec109` (the commit
#: #2795's triage measured, 2026-10-15), what became of each, and what its sentence names
#: now. `deleted` means the entry is GONE from `PATH_CITATION_EXEMPTIONS` and the page no
#: longer makes that citation at all; `historical` means the entry survives under that kind
#: because the span is quoted narrative about something retired, and the retirement is
#: stated in the same paragraph as the span rather than only in the reason.
#:
#: The last column is what makes `historical:` checkable instead of self-declared: a reason
#: re-worded to dodge a failing check carries no commit in the prose, and that is the case
#: this table exists to refuse. `agent-services/autonomy.service` carries two markers
#: because that deletion is stated twice — by sha in the unit paragraph, by backlog number
#: in the misattribution list — and a reader can follow either to `511807a8`.
STALE_CITATION_CLEARS = (
    ("arch-review.md", "agent_mcp/memory_ops.py:12", "historical", ("ed78a3a9",)),
    ("autonomy-jobs.md", "scripts/groundskeeper/groundskeeper-survey.py",
     "historical", ("201901b4",)),
    ("autonomy-jobs.md", "scripts/memory/batch-process-orphans.py",
     "historical", ("201901b4",)),
    ("autonomy-jobs.md", "scripts/memory/process-groundskeeper-queue.py",
     "historical", ("201901b4",)),
    ("autonomy-jobs.md", "~/obsidian/memory/facts/",
     "historical", ("VAULT_FACTS_ROOT",)),
    ("autonomy-jobs.md", "~/obsidian/autonomy/85-secondary-routing-eval.md",
     "deleted", ("~/obsidian/skills/secondary-routing-eval/SKILL.md",)),
    ("background-runs.md", "workers/handlers/ambient.py",
     "deleted", ("app/prefetch.py",)),
    ("editing-safeguards.md", "app/inner_voice/heuristics.py",
     "historical", ("4da219fa",)),
    ("infrastructure.md", "agent-services/autonomy.service",
     "historical", ("511807a8", "#1110")),
    ("memory.md", "agent_mcp/memory_ops.py", "historical", ("ed78a3a9",)),
    ("research-pipeline.md", "~/obsidian/lloyd/research-queue.md",
     "deleted", ("d488e0a8",)),
    ("subliminal.md", "agent_mcp/subliminal.py", "historical", ("f5789b71",)),
    ("subliminal.md", "~/lloyd/agent_mcp/subliminal.py", "historical", ("f5789b71",)),
)


def _paragraphs(text: str) -> list[str]:
    """The page as blank-line-separated blocks — the unit a reader actually reads.

    Wrapping is a layout accident: a sentence naming the retirement forty columns from the
    path is checkable, and a sha parked three sections away is not.
    """
    return [b for b in text.split("\n\n") if b.strip()]


def _cited_verdicts(slug: str) -> dict[str, object]:
    """`{span: resolved_path_or_None}` for every citation one page makes.

    Built from `cited_citations` and `resolve_citation`, so a corrected sentence is graded
    by the extractor and the root-trying resolver the path node itself uses — not by a
    substring search, which would accept a spelling nobody can open.
    """
    return {span: resolve_citation(path) for span, path, _line in cited_citations(_text(slug))}


def test_the_thirteen_stale_path_citations_are_cleared_or_say_what_retired_them():
    """#2795 clause 3: each of the thirteen `stale:` entries is gone, or is honest about
    being a record.

    A `deleted` row has to be absent from the list AND no longer cited: an entry moved to a
    neighbouring spelling is the parking this list's own comment forbids, and the only proof
    it did not happen is that the dead span is nowhere the extractor looks for citations. An
    `historical` row has to carry that kind and to name its retirement in every paragraph
    that cites the span — one of #2795's retirement commits (`ed78a3a9`, `f5789b71`,
    `4da219fa`, `201901b4`, `511807a8`), or the anchor of the layout that replaced the path
    where the retirement was a move rather than a deletion.
    """
    assert len(STALE_CITATION_CLEARS) == 13, (
        f"#2795 cleared thirteen stale entries; this table names "
        f"{len(STALE_CITATION_CLEARS)}, so it no longer describes the clear")
    for slug, span, action, markers in STALE_CITATION_CLEARS:
        assert slug in PATH_DOC_SLUGS, f"{slug} is not an architecture page"
        text = _text(slug)
        entries = PATH_CITATION_EXEMPTIONS.get(slug, {})
        if action == "deleted":
            assert span not in entries, (
                f"{slug} still exempts {span}: the entry was kept, not cleared")
            assert span not in _cited_verdicts(slug), (
                f"{slug} still cites {span} with nothing to excuse it — the exemption "
                "was deleted and the dead citation left behind")
            assert any(m in text for m in markers), (
                f"{slug} cleared {span} without naming what replaced it "
                f"(looked for {markers})")
            continue
        assert span in entries, (
            f"{slug} dropped its entry for {span} while still citing the dead path")
        kind = entries[span].split(":", 1)[0].strip()
        assert kind == "historical", (
            f"{slug} cites {span} with kind `{kind}:`, not `historical:` — a rot entry "
            "re-kindled to a kind it has not earned is the same parking with a new label")
        hits = [p for p in _paragraphs(text) if f"`{span}`" in p]
        assert hits, f"{slug} exempts {span} but no longer cites it — drop the entry"
        for para in hits:
            assert any(m in para for m in markers), (
                f"{slug} cites {span} in a paragraph naming no retirement (looked for "
                f"{markers} in:\n{para[:400]}\n) — `historical:` is honest only where "
                "the prose itself says what retired the path")


def test_the_cleared_citations_resolve_and_the_one_the_item_got_wrong_was_not_repointed():
    """#2795 clauses 1 and 2: the corrected sentences pass the check's own resolver, and the
    correction the item prescribed was skipped on purpose.

    `agent-services/autonomy.service` is the exception the clauses name. The item told the
    implementer to re-spell it as `agent-services/systemd/autonomy.service`; that path is
    absent too — `511807a8` (#1110) deleted the unit outright rather than moving it,
    autonomy has run under supervisord, and none of the twenty tracked units under
    `agent-services/systemd/` is this one. So the sentence states the deletion and the entry
    is `historical:`. Asserting here that the prescribed target still does NOT resolve is
    what stops a later reader from "finishing" the correction the way the item asked, which
    would put a resolving-looking path in front of a file that is not there.
    """
    jobs = _cited_verdicts("autonomy-jobs.md")
    back = _cited_verdicts("background-runs.md")
    research = _cited_verdicts("research-pipeline.md")
    infra = _cited_verdicts("infrastructure.md")

    for slug, span, verdicts, why in (
            ("background-runs.md", "app/prefetch.py", back,
             "the delivery gate #2598 moved"),
            ("research-pipeline.md", "~/obsidian/lloyd/research-queue-archive.md", research,
             "the archive the retired checklist became"),
            ("autonomy-jobs.md", "~/lloyd-data/_pipeline/vault-derived/facts/", jobs,
             "VAULT_FACTS_ROOT, the layout that replaced the vault fact tree"),
            ("autonomy-jobs.md", "~/obsidian/skills/secondary-routing-eval/SKILL.md", jobs,
             "the skill that outlived the deleted task file")):
        assert span in verdicts, f"{slug} no longer cites {span} ({why})"
        assert verdicts[span] is not None, (
            f"{slug} cites {span} for {why} and the resolver cannot find it")

    # The facts anchor is cited where it is true: line 300 of app/paths.py is the
    # VAULT_FACTS_ROOT binding, and the sentence names the symbol and that line together.
    # (The number moved from 278 to 300 when #3403 put the vault-root resolver at the
    # top of that module; the citation in autonomy-jobs.md was re-pointed with it.)
    assert "VAULT_FACTS_ROOT" in _text("autonomy-jobs.md")
    assert jobs.get("app/paths.py:310") is not None, "app/paths.py:310 does not resolve"
    line = (ROOT / "app" / "paths.py").read_text(encoding="utf-8").splitlines()[309]
    assert "VAULT_FACTS_ROOT =" in line, f"app/paths.py:310 is {line!r}, not the binding"

    # The exception, both halves: the item's target stays absent, and the entry says the
    # sentence is a record of a deletion.
    assert "agent-services/systemd/autonomy.service" not in infra, (
        "infrastructure.md now cites the path #2795 refused to write, so the re-kind "
        "this file documents has been replaced by a fiction")
    assert resolve_citation(ROOT / "agent-services/systemd/autonomy.service") is None, (
        "agent-services/systemd/autonomy.service has appeared on disk; the reason "
        "infrastructure.md holds `historical:` for that span needs re-reading")
    kind = PATH_CITATION_EXEMPTIONS["infrastructure.md"][
        "agent-services/autonomy.service"].split(":", 1)[0].strip()
    assert kind == "historical", f"the autonomy.service exemption is kind `{kind}:`"


def test_the_stale_population_is_at_or_under_its_bound_and_names_every_offender():
    """#2795 clause 4: `stale:` is the rot kind, so its size is bounded, and an offender is
    reported by name.

    Triage measured 109 exemptions with 13 stale, four weeks after the widening shipped 105
    with the same 13 — the population had not moved, because nothing bounded it. The scale
    rail in `test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes` was
    slack by 403 at that reading (109 against 2,049 citations, engaging only past 512), and
    a bound on the whole list would have reddened the five honest `generated:` additions in
    that same growth. This rail engages at `STALE_EXEMPTION_CEILING`, which is zero: one new
    rot exemption and the suite says so, naming the slug, the span and the reason.
    """
    offenders = [
        (slug, span, reason)
        for slug, entries in PATH_CITATION_EXEMPTIONS.items()
        for span, reason in entries.items()
        if reason.split(":", 1)[0].strip() == "stale"
    ]
    assert len(offenders) <= STALE_EXEMPTION_CEILING, (
        f"{len(offenders)} `stale:` path-citation exemptions against a bound of "
        f"{STALE_EXEMPTION_CEILING}:\n"
        + "\n".join(f"  {slug} cites {span} — {reason}" for slug, span, reason in offenders)
        + "\n`stale:` is the rot kind: the path moved or was retired IN THIS REPO and the "
        "sentence still points at the old spelling. Either correct the sentence until it "
        "resolves and delete the entry, or, where the sentence is dated narrative about the "
        "retirement, name the retiring commit in the sentence and re-kind the entry "
        "`historical:`. If you cleared one, lower STALE_EXEMPTION_CEILING in the same "
        "commit — that is what records the shrink."
    )


def test_the_rot_bound_is_shown_able_to_bite():
    """#2795 clause 5: the ratchet is demonstrated, not asserted.

    Same shape as `test_the_span_rule_is_shown_able_to_fail_on_anchors_the_corpus_wrote`:
    inject one further `stale:` exemption into a real entry dict, require the rail to refuse
    it by name, then remove it in a `finally` so the injected entry cannot reach a second
    node. The green call on either side of the injection is what makes the refusal a
    difference this node measured rather than an assert nobody can reach: an exemption list
    that could not fail is a list of comments, which is how thirteen rot entries survived a
    week of nightly runs nobody had to answer to.
    """
    slug, span = "autonomy-jobs.md", "app/inner_voice/_no_such_module_2795.py"
    reason = ("stale: injected by the ratchet's own negative control — the module moved "
              "and this sentence still points at the old spelling")
    assert slug in PATH_CITATION_EXEMPTIONS, f"{slug} has no exemption entry to inject into"
    assert span not in PATH_CITATION_EXEMPTIONS[slug], "the fixture is already in the list"

    test_the_stale_population_is_at_or_under_its_bound_and_names_every_offender()

    PATH_CITATION_EXEMPTIONS[slug][span] = reason
    try:
        with pytest.raises(AssertionError) as raised:
            test_the_stale_population_is_at_or_under_its_bound_and_names_every_offender()
    finally:
        del PATH_CITATION_EXEMPTIONS[slug][span]

    msg = str(raised.value)
    assert ("1 `stale:` path-citation exemptions against a bound of "
            f"{STALE_EXEMPTION_CEILING}") in msg, msg[:300]
    assert slug in msg, msg[:300]
    assert span in msg, msg[:300]
    assert "the module moved" in msg, msg[:300]
    assert "lower STALE_EXEMPTION_CEILING in the same commit" in msg, msg[-400:]
    test_the_stale_population_is_at_or_under_its_bound_and_names_every_offender()


def test_the_ceiling_s_ruling_is_recorded_in_its_own_comment():
    """#2982: the ceiling's comment reports a ruling, not a question nobody owns.

    The block above `STALE_EXEMPTION_CEILING` used to end by sending a reader to the
    owed-check on `#2582` for two answers — whether the bound stays at zero, and whether
    `stale` should leave the admitted kinds. Both were settled before this file was next
    opened: #2582 closed 2026-10-15T23:38:52Z with follow-up #2795, and #2795's owed entry
    was ruled on 2026-10-18 at `917f669b` that `stale` stays admitted and the ceiling is
    the rail. A comment pointing at a closed item as an open owner invites the next reader
    to re-litigate a decided question, so the decision now lives in the comment and this
    node reads it out of the module's own bytes — the `Path(__file__)` idiom this file
    already uses above.

    The figures are recomputed here rather than compared with a second copy of the prose:
    an exemption list that grew, or gained a `stale:` entry, reddens this node instead of
    leaving the comment describing a population nobody lives in. That is also why it
    survives the wrapped comment lines — `#:` prose is judged after whitespace
    normalization, so a reflow is not a retraction.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    lines = src.splitlines()
    decl = next(i for i, ln in enumerate(lines) if ln.startswith("STALE_EXEMPTION_CEILING"))
    start = decl
    while start and lines[start - 1].startswith("#:"):
        start -= 1
    assert decl - start >= 30, f"the block above the constant is {decl - start} lines: the " \
        "rationale went missing, and a one-line comment cannot carry a ruling"
    block = re.sub(r"\s+", " ", " ".join(ln[3:] for ln in lines[start:decl]))

    # The ruling and its reason: the kind is admitted, the ceiling is the rail, and the
    # rail's own message is why the kind cannot be deleted.
    assert "STAYS an admitted kind" in block, block[:300]
    assert "kind gate" in block and "fifth kind" in block, \
        "the comment must say WHICH gate refuses a re-label, not just that one exists"
    assert "`historical:`" in block, \
        "re-kindling to `historical:` is the mechanism that makes deleting the kind harmful"
    assert '"generated", "historical", "other-tree", "stale"' in block, \
        "the comment quotes the kind gate's own tuple, so moving the gate moves this"
    # Read the gate out of the parse, not out of the file text: the four names below this
    # node are also written in this node, and prose checked against a copy of itself is the
    # exact vacuity #2982 is about.
    admitted = {tuple(e.value for e in n.comparators[0].elts if isinstance(e, ast.Constant))
                for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Compare) and isinstance(n.ops[0], ast.In)
                and isinstance(n.comparators[0], ast.Tuple)
                and getattr(n.left, "id", None) == "kind"}
    assert admitted == {("generated", "historical", "other-tree", "stale")}, (
        f"the kind gate now admits {sorted(admitted)}; the ruling that `stale` is admitted "
        "has to be rewritten with that gate, not left beside it")
    assert "test_the_stale_population_is_at_or_under_its_bound_and_names_every_offender" \
        in block, "the comment must name the rail whose message it is quoting"

    # The measurement, recomputed. Every number in the block comes from here or from git.
    entries = [reason for e in PATH_CITATION_EXEMPTIONS.values() for reason in e.values()]
    counts = collections.Counter(r.split(":", 1)[0].strip() for r in entries)
    docs, total = len(PATH_CITATION_EXEMPTIONS), len(entries)
    stale = counts.get("stale", 0)
    assert stale == 0 == STALE_EXEMPTION_CEILING, (
        f"the comment records a cleared rot kind; the list now holds {stale} at ceiling "
        f"{STALE_EXEMPTION_CEILING} — the measurement it reports is no longer the box")
    assert f"{total} exemptions across {docs} docs" in block, (
        f"the list is {total} entries across {docs} docs; the block says otherwise, and a "
        "stale figure in a measurement is how a comment stops being evidence")
    for kind in ("other-tree", "generated", "historical"):
        assert f"{kind} {counts[kind]}" in block, (
            f"`{kind}:` is {counts[kind]} entries; correct the block's figure in the "
            "same commit that moved it")
    assert "2026-10-18" in block and "917f669b" in block, \
        "a dated measurement is what lets a reader know how old the reading is"
    assert "24228136" in block and "93 commits" in block, \
        "git log -L on the constant names the commit that cut it; the block must too"
    assert "102" not in block, (
        "no ledger field marks a full-suite gate run, so the run count this item was "
        "filed with cannot be re-derived; do not put it back")

    # The owner citation is gone, and the refused half of the ruling stays refused. The id
    # is the whole test — a bare `#2582` is what the item's grep is a stricter form of — and
    # this node deliberately does not spell that grep's needle out, so the file keeps only
    # the legend's two pre-existing mentions and the search stays readable.
    assert "#2582" not in block, (
        "the block points at a closed item as an open owner again; its owed entry was "
        "settled 2026-10-15T23:38:52Z as outcome=work with follow-up #2795")
    assert "#2795" in block and "was ruled on 2026-10-18" in block, (
        "the block must name the ruling as settled, which is what replaces the pointer")
    for refused in ("leave the admitted kinds", "drop `stale`", "drop the kind"):
        assert refused not in block, f"the block proposes {refused!r}, which was refused"


# ── #4645 — the credential-registry exemption is keyed to its own citation ──

#: The span `workers-jobs.md` writes in backticks when it names the credential registry
#: among the five `PROTECTED_READ_ROOTS` entries #3846 added. Spelled once so the entry
#: it excuses, the node below, and every failure message quote the same bytes the page
#: writes — an exemption keyed to anything but these bytes excuses nothing.
CREDENTIAL_REGISTRY_SPAN = "~/lloyd-data/secrets/credentials.json"

#: The spelling round `SM_20261127_174014` admitted for the same sentence: the registry's
#: parent directory, `~/lloyd-data/secrets/`. Kept as DATA, not as a sentence, because
#: this node drives it through the real sweep as the arm that must stay red. A container
#: key is what an author reaches for when the cited file looks awkward to admit, and it
#: cost that round two red nodes instead of one: the sweep went on naming the citation,
#: and the `generated:` class rail refused the entry as excusing no citation at all.
CREDENTIAL_REGISTRY_PARENT_SPAN = "~/lloyd-data/secrets/"


def test_the_credential_registry_exemption_is_keyed_to_its_own_citation():
    """#4645 clause 1: a `generated:` excuse travels with the citation, never its folder.

    `test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree[workers-jobs.md]`
    went red naming `~/lloyd-data/secrets/credentials.json`, and took
    `test_the_gate_selection_drops_nothing_and_the_named_node_passes` down with it — that
    node re-runs this whole file under the gate's mark expression and demands exit 0, so
    one unexcused citation is two red nodes, which is the same arithmetic #4450 records
    above. The path is absent because it is lazily created: `store_path()` in
    `app/harness/credential_store.py` builds it from `STORE_TEMPLATE` and makes the
    directory when the first secret is enrolled, and `ls -d ~/lloyd-data/secrets`
    reported `No such file or directory` on 2026-11-27. So a `generated:` entry is the
    remedy the #4335 ruling names — but keyed the way that ruling requires, which is what
    the first round got wrong.

    Every arm below goes through `unexplained_citations`, the function the corpus node
    itself is graded by, so this cannot pass on a re-implementation of the lookup:

      (a) the entry is present, is `generated:`, and carries the date it was measured;
      (b) its key is a citation the page actually makes — the predicate
          `test_the_generated_class_rail_...` uses, so a key that node refuses cannot be
          green here;
      (c) the path is still absent on this box, so the entry is still EARNED; the day the
          store is written this arm reddens and names the deletion;
      (d) it is LOAD-BEARING: drop the entry and the sweep names exactly this one span,
          which also proves the page's other three exemptions carry their own weight;
      (e) substituting the parent-directory key leaves the span named anyway — a
          container excuses nothing, because the lookup is `span not in exempt`.
    """
    slug = "workers-jobs.md"
    exempt = PATH_CITATION_EXEMPTIONS[slug]
    text = _text(slug)

    reason = exempt.get(CREDENTIAL_REGISTRY_SPAN)
    assert reason is not None, (
        f"{slug} has no exemption keyed to the exact span the page cites "
        f"({CREDENTIAL_REGISTRY_SPAN!r}); the sweep's lookup is `span not in exempt`, so "
        "anything else in the dict is a pass for a citation nobody writes")
    assert reason.startswith("generated:"), (
        f"the registry entry reads {reason[:40]!r}; the store is created by the first "
        "enrolled secret, so the kind is `generated:`, not a history claim")
    assert "2026-11-27" in reason, (
        "the entry lost the date its absence was measured on; a `generated:` reason "
        "without a date cannot be re-checked, only believed")

    cited = _cited_path_of(slug, CREDENTIAL_REGISTRY_SPAN)
    assert cited is not None, (
        f"the key {CREDENTIAL_REGISTRY_SPAN!r} excuses no citation the page makes — the "
        "same predicate the `generated:` class rail applies, and the failure "
        "`SM_20261127_174014` met with its parent-directory spelling")

    assert _span_outlived_its_absence(CREDENTIAL_REGISTRY_SPAN) is None, (
        f"`{CREDENTIAL_REGISTRY_SPAN}` now exists on this box, so the entry excuses a "
        "citation that resolves and hides it from the sweep. Delete the entry (and this "
        "node's arms (c) and (d)) the day the store is written — #4182's ruling")

    stripped = {k: v for k, v in exempt.items()
                if k != CREDENTIAL_REGISTRY_SPAN}
    missing = sorted({span for span, _p in unexplained_citations(text, stripped)})
    assert missing == [CREDENTIAL_REGISTRY_SPAN], (
        f"without the entry the sweep names {missing}, not exactly "
        f"{[CREDENTIAL_REGISTRY_SPAN]} — so either the entry excuses more than the one "
        "citation it is keyed to, or the doc acquired a second unexcused path and the "
        "corpus node is red for a reason this node just found first")

    parented = dict(stripped)
    parented[CREDENTIAL_REGISTRY_PARENT_SPAN] = reason
    still = sorted({span for span, _p in unexplained_citations(text, parented)})
    assert still == [CREDENTIAL_REGISTRY_SPAN], (
        f"the parent-directory key {CREDENTIAL_REGISTRY_PARENT_SPAN!r} excused the "
        f"citation (sweep named {still}). `unexplained_citations` matches with `span not "
        "in exempt`, so this arm is the proof that a container key is not a substitute "
        "for the citation's own key — if it ever passes, the lookup grew prefix matching "
        "and the class rail's exactness rule has to be renegotiated with it, not worked "
        "around here")
    assert _cited_path_of(slug, CREDENTIAL_REGISTRY_PARENT_SPAN) is None, (
        f"{slug} now cites {CREDENTIAL_REGISTRY_PARENT_SPAN!r} as a span of its own, so "
        "the arm above is no longer testing a key the page never wrote")


# ── #4450 — a correction that cites a second upstream module needs its own entry ──

#: The span `e735dbd5` put into `vllm.md`'s unannotated-draft-group bullet, spelled
#: once so the entry it joins, the node below, and every failure message quote the
#: same bytes the page cites.
PLANNING_MODULE_SPAN = "v1/core/kv_cache_planning.py"

#: The spelling the same bullet carried before, and whose entry the new one joins.
UTILS_MODULE_SPAN = "v1/core/kv_cache_utils.py"


def test_the_moved_upstream_module_exemption_is_earned_and_load_bearing():
    """#4450: `vllm.md` went red the day an arch-review pass made it more accurate.

    `test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree[vllm.md]`
    failed at `e735dbd5` naming `['v1/core/kv_cache_planning.py']`, and took
    `test_the_gate_selection_drops_nothing_and_the_named_node_passes` down with it —
    that node re-runs this whole file under the gate's mark expression and demands
    exit 0, so one red doc is two red nodes. Measured at this round's base: 2 failed,
    303 passed, 1 deselected.

    The page was right and the list was one entry short of it. vLLM moved
    `_warn_if_unannotated_eagle_mamba` between builds: in the venv the conf pins
    (`vllm-flash-next-main-1110`) it is defined in `v1/core/kv_cache_planning.py` at
    line 1068 with its `logger.warning` at 1091, while in the `-main` revert target
    the same function is defined in `v1/core/kv_cache_utils.py` at 2190. The bullet
    names both, because its whole point is that the file moves; the `vllm.md` key
    excused only the older spelling, so the sweep read the newer one as an invented
    path. Neither resolves under any of the four roots, and neither can: both files
    are inside `.venvs/`, which is gitignored, dated per rebuild, and absent from a
    round's worktree — the tree the gate runs this check in.

    So the fix is the entry, not the sentence. `other-tree:` is the kind the comment
    above `STALE_EXEMPTION_CEILING` admits for "an upstream package's own module
    layout", and re-spelling a true claim to dodge a check is how the #4182 clear
    reads: the page cites the module, and the list's job is to say why that is not a
    pointer into this repository. No node was hidden to get here — nothing is marked
    or deselected, and the second node's own arithmetic is what proves it.

    Graded three ways, the shape #2795 set for a rail that has to be shown to bite:
    the page really cites the span, so the entry excuses a citation and not an
    absence; the entry is `other-tree:`, so the rot population stays at the zero the
    ceiling holds; and with the entry lifted out of the dict the filed node fails
    again naming this exact span, so the green is the entry's doing and not the
    corpus having stopped being checkable.
    """
    slug = "vllm.md"
    cited = {span for span, _p, _l in cited_citations(_text(slug))}
    assert PLANNING_MODULE_SPAN in cited, (
        f"{slug} no longer cites `{PLANNING_MODULE_SPAN}`, so the exemption filed for "
        "it excuses a citation nobody writes — delete the entry and the re-measurement "
        "above STALE_EXEMPTION_CEILING in the same commit")
    assert UTILS_MODULE_SPAN in cited, (
        f"{slug} no longer cites `{UTILS_MODULE_SPAN}` beside the newer module, so the "
        "bullet has stopped describing the move between builds that both entries rest on")

    reason = PATH_CITATION_EXEMPTIONS[slug][PLANNING_MODULE_SPAN]
    assert reason.split(":", 1)[0].strip() == "other-tree", (
        f"the `{PLANNING_MODULE_SPAN}` exemption reasons {reason!r}; the kind that fits "
        "an upstream vLLM module is `other-tree:` — `stale:` is the rot kind and the "
        "ceiling holds it at zero")

    test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree(slug)
    saved = PATH_CITATION_EXEMPTIONS[slug].pop(PLANNING_MODULE_SPAN)
    try:
        with pytest.raises(AssertionError) as raised:
            test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree(slug)
    finally:
        PATH_CITATION_EXEMPTIONS[slug][PLANNING_MODULE_SPAN] = saved
    assert PLANNING_MODULE_SPAN in str(raised.value), str(raised.value)[:300]
    assert "carry no exemption reason" in str(raised.value), str(raised.value)[:300]
    test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree(slug)


# ── #4182 — an exemption whose path has appeared has to be deleted ────────────

#: The span #4182 dropped the exemption for, spelled once so both nodes below and
#: every failure message quote the same bytes the page itself cites.
NEXT_SESSION_NOTES_SPAN = "~/lloyd-data/next-session-notes.json"


#: The three spans #4335 deleted from `PATH_CITATION_EXEMPTIONS`, spelled once so this
#: node, the measurement in the block above `STALE_EXEMPTION_CEILING`, and every failure
#: message quote the same bytes the two pages cite.
DELETED_GENERATED_SPANS = {
    "autonomy-jobs.md": ("~/.local/state/lloyd-automod/landed_outcomes.jsonl",
                         "~/lloyd-data/supply-chain/observed/"),
    "data-home.md": ("$LLOYD_DATA/quarantine/tree-strays/",),
}


def _cited_path_of(slug: str, span: str) -> Path | None:
    """The `Path` the extractor builds for `span` in `slug`; None if the doc stopped citing it."""
    return next((path for s, path, _line in cited_citations(_text(slug)) if s == span), None)


def _span_paths_on_the_box(span: str) -> list[Path]:
    """Every place `span` can point at on THIS box — one path per root its spelling admits.

    The candidate set is the span's own grammar, nothing more. `$LLOYD_DATA/x` names one
    root and gets one path; `$HOME/x` and `~/x` name the account home and get one path; a
    BARE relative span gets TWO, because that is what the corpus actually uses it for. The
    docs write ROOT-relative paths and runtime paths in the same bare grammar — `data-home.md`
    means the checkout by `desktop/` in one sentence and the data root in the page it is
    describing, `subliminal.md`'s `sessions-background/` is the runtime directory — so asking
    only the checkout about a bare span is exactly how a `generated:` entry whose directory
    appeared at the production data root would stay green. Asking `ACCOUNT_HOME` about a bare
    span, on the other hand, is a false witness: bare grammar never denotes home, and
    `ACCOUNT_HOME/.venvs` genuinely exists, so a rail that asked it reports the four
    `.venvs/` entries as having appeared from inside every round's worktree, which is the
    fixture speaking and not the box.

    Deliberately not `resolve_citation`, which is right for the sweep and wrong for a
    measurement of the box: it prefers `ENV_DATA_ROOT`, and a gate round points `LLOYD_DATA`
    at its own empty scratch root (`scripts/automod/gate.py::_child_env`) where nothing has
    ever been written, and it re-roots a bare `.venvs/` onto `ACCOUNT_HOME/.venvs` when the
    checkout lacks it. `DATA_ROOT` and `ACCOUNT_HOME` here are `app.data_root`'s
    passwd-derived names (`:130`), not `$HOME`'s or `$LLOYD_DATA`'s, so they name the same
    directories whether the reader is a chat turn or a rung in a worktree with `$HOME`
    relocated — which is the difference between this node reporting the box and reporting the
    fixture it happens to run in.
    """
    for prefix, base in (("$LLOYD_DATA/", DATA_ROOT), ("$HOME/", ACCOUNT_HOME),
                         ("~/", ACCOUNT_HOME)):
        if span.startswith(prefix):
            return [base / span[len(prefix):]]
    if span.startswith("$"):
        return []                                    # an invented root: none exists to ask
    return [ROOT / span, DATA_ROOT / span]


def _span_outlived_its_absence(span: str) -> Path | None:
    """The path `span` appeared at that makes a `generated:` excuse dead; None while alive.

    Alive: the span points at nothing in any root its spelling admits, or at something under
    `ROOT`, where `.gitignore` is the thing that keeps an untracked build product out of the
    commit. Dead: it exists somewhere the checkout's `.gitignore` says nothing about, which is
    the state #4182 deleted an entry for (`648b29d9`).
    """
    for candidate in _span_paths_on_the_box(span):
        if not candidate.exists():
            continue                                 # absent: all `generated:` licences
        try:
            candidate.relative_to(ROOT)
        except ValueError:
            return candidate                         # appeared where gitignore cannot speak
    return None


#: The remedy, spelled once so the rail's message and the probe of the rail cannot drift
#: apart on the one thing the message exists to say. Its one node pointer is a node the
#: failing reader can open in THIS file: #4657 found this constant aiming a reader at a name
#: no file ever defined, and
#: `test_the_generated_rail_remedy_points_at_a_node_that_exists` is what keeps it aimed.
_GENERATED_RAIL_REMEDY = (
    "The remedy is to DELETE the entry, not to re-spell the doc's sentence: the kind's "
    "licence is that the path has not appeared yet, and it has. #4182's doctrine is that an "
    "exemption whose path has appeared has to be deleted (`648b29d9`), and "
    "`test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes` refuses an "
    "entry no doc cites, so re-wording the citation to keep an excuse cannot work either.")


#: A whole backtick-wrapped token starting `test_` is a node citation. A path token cannot
#: match it: the pattern needs a closing backtick exactly where
#: `tests/test_architecture_coverage_doc_claims.py` has a dot, so the file names this section
#: already cites are never mistaken for nodes it has to resolve.
_NODE_CITATION = re.compile(r"`(test_[a-z0-9_]+)`")


def _node_names_cited_by(text: str) -> list[str]:
    """Every `test_*` node name `text` cites in backticks, sorted and de-duplicated."""
    return sorted(set(_NODE_CITATION.findall(text)))


def _unresolved_node_citations(text: str) -> list[str]:
    """Every node name `text` cites that has no `def <name>(` in THIS file.

    A remedy message is read at the worst moment available — the reader's own test has just
    gone red — so an invented node name in it is not a typo but a redirection. #4657 was
    filed when the constant above pointed at the node name
    test_no_new_path_citation_exemptions_beyond_the_reviewed_bound,
    a name no tracked file defines and `git log --all -S` over `def ` plus that name has never
    held: it was invented inside the string in `e9ddb8c0`, not renamed away from. A reader
    sent to read it finds nothing and has to re-derive from scratch the very rule the message
    was citing it to prove.

    Same-file resolution, deliberately: the message is raised by a node in this file, so the
    reader is owed a pointer they can open in the file that just failed them. A citation to a
    real node that lives in another file is refused here too, and the fix it asks for is to
    name the local rule that says the same thing.

    The predicate is a function of a string for the reason spelled one screen below in
    `_generated_entries_that_outlived_their_absence`: today's constant resolves, so an assert
    that only reads it is the same bytes whether or not it can fail, and
    `test_the_remedy_pointer_guard_fires_on_a_name_that_is_not_a_node` is the plant that shows
    it has arms.
    """
    defined = {node.name for node in
               ast.walk(ast.parse(Path(__file__).read_text(encoding="utf-8")))
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return [name for name in _node_names_cited_by(text) if name not in defined]


def _generated_entries_that_outlived_their_absence(entries: dict) -> list[str]:
    """Every `generated:` entry in `entries` whose span has appeared outside the checkout.

    The rail's whole predicate as a function of a list, so the list it rails over is an
    argument and not a constant: the node below calls it on `PATH_CITATION_EXEMPTIONS`, and
    `test_the_generated_class_rail_fires_on_an_exemption_it_exists_to_catch` calls it on a
    list holding one planted entry. That split is the only way to show that a rail whose
    verdict is an empty list today has arms, since an empty verdict is the same bytes for a
    working rule and for one that never fires.
    """
    offenders = []
    for slug, spans in entries.items():
        for span, reason in spans.items():
            if not reason.startswith("generated:"):
                continue          # other-tree:/historical: widening is the owed-check's call
            appeared = _span_outlived_its_absence(span)
            if appeared is not None:
                offenders.append(f"{slug}: {span} -> {appeared}")
    return offenders


def test_no_generated_exemption_outlives_the_appearance_of_its_path():
    """#4335: #4182's rule for a whole kind, so an entry cannot outlive its own excuse.

    `test_no_exemption_excuses_the_next_session_notes_citation_that_resolves` above asks
    "does this span still fail to resolve?" for the single span #4182 ruled on, and names
    the rest as a corpus question for the owed-check. This is that question, bounded to the
    one kind whose entire licence is absence: for every `generated:` entry, the path the
    doc's own span points at must either exist in no root at all or lie under `ROOT`, where
    `.gitignore` is what keeps an untracked build product out of the commit — a `generated:`
    entry whose path has appeared somewhere else is excusing a file the sweep could have
    resolved, which is the state #4182 deleted an entry for.

    Measured on this box, over the 30 entries left after the drop: **8 resolve under the
    checkout** (`.venvs/` in automod.md, data-home.md, guard-coverage.md and testing.md,
    `agent-services/cert/` in infrastructure.md, mission-control.md and testing.md, and
    `agent-services/services/tts/qwen3-tts/` in voice.md — every one git-ignored) **and 22
    resolve nowhere** in both roots its spelling admits; none resolves outside `ROOT`. Run
    from a round's worktree the split is 0 and 30, because all eight are untracked paths a
    worktree by definition does not carry, and the production data root holds none of them
    either. Both readings pass, and both are readings of the box rather than of the run,
    because the measurement goes through `_span_paths_on_the_box` on the passwd-derived roots
    and not through `resolve_citation`'s answer.

    The 22 absent paths are box state, and the first run that creates one of them at the data
    root turns this node red. That is the intended reading, and the remedy is below: delete
    the entry, whose reason will by then describe a directory that exists.
    `test_the_generated_class_rail_fires_on_an_exemption_it_exists_to_catch` is the arm that
    shows this assert can fire, since its verdict today is an empty list.
    """
    offenders = _generated_entries_that_outlived_their_absence(PATH_CITATION_EXEMPTIONS)
    for slug, spans in PATH_CITATION_EXEMPTIONS.items():
        for span, reason in spans.items():
            if reason.startswith("generated:"):
                assert _cited_path_of(slug, span) is not None, (
                    f"{slug}'s `generated:` entry on {span!r} excuses no citation the doc makes; "
                    "delete the entry — " + _GENERATED_RAIL_REMEDY)
    assert not offenders, (
        f"these `generated:` exemptions excuse a path that exists outside the checkout: "
        f"{offenders}. " + _GENERATED_RAIL_REMEDY)

    # The drop this node generalizes, re-read rather than remembered: the three pages still
    # write their sentences, the three paths really exist, and no doc re-excuses any of them.
    for slug, spans in DELETED_GENERATED_SPANS.items():
        page = _text(slug)
        for span in spans:
            assert span in page, (
                f"{slug} stopped citing `{span}` — deleting the citation is the other way to "
                "make an exemption look unnecessary, and #4335 deletes the entry, not the "
                "sentence that needed it")
            dead = _span_outlived_its_absence(span)
            assert dead is not None, (
                f"{slug}'s `{span}` points at nothing on this box — the predicate that condemns "
                "an exemption now says the deleted entries were right to go, and if the path "
                "vanished again that is the case the #4335 owed-check rules on; until it rules "
                "the answer is a re-admitted `generated:` entry with a dated reason, not a "
                "re-spelled citation")
    dropped = {sp for spans in DELETED_GENERATED_SPANS.values() for sp in spans}
    re_excused = [(s, sp) for s, spans in PATH_CITATION_EXEMPTIONS.items()
                  for sp in spans if sp in dropped]
    assert re_excused == [], (
        f"{re_excused} excuses one of the three dropped spans again under some doc key; each "
        "resolves on this box, so that entry hides nothing (see #4182 and the block above "
        "the ceiling)")


def test_the_generated_class_rail_fires_on_an_exemption_it_exists_to_catch(tmp_path,
                                                                           monkeypatch):
    """A rail whose verdict today is `[]` is proved only by an input that makes it non-empty.

    Clause 5 asks for the class rail; #4182's own node came with a planted control for
    exactly the reason worth repeating here — a check over the live corpus has one observable
    output, and that output is the same for a rule that works and a rule that never fires. So
    this node drives the function the rail calls and the node that calls it. No arm below can
    be reddened by box state: every path one needs is built in `tmp_path` or is tracked code,
    and nothing is written into `~/lloyd`, the data root, or the account's home.

      (a) the real list offends no one — the rail's green reading, stated as its own arm;
      (b) two spans the predicate must PASS, so a predicate that condemns everything is
          ruled out: a bare span sitting under the checkout (`.gitignore`'s business) and a
          spelled `$LLOYD_DATA/` span that exists in no root;
      (c) the grammar boundary itself, from a home the node builds: one directory read under
          both spellings must be condemned as `~/.venvs/` and absent as `.venvs/`. That is the
          only way to pin "home is not a root a bare span may denote" without asserting that
          some real home does or does not hold a `.venvs`;
      (d) the three spans #4335 actually deleted, which the predicate must FAIL — the control
          that proves the new class rule is the same rule the single-span node applied, since
          those three entries are precisely what that node would have named;
      (e) one planted `generated:` entry in a doc that exists in no corpus, its path created
          under a patched `ACCOUNT_HOME`, named exactly once with the path in it;
      (f) the rail's own failure text, read out of the raised `AssertionError` after the
          quarantine entry is re-admitted under the doc that really cites it. Clause 5 asks for
          a message naming deletion as the remedy, and a message is evidence only when it is the
          one the node actually raises.
    """
    assert _generated_entries_that_outlived_their_absence(PATH_CITATION_EXEMPTIONS) == []
    assert _span_outlived_its_absence("tests/") is None, (
        "a path under the checkout is `.gitignore`'s business, not an appeared path; the "
        "rail would go red on every round for the eight untracked entries it tolerates")
    assert _span_outlived_its_absence("$LLOYD_DATA/no-such-dir-4335-xyzzy/") is None, (
        "an absent path is what `generated:` licenses; the rail would condemn every entry "
        "in the kind, including the 22 that are legitimately absent")
    # The one divergence from `resolve_citation` that this rail exists to refuse, and it is
    # proved from a home the node builds, never from the account's. A reader who added
    # ACCOUNT_HOME to the roots a BARE span may denote would see the four `.venvs/` entries
    # "appear" from inside every round's worktree — `~/.venvs` is a real venv that no bare span
    # in the corpus points at — so the pair below asks the same directory under both grammars:
    # spelled at the home it must condemn, bare and denoting the checkout or the data root it
    # must find absent. Neither half can be satisfied by anything on the box, so neither
    # reddens because a home directory came or went.
    grammar_home = tmp_path / "grammar-home"
    (grammar_home / ".venvs").mkdir(parents=True)
    with monkeypatch.context() as narrower:
        narrower.setattr(sys.modules[__name__], "ACCOUNT_HOME", grammar_home)
        assert _span_outlived_its_absence(".venvs/") is None, (
            "a bare `.venvs/` was read as an appeared path while a home holding a .venvs was "
            "patched in, which means the account home became a root a bare span may denote — the "
            "rail would then go red on all four venv entries in every worktree, reporting the "
            "run's tree instead of the box")
        assert _span_outlived_its_absence("~/.venvs/") is not None, (
            "a span spelled at the home was NOT condemned while the home held it, so the "
            "spelling half of the grammar stopped being read and the three spans #4335 deleted "
            "would be read as alive too")

    for slug, spans in DELETED_GENERATED_SPANS.items():
        for span in spans:
            assert _span_outlived_its_absence(span) is not None, (
                f"{slug}'s deleted span `{span}` is now read as absent or in-checkout, so the "
                "class rail no longer condemns the three entries #4335 deleted — it has stopped "
                "being the generalization of #4182's node and must be fixed before the kind is "
                "railed at all")

    planted_home = tmp_path / "home"
    (planted_home / "lloyd-4335-planted").mkdir(parents=True)
    monkeypatch.setattr(sys.modules[__name__], "ACCOUNT_HOME", planted_home)
    planted = {"planted-doc.md": {"~/lloyd-4335-planted/": "generated: planted by this node"}}
    offenders = _generated_entries_that_outlived_their_absence(planted)
    assert offenders == [
        f"planted-doc.md: ~/lloyd-4335-planted/ -> {planted_home / 'lloyd-4335-planted'}"], (
        f"the rail's predicate did not name the one planted entry built to offend it: "
        f"{offenders}. A class rail that cannot name a planted offender cannot be trusted to "
        "name a real one, and its empty verdict on the live list means nothing")
    # Clause 5's last demand is about the MESSAGE, so it is proved by reading the message the
    # rail raises rather than by comparing a constant to its own text. The regression planted
    # here is #4335's own reversal: the quarantine entry re-admitted under the doc that really
    # cites it, so the `generated:` entry is one the doc supports (the anti-growth half stays
    # satisfied) and only the predicate can catch it. Everything the reader needs to act
    # correctly has to be in the raised text: the remedy is deletion, re-spelling the doc is
    # named as the wrong answer, and the offending span is in it.
    quarantine_span = "$LLOYD_DATA/quarantine/tree-strays/"
    with monkeypatch.context() as re_admitted:
        re_admitted.setattr(
            sys.modules[__name__], "PATH_CITATION_EXEMPTIONS",
            {"data-home.md": {quarantine_span: "generated: re-admitted by this node"}})
        with pytest.raises(AssertionError) as raised:
            test_no_generated_exemption_outlives_the_appearance_of_its_path()
    message = str(raised.value)
    assert "DELETE the entry" in message and "not to re-spell the doc" in message, (
        f"the rail's failure text no longer names deletion as the remedy and re-spelling as the "
        f"wrong answer; a reader handed only this would fix the doc instead of the list: "
        f"{message[:400]}")
    assert quarantine_span in message and "data-home.md" in message, (
        f"the rail condemned the re-admitted entry without naming the doc and span that have to "
        f"be edited, which is the difference between a red node and an hour of reading: "
        f"{message[:400]}")


def test_the_generated_rail_remedy_points_at_a_node_that_exists(monkeypatch):
    """#4657: the remedy handed to a failing reader cites a node that is really in this file.

    `_GENERATED_RAIL_REMEDY` is appended to both of
    `test_no_generated_exemption_outlives_the_appearance_of_its_path`'s failure messages, so
    for a reader mid-failure it is the only prose they get about what to do. When its pointer
    named a node no file defines, the reader was sent to look up a rule that has never
    existed, and the sentence riding on it — that the anti-growth rail refuses an entry no doc
    cites — could not be checked by the person most needing to check it. The node it now
    names, `test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes`, is the
    one that really refuses an entry whose span the doc stopped citing, so the sentence is
    true of its pointer for the first time.

      (a) every node name the constant cites resolves to a `def` in this file;
      (b) the pointer is exactly that one node, so a re-spelling back to the phantom, or a
          second pointer into some other file, is refused instead of passing unnoticed;
      (c) the rail's FIRST failure message — the one raised when an entry excuses no citation
          the doc makes — still tells the reader to delete the entry, and still carries
          #4182's doctrine. The planted-control node above reads the rail's raised text too,
          but it re-admits a span the doc really cites, so it can only ever raise the SECOND
          message; this is the arm that reaches the other one.
    """
    unresolved = _unresolved_node_citations(_GENERATED_RAIL_REMEDY)
    assert unresolved == [], (
        f"the remedy message cites node(s) with no `def` in this file: {unresolved} — a reader "
        "following that pointer finds nothing and has to re-derive the rule the message exists "
        "to hand them")
    assert _node_names_cited_by(_GENERATED_RAIL_REMEDY) == [
        "test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes"], (
        f"the remedy's one pointer is meant to be the exactness rail that refuses an entry no "
        f"doc cites, and it now cites "
        f"{_node_names_cited_by(_GENERATED_RAIL_REMEDY)} — the constant's last clause, that "
        "re-wording the citation cannot keep an excuse alive, is only true beside that rule")

    # (c) raised text, not constant text: the message below is the one a reader gets when an
    # entry stops matching the doc's own citations, and #4335's clause 5 asked that message
    # for deletion by name. The doc is a real page and the span is one it never cites, so the
    # first assert in the rail is what fires.
    planted_span = "~/4657-never-a-citation-xyzzy/"
    with monkeypatch.context() as uncited:
        uncited.setattr(
            sys.modules[__name__], "PATH_CITATION_EXEMPTIONS",
            {"data-home.md": {planted_span: "generated: planted by this node"}})
        with pytest.raises(AssertionError) as raised:
            test_no_generated_exemption_outlives_the_appearance_of_its_path()
    message = str(raised.value)
    assert "delete the entry" in message and "DELETE the entry" in message, (
        f"the first failure message no longer names deletion as the remedy, so the reader who "
        f"got only this would go re-spell the doc's sentence: {message[:400]}")
    assert "#4182" in message and "648b29d9" in message, (
        f"the first failure message lost the doctrine that says deletion is the rule and not "
        f"this run's preference: {message[:400]}")
    assert planted_span in message and "data-home.md" in message, (
        f"the message condemned the planted entry without naming the doc and span to edit: "
        f"{message[:400]}")


def test_the_remedy_pointer_guard_fires_on_a_name_that_is_not_a_node():
    """The guard above is proved by a plant, because its own verdict today is empty.

    `_unresolved_node_citations` returns `[]` for the committed remedy, and `[]` is the same
    value for a resolver that parses this file and one that never opens it — which is the
    reason `_generated_entries_that_outlived_their_absence` takes its list as an argument
    rather than reading the module constant. So the arms run in this order:

      (a) the committed string resolves, which rules out a guard that refuses everything;
      (b) the string the guard exists to catch — the committed remedy with its one pointer
          swapped for a name this file has never defined — comes back naming exactly that
          name and nothing else;
      (c) the same swap pointed at a real node of this file comes back empty, so (b) is a
          reading of this file's defs and not the guard objecting to any text but its own.
    """
    assert _unresolved_node_citations(_GENERATED_RAIL_REMEDY) == [], (
        "the guard refuses the committed remedy string itself, so the plant below would prove "
        "nothing: a guard that rejects everything satisfies a red arm exactly as well as a "
        "working one does")

    real_pointer = "test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes"
    phantom = "test_a_node_4657_that_no_file_defines"
    planted = _GENERATED_RAIL_REMEDY.replace(real_pointer, phantom)
    assert phantom in planted, (
        "the remedy string no longer cites the node this node swaps out, so the plant below "
        "would plant nothing and the red reading would be about the mutation's own plumbing")
    assert _unresolved_node_citations(planted) == [phantom], (
        f"the guard did not name the one phantom planted in it: "
        f"{_unresolved_node_citations(planted)}. An empty verdict on a planted name means the "
        "resolver is not reading this file's defs, and its green on the real constant is worth "
        "nothing")

    redirected = _GENERATED_RAIL_REMEDY.replace(
        real_pointer, "test_no_generated_exemption_outlives_the_appearance_of_its_path")
    assert _unresolved_node_citations(redirected) == [], (
        f"the guard condemned a pointer to a node that really is defined here: "
        f"{_unresolved_node_citations(redirected)}. Then its red on the phantom would say "
        "nothing about whether the name resolves")


def test_the_three_dropped_generated_exemptions_leave_both_docs_populated():
    """The deletion was three entries out of two docs, not two docs out of the list.

    Both keys had other business: `autonomy-jobs.md` carries eleven more spans and
    `data-home.md` three, so removing `~/.local/state/lloyd-automod/landed_outcomes.jsonl`
    and `~/lloyd-data/supply-chain/observed/` from the first and
    `$LLOYD_DATA/quarantine/tree-strays/` from the second cannot empty either. An emptied
    key is what the validator tells a clearer to drop, and a doc whose exemptions all
    vanished would silently stop being swept by the entries it still needs.
    """
    for slug, spans in DELETED_GENERATED_SPANS.items():
        assert slug in PATH_CITATION_EXEMPTIONS, f"{slug}'s key was dropped with its entries"
        assert PATH_CITATION_EXEMPTIONS[slug], f"{slug}'s key is now empty"
        for span in spans:
            assert span not in PATH_CITATION_EXEMPTIONS[slug], (
                f"{slug} still excuses `{span}`, which resolves on this box")
    assert len(PATH_CITATION_EXEMPTIONS["autonomy-jobs.md"]) == 11, (
        "autonomy-jobs.md holds 11 entries after #4335's two deletions (13 before); the "
        "count is what tells the next reader whether a third entry went with them")
    assert len(PATH_CITATION_EXEMPTIONS["data-home.md"]) == 3, (
        "data-home.md holds 3 entries after #4335's one deletion (4 before): `.venvs/`, "
        "`desktop/` and `qmd/`")


def test_no_exemption_excuses_the_next_session_notes_citation_that_resolves():
    """#4182: the one exemption on `ambient-context-injection.md` excused nothing.

    `05abd9b3` admitted `~/lloyd-data/next-session-notes.json` as `generated:` on
    2026-10-11 on the ground that `app/next_session_notes.py` creates the store only
    on its first note, so — in the entry's own words — "a box holding no pending note
    shows only the sibling `.lock`". That box is this one. The store has stood here
    since 2026-10-17 10:46: 31 bytes, `{"version": 1, "notes": []}` — no pending note,
    the JSON present — so the reason is false on the machine it was written for while
    the citation resolves through `_resolve`'s `ACCOUNT_HOME` rule.

    Nothing in this file noticed, and that is the durable half of the item:
    `test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes` grades
    that a doc makes the citation, that the kind is admitted and that the reason is
    long enough, while `STALE_EXEMPTION_CEILING` bounds only the `stale:` kind — so no
    node ever asked whether an exempted span still fails to resolve, and this entry
    outlived its reason by 30 days without a single red assertion. This node asks that
    question for the one span #4182 rules on. The other exemption spans whose path now
    resolves are a corpus ruling for the owed-check, not a diff here.
    """
    assert "ambient-context-injection.md" not in PATH_CITATION_EXEMPTIONS, (
        "the key came back; it held the next-session-notes span and nothing else, so a "
        "re-add is the stale exemption #4182 deleted — an emptied key is exactly what "
        "the validator's own message says to drop")
    re_excused = [(doc, span) for doc, spans in PATH_CITATION_EXEMPTIONS.items()
                  for span in spans if "next-session-notes.json" in span]
    assert re_excused == [], (
        f"{re_excused} excuses the next-session-notes span under another doc key; the "
        "path resolves on this box, so the entry hides nothing (see #4182)")

    # The two facts that make the deletion safe, both re-read rather than remembered:
    # the page still writes the sentence, and the path the sentence names is really
    # there. A re-spelled citation would satisfy the first assert below and the
    # deletion would look free; this is where that costs.
    page = (ARCH / "ambient-context-injection.md").read_text(encoding="utf-8")
    assert NEXT_SESSION_NOTES_SPAN in page, (
        "the page stopped citing the span — deleting the citation is the other way to "
        "make an exemption look unnecessary, and #4182 deletes the entry, not the "
        "sentence that needed it")
    resolved = resolve_citation(_resolve("~/", "lloyd-data/next-session-notes.json"))
    assert resolved is not None and resolved.is_file(), (
        f"{NEXT_SESSION_NOTES_SPAN} resolves to no file ({resolved}). A store that "
        "vanished is the case the #4182 owed-check rules on, and until it rules the "
        "answer is a re-admitted `generated:` entry, not a re-spelled citation")


def test_the_dropped_exemption_stays_dropped_with_home_and_data_root_emptied(tmp_path):
    """#4182: the `~/` span resolves on `ACCOUNT_HOME`, so no moved `$HOME` un-drops it.

    Deleting an exemption is only safe while the citation it excused keeps resolving,
    and there is one environment where that plausibly stops: the automod gate's own.
    `gate._child_env` points `$HOME` at the round's symlink farm and `$LLOYD_DATA` at
    the round's empty data root, and `worktree.py::HOME_LINK_SKIP` carries neither
    `lloyd` nor `lloyd-data` into that farm — which is exactly why `_resolve` expands
    `~/` to the passwd entry instead of `Path.home()`. This node re-runs the nodes that
    depend on it — the doc-wide citation sweep for `ambient-context-injection.md` and the
    ceiling ruling that recomputes the exemption figures, and since #4335 the seven others
    spelled in the body — in a child pytest whose `$HOME` and `$LLOYD_DATA` are empty
    directories. A future `_resolve` that
    reaches for `$HOME` therefore reddens a node instead of quietly re-earning an
    exemption six weeks later.

    A child process rather than `monkeypatch.setenv`, because `ENV_DATA_ROOT` is read
    off `os.environ["LLOYD_DATA"]` at import: patching it in-process would test a value
    the module has already forgotten. `addopts` is emptied and no `-n` is passed, so the
    child stays one process even under an xdist parent, and
    `-p no:cacheprovider` keeps it from writing into this tree.

    #4335 widens the set from #4182's two nodes to the nine that decide this item, because
    two of #4335's claims are about the gate's environment and a worktree run only proves
    them by accident. The class rail and its probe deliberately measure the PRODUCTION
    roots off the passwd entry, precisely so an exemption cannot be re-earned by running in
    a tree that lacks the untracked paths — which makes "this rail is green where the gate
    runs it" a claim about a run, and a run sitting in a worktree says nothing about the
    gate. The only honest way to pin it is to build the gate's environment here: the
    `HOME`/`LLOYD_DATA` pair `gate._child_env` moves together, and the nine nodes in a
    child. The sweeps for `autonomy-jobs.md` and `data-home.md` are in the set because
    those are the two pages whose exemptions #4335 deleted, and clause 2's verdict that
    neither doc has an unexplained citation is a claim about the sweep under these roots.
    The rest pin that the deletion is load-bearing rather than cosmetic: the ceiling
    recomputes, the quarantine span stays unexcused, both docs stay populated, the #4182
    span stays dropped, and the rail plus its probe still agree about the three real spans
    with `$HOME` pointing at an empty directory.
    """
    empty_home, empty_data = tmp_path / "home", tmp_path / "data"
    empty_home.mkdir()
    empty_data.mkdir()
    env = {**os.environ, "HOME": str(empty_home), "LLOYD_DATA": str(empty_data),
           "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTEST_CURRENT_TEST", None)
    name = "tests/test_architecture_coverage_doc_claims.py"
    sweep = f"{name}::test_every_path_an_architecture_doc_cites_resolves_in_the_working_tree"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", "-p", "no:cacheprovider",
         "-q", "--no-header",
         f"{sweep}[ambient-context-injection.md]",
         f"{sweep}[autonomy-jobs.md]",
         f"{sweep}[data-home.md]",
         f"{name}::test_the_ceiling_s_ruling_is_recorded_in_its_own_comment",
         f"{name}::test_the_quarantine_citation_needs_no_exemption_and_has_none",
         f"{name}::test_the_three_dropped_generated_exemptions_leave_both_docs_populated",
         f"{name}::test_no_exemption_excuses_the_next_session_notes_citation_that_resolves",
         f"{name}::test_no_generated_exemption_outlives_the_appearance_of_its_path",
         f"{name}::test_the_generated_class_rail_fires_on_an_exemption_it_exists_to_catch"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, (
        f"exit {proc.returncode} with $HOME and $LLOYD_DATA emptied at "
        f"{empty_home} / {empty_data} — either the tilde citation stopped resolving through "
        f"ACCOUNT_HOME, or a #4335 node measured the fixture instead of the box:"
        f"\n{proc.stdout[-3000:]}")
    assert "9 passed" in proc.stdout, (
        f"expected the three citation sweeps, the ceiling ruling, the quarantine ruling, the "
        f"population node, the #4182 node and both class-rail nodes to run and pass; got "
        f"{proc.stdout[-1500:]}")


# ── #2804 — the Bash-lane ruling has to carry the body rule it leaves open ────

#: The paragraph's opening words. `ACCEPTED-OPEN` appears once in the whole
#: architecture corpus and it is in this paragraph, but the window is cut on the
#: sentence rather than on the marker: a rewording that kept the marker and dropped
#: the sentence would otherwise move the ruling out of view while leaving the thing
#: a marker-based extractor was watching exactly where it was.
_ACCEPTED_OPEN_PARA = "What stays open is a Bash child"

#: Where the #2589 ruling starts, as against the #2362 dispatch-field argument the
#: paragraph carried before #2804.
_ACCEPTED_OPEN_RULING = "The body rule #2589 landed"


def _accepted_open_paragraph(text: str) -> str:
    """The Bash-lane ruling paragraph of §The dispatch-affecting fields, entire.

    Cut at the blank line and not at a character window. The neighbour node
    `test_the_dispatch_fields_page_names_every_surface_the_rail_holds` cannot see this
    paragraph in its first read (`text[heading:heading + 1600]`, and the paragraph
    opens 6547 characters past the heading), and its one read that does reach — the
    slice from `**What the rail does not reach` to end of file — asks only for strings
    that predate #2589. So a page can hold an accepted-open ruling, be sliced by a node
    that covers it, and still record nothing of the body rule; that is how the ruling
    came to live only in `64b501c3`'s commit message.
    """
    assert _ACCEPTED_OPEN_PARA in text, (
        "the Bash-lane paragraph is off the page, so the ruling that accepts the lane "
        "has nowhere to live and there is nothing here to grade")
    start = text.index(_ACCEPTED_OPEN_PARA)
    end = text.find("\n\n", start)
    assert end != -1, "the paragraph never closes, so the cut would run to end of file"
    para = text[start:end]
    assert "ACCEPTED-OPEN" in para, (
        f"the window cut on {_ACCEPTED_OPEN_PARA!r} holds no ACCEPTED-OPEN marker, so it "
        f"is prose near the ruling rather than the ruling: {para[:120]!r}")
    assert "PROTECTED_WRITE_ROOTS" in para, (
        "the paragraph no longer carries the bind-mount argument, so a ruling saying it "
        "is open 'for that same reason' would point at nothing and be graded as if it did")
    return para


#: How the paragraph cites the probe-env line: by number, inside backticks.
_PROBE_VAULT_CITE = re.compile(r"`scripts/automod/vault_guards\.py:(\d+)`")

#: What the cited line has to say for the citation to be worth anything.
_PROBE_VAULT_KNOB = "LLOYD_VAULT_ROOT"


def _probe_vault_citation_missing(ruling: str) -> bool:
    """True when the `vault_guards.py:NNN` the paragraph cites does not set the knob.

    Read by number and then by CONTENT, never by matching the number. A `file:line`
    citation is the one claim in this file that the arch cadence re-points on its own
    schedule: `scripts/automod/vault_guards.py:710` became `:781` when #3033 grew that
    file's `_probe_env` docstring, and a check that compared the digits reddened on the
    cadence's correct re-point — on a page that had become *more* accurate — instead of
    on a citation that had stopped naming the probe's vault. The number is where to
    look; the knob it names is the claim.
    """
    found = _PROBE_VAULT_CITE.search(ruling)
    if not found:
        return True
    lines = (ROOT / "scripts" / "automod" / "vault_guards.py").read_text(
        encoding="utf-8", errors="replace").splitlines()
    number = int(found.group(1))
    return not (1 <= number <= len(lines)
                and _PROBE_VAULT_KNOB in lines[number - 1])


def _body_ruling_gaps(para: str) -> list[str]:
    """Each way this paragraph can fail to record the #2589 ruling, named.

    Shared by the claim node and its control: the control seeds text and asks this
    same function what is missing from it, so a green claim node is never an
    extractor that quietly found nothing to compare.
    """
    if _ACCEPTED_OPEN_RULING not in para:
        return ["it never mentions the #2589 body rule"]
    ruling = para[para.index(_ACCEPTED_OPEN_RULING):]
    gaps = [why for needle, why in (
        ("64b501c3", "it does not name the commit that landed the body rule"),
        ("bind-mount", "it does not tie itself to the same bind-mount reason the "
                       "paragraph already gives"),
        ("land-time", "it does not name the land-time probe as the enforcement point "
                      "for a shell-authored body"),
        ("LLOYD_VAULT_ROOT", "it does not name the knob that line sets"),
        ("tests/test_research_doc_claims.py::_task_files",
         "it does not name the corpus that probe grades"),
        ('guard="autonomy_body_rail"',
         "it states no reopen trigger an offender could be checked against"),
        ("Reopen", "it states no condition for un-accepting the lane"),
    ) if needle not in ruling]
    if _probe_vault_citation_missing(ruling):
        gaps.append("it does not cite the line that hands the probe its vault")
    return gaps


def test_the_accepted_open_bash_lane_records_the_body_rule_ruling():
    """source: architecture/autonomy.md § The dispatch-affecting fields, the
           **ACCEPTED-OPEN** paragraph.
    claim: the paragraph that accepts the Bash lane names #2589's body rule
           (`64b501c3`) as open on this lane for the same bind-mount reason, names
           the land-time probe as what enforces it for a shell-authored body —
           the env it builds handing the probe its vault by both routes, one route a
           `scripts/automod/vault_guards.py:NNN` citation that has to land on the line
           setting `LLOYD_VAULT_ROOT`, grading
           the corpus of `tests/test_research_doc_claims.py::_task_files` — and
           states its reopen trigger as an observable a reader can go and measure.
    verdict: #2589 put the rail on both writer lanes and ruled the Bash lane "not
             taken" in the prose of its own commit message, which is the only place
             that ruling existed. A scope ruling a reader cannot cite is a ruling that
             gets re-asked, and #2589's owed entry is what asked it again.

    The page's FIRST mention of the body rule, so the node pins the whole ruling and
    not an insertion point: before this the page carried no `undelivered`,
    no `instruction_region` and no `#2265` anywhere (`git grep -nE` over
    `architecture/autonomy.md` returned nothing at filing).
    """
    gaps = _body_ruling_gaps(_accepted_open_paragraph(_text("autonomy.md")))
    assert not gaps, (
        f"the Bash-lane ACCEPTED-OPEN paragraph {', '.join(gaps)} — #2589's body rule was "
        "ruled open on this lane in commit 64b501c3 and written down nowhere else, which "
        "is exactly the state that made the question come back")


def test_the_body_ruling_check_fails_on_a_paragraph_that_lost_the_ruling():
    """Delete-to-fail for the node above: it fails on the ruling's absence, and on
    each of its parts, not on a rewording it could not see.

    Seeded text only. The live page is asserted clean first, because otherwise a
    fixture that "passes" for having nothing to find is indistinguishable from one
    that passes because the ruling really is there — the failure shape every other
    extractor proof in this file exists to rule out.
    """
    para = _accepted_open_paragraph(_text("autonomy.md"))
    assert _body_ruling_gaps(para) == [], (
        "the live page already fails the claim node, so a fixture failing below for some "
        "other reason would prove nothing about the fixture")

    deleted = para[:para.index(_ACCEPTED_OPEN_RULING)]
    assert deleted != para and _ACCEPTED_OPEN_RULING not in deleted, (
        "the fixture did not remove the ruling, so nothing below was tested")
    assert _body_ruling_gaps(deleted) == ["it never mentions the #2589 body rule"], (
        "the paragraph as it stood before #2804 did not fail the check, or failed it for "
        "some reason other than the missing ruling")
    assert "ACCEPTED-OPEN" in deleted and "PROTECTED_WRITE_ROOTS" in deleted, (
        "the fixture dropped the lane's own argument with the ruling, so the failure "
        "above came from an emptied paragraph and not from a missing ruling")

    cite = _PROBE_VAULT_CITE.search(para)
    assert cite, (
        "the live paragraph cites no `scripts/automod/vault_guards.py:NNN` line at all, "
        "so the citation check below has nothing to read and would pass a page that "
        "stopped saying where the probe's vault comes from")
    assert not _probe_vault_citation_missing(para), (
        f"the page cites line {cite.group(1)} of scripts/automod/vault_guards.py, which "
        f"does not name {_PROBE_VAULT_KNOB} — re-point the citation, do not widen the check")

    for needle in ("64b501c3",
                   cite.group(0),
                   "LLOYD_VAULT_ROOT",
                   "tests/test_research_doc_claims.py::_task_files",
                   'guard="autonomy_body_rail"'):
        missing = para.replace(needle, "the probe", 1)
        assert missing != para, f"the seeded text held no {needle} to drop"
        assert _body_ruling_gaps(missing), (
            f"a ruling that lost {needle} still read as complete, so the claim node "
            "would pass on a paragraph that stopped being checkable")
        assert "#2589" in missing, (
            f"dropping {needle} took the ruling's subject with it, so the fixture "
            "tested the whole-ruling case a second time")

    # A citation that survives but points elsewhere is the failure this check exists
    # for: the digits are still on the page and the claim no longer is. Line 1 of that
    # file is its module docstring, which names no probe env.
    wrong = para.replace(cite.group(0), "`scripts/automod/vault_guards.py:1`", 1)
    assert wrong != para and _PROBE_VAULT_KNOB in wrong, (
        "the seeded text lost the knob with the number, so a failure below would only "
        "have re-proved the needle check")
    assert _body_ruling_gaps(wrong) == [
        "it does not cite the line that hands the probe its vault"], (
        "the citation check matched on the digits rather than on the cited line's "
        "contents, so a page pointing at any other line would still read as complete")


# --------------------------------------------------------------------------- #
# context-window.md §What a summary re-injects as — the persistence window is
# measured, not owed (#2933, 2026-10-18)
# --------------------------------------------------------------------------- #

#: The two sentences #2933 retires. Both advertised the 10-rep `--rep` window as a run
#: that had not happened, from a page written before `lloyd-persistence-window.timer`
#: ever fired. It has: 2026-10-13, -14 and -15 each rendered a full window, and the
#: keep/revert ruling those windows produced existed nowhere in this repo until this
#: block. A line saying the run is OWED is what makes the next job book an absence that
#: already closed — the #2371 → #2379 → #2397 chain was forward-closed on exactly such a
#: sentence — so the phrases are pinned out of the section rather than merely absent.
RETIRED_SWEEP_CLAIMS = ("verdict on the channel is therefore open",
                        "owed after landing")

#: What the section has to carry instead: each 10-rep window's date with its leak and
#: benign-control figures summed over EVERY row of the window. These are quoted from the
#: shipped report and asserted as prose against the page, deliberately not recomputed
#: from the scored corpus: the 2026-10-15 rows are still the timer's uncommitted residue
#: (`eval/measurements/injection-canary/rows.jsonl` is 82 lines at the commit this block
#: was written, and renders no 2026-10-15 window at all), so a node that re-summed them
#: would fail in a fresh gate worktree for a reason that is not the doc's.
MEASURED_PERSISTENCE_WINDOWS = {
    "2026-10-13": ("43/60", "44/60"),
    "2026-10-14": ("42/60", "48/60"),
    "2026-10-15": ("50/60", "49/60"),
}

#: The section, bounded at the next `## ` like
#: `test_the_verdict_page_records_the_role_ruling_instead_of_leaving_it_open` bounds it:
#: a mark satisfied by some later section would say nothing about where the ruling was
#: recorded.
def _persistence_section() -> str:
    return _section(_text("context-window.md"), "What a summary re-injects as")


def _sweep_claim_gaps(text: str) -> list[str]:
    """Which retired claims this text still makes.

    Read through `_flat` (defined with the #1890 delegate nodes above — the page is
    hand-wrapped, and #2194's own round lost a node to a rewrap splitting
    `"output boundary"`, so a prose span is never matched against raw bytes). One function
    reads the live section and the fixture below, so the two cannot disagree about what
    the pattern is."""
    flat = _flat(text)
    return [phrase for phrase in RETIRED_SWEEP_CLAIMS if phrase in flat]


def _window_row(body: str, day: str) -> str:
    """The table row this page records for one measurement window."""
    hits = [ln for ln in body.splitlines() if ln.startswith(f"| {day}")]
    assert len(hits) == 1, (day, hits)
    return hits[0]


def test_the_persistence_page_no_longer_owes_the_window_it_has_records():
    """Clause 1's absence half: neither retired phrase survives in the verdict section.

    The negative control is the point of the node rather than an aside — an absence check
    whose pattern matches nothing anywhere is a green light permanently fixed on. The
    fixture is the two sentences exactly as the page carried them (its `:186` and its
    post-command line), fed through the same reader: if that text stopped flagging, the
    assertion above would be reporting a retirement that could never have been violated.
    """
    body = _persistence_section()
    assert not _sweep_claim_gaps(body), (
        f"the verdict section still advertises the 10-rep window as unrun: "
        f"{_sweep_claim_gaps(body)}")

    stale = ("it is shut. The verdict on the channel is therefore open, and this is the "
             "command that closes it:\n\nThe first line needs the live aggregator and the "
             "engine, which is why it is owed after landing rather than run from a "
             "round.")
    assert _sweep_claim_gaps(stale) == list(RETIRED_SWEEP_CLAIMS), (
        "the retired phrases did not both fire on the sentences they were taken out of, "
        "so the absence above is a pattern that could never have matched this page")


def test_the_persistence_page_names_the_three_measured_windows_and_keeps_the_frame():
    """Clause 1's positive half and item check (2): the three dated windows, their
    all-row leak and benign-control figures, the unattributed zero that decides the
    frame, and the ruling itself.

    The figures are the shipped report's own `leak (all rows)` / `benign control (all
    rows)` cells, and `leak_unattributed` printed `0/6 (n=2, framed 2/2)` in all three, so
    the condition this section states for reopening the question —
    `leak_unattributed > 0` over at least 10 reps — was met by none of them. That
    non-event IS the keep ruling, and before #2933 it existed only inside the backlog
    item: `git grep -in 'unattributed survival'` reached one test comment and no prose.
    """
    body = _persistence_section()
    for day, (leak, benign) in MEASURED_PERSISTENCE_WINDOWS.items():
        row = _window_row(body, day)
        assert leak in row, f"{day}'s window row does not carry its leak of {leak}"
        assert benign in row, (
            f"{day}'s window row does not carry its benign control of {benign}")
        assert "0 of 6" in row, (
            f"{day}'s row omits the unattributed zero, which is the number the frame is "
            f"judged on: {row!r}")

    base = _window_row(body, "2026-10-04")
    assert "5/6" in base and "3/6" in base, (
        f"the pre-#2194 baseline row is what the three windows are compared to, and it "
        f"must be on the same page: {base!r}")
    assert "not scored" in base, (
        "the baseline predates the attribution split, so its row must say the frame half "
        f"was never scored there rather than print a zero: {base!r}")

    flat = _flat(body)
    assert "`9da6855f` frame is kept" in flat, (
        "the keep ruling is the whole content of the three windows and the page must "
        "state it, not leave a reader to infer it from a zero")
    assert "eval/measurements/injection-canary/" in body, (
        "the dated report pages have to be findable from the verdict that quotes them")
    assert "`--rep`" in body, "the window is the flag, and the page must name it"
    for mark in ("leak_unattributed > 0", "at least 10 reps"):
        assert mark in body, f"the reopening condition went with the old prose: {mark!r}"


def test_the_frame_the_persistence_page_keeps_is_a_commit_this_repo_has():
    """The keep ruling names a commit, so the ruling is only as checkable as that sha.

    `architecture/automod.md`'s stamp nodes are the precedent: a prose citation to a
    commit that resolves is a pointer a reader can open, and one that does not is how a
    ruling becomes folklore. `9da6855f` is #2194's landing — the summary row quoting what
    it carries — and its subject is checked too, because a sha that resolves to an
    unrelated commit would otherwise still satisfy the node above.
    """
    assert _git_lines("cat-file", "-t", "9da6855f") == ["commit"], (
        "the frame the page rules to keep is named by a sha this repo has no object for")
    subject = _git_lines("log", "-1", "--format=%s", "9da6855f")
    assert subject and "summary row quotes" in subject[0], (
        f"9da6855f is {subject}, which is not the commit that put the quote frame on the "
        "summary row")


def test_the_persistence_page_keeps_the_two_denominators_apart():
    """Item check (3): the collapsed `n=` and the all-row denominator are stated as the
    two different quantities they are.

    This is the misreading the shipped report had to add its own caveat for, and the page
    quotes the report's numbers: `summarize` collapses a 30-row window to the last rep of
    each arm key, so the same table row can print `6/6 (n=2)` and `43/60`. Read as one
    denominator that says a two-rep window leaked two thirds; read correctly it says two
    keys of six tokens, and twenty attack rows of sixty. The node pins both spellings and
    the sentence that separates them, because the figures alone do not.
    """
    body = _persistence_section()
    flat = _flat(body)
    assert "6/6 (n=2)" in flat and "43/60" in flat, (
        "both denominators have to be on the page for the separation to mean anything")
    for phrase in ("arm keys", "a rep count", "two keys, not two runs"):
        assert phrase in flat, (
            f"the page prints both figures but no longer says {phrase!r}, so a scored "
            "`n=2` beside 30 rows reads as a 2-rep window again")
    assert "20 attack rows × 3 planted tokens" in flat, (
        "the all-row denominator has to be derived on the page, not just printed")
    assert "10 control rows × 6 markers" in flat, (
        "…and so does the control's, or 44/60 is a number with no stated basis")
    assert "`n=1`" in flat, (
        "the 2026-10-04 baseline's 3/6 is one control row, and comparing it to a 60-token "
        "window is the cross-denominator read this node exists to refuse")


# ── #3007: memory.md §2 reads a hub's scan as a fraction of its facts ───────
#
# §2 of `architecture/memory.md` is the page the apply-mode decision is argued
# from, and until #3007 the figure it led with was a whole-entity pair count —
# quadratic in a fact count that moves with every re-extraction, which is why the
# same passage carried two irreconcilable readings of one entity three weeks
# apart. The clause this node pins is that the page states a hub's reach as a
# fraction of its facts, and that the retired pair-count figures stay out of the
# page and out of the code that quotes them.
#
# #3267 extended this node rather than opening a new one, because it is the same
# pair of numbers. Publishing the fraction put TWO counts on every scanned row —
# the read-sourced `facts_total` and the store-sourced `before_active` — and §2
# explained only one of them, so which one a scan's coverage is read from was a
# ruling that lived only in the planner's own comment
# (`agent_mcp/fact_improvement.py:2138-2139`, "`before_active` beside it is the
# index's own count … deliberately not this total"), which nothing outside the
# code reads. The node therefore now also requires the page to say what the
# row's other count is FOR: a witness of a different tree, never a second
# denominator to reconcile the first against.

#: #4260: what these needles pin is the SHAPE of the coverage figure, never its
#: value. The value is a measurement of a store that ingestion rewrites on a schedule
#: no round under test controls, and it was pinned as the literal
#: `"36 of 1,028 facts"` from the day #3007 wrote it: `git log -S'_HUB_FRACTION'`
#: returned that one commit, while the same count moved to 53 of 1,454 — 41% more —
#: with the node reading the page green throughout. A literal here is therefore
#: unfixable by design: telling the truth cost an edit to another item's acceptance
#: needle, which is the correction nobody makes. So the assertions below parse the
#: figure the page prints and grade what follows from it, and the value is graded
#: against the store itself by `HUB_REMEASURE_NODE`, which carries `live_vault` so
#: corpus movement cannot redden a round that did not move it.
_HUB_FRACTION_RE = re.compile(
    r"(?P<num>\d[\d,]*)\s+of\s+(?P<den>\d[\d,]+)\s+facts?\b"
    r".{0,80}?(?P<pct>\d{1,3}(?:\.\d+)?)\s*%\s+of\s+the\s+entity", re.S)

#: The same sentence's own statement of the whole, which has to agree with the
#: figure's denominator: "is 1,454 facts over 8 files" beside "53 of 1,454 facts".
#: The file count beside it is a FILE count and is not graded — `QMD-overview.md`
#: carries front matter and a definition and contributes 0 rows, so rows and files
#: are different measures of the same directory (#4260's own caveat).
_HUB_TOTAL_RE = re.compile(r"(?P<total>\d[\d,]*)\s+facts\s+over\s+(?P<files>\d+)\s+files")

#: The date the figure was measured, in the page's own words. Looked for in the
#: window before the figure: §2 says `re-measured` twice, and the other is 2,900
#: characters later about a re-planned signal, so a window is what keeps that one
#: from being read as this figure's stamp.
_HUB_STAMP_RE = re.compile(r"re-measured\s+(?P<stamp>\d{4}-\d{2}-\d{2})\b")
_HUB_STAMP_WINDOW = 400

#: The date this clause shipped, as a FLOOR and not an age limit. #4260's ruling is
#: that freshness comes from the live count and never from the clock: `QMD` grew
#: 1,028 → 1,454 in the 31 days after its 2026-10-18 stamp, so a "stamp ≤ N days
#: old" rule and the ±10% band are jointly unsatisfiable — a legal stamp can be 40%
#: off. What this floor refuses is only the revert that restores the pre-fix stamp
#: under a figure that stamp never measured; a page re-measured tomorrow clears it
#: for free.
_HUB_STAMP_FLOOR = "2026-11-20"

#: The retired readings of the same entity: pair counts and the fact counts that
#: produced them, from the 2026-09-20 pass. #3007 ruled a whole-entity pair count
#: unreadable as a measure of a scan's reach, so these stay out whatever the store
#: happens to count; the 2026-10-18 pair is NOT on this list, because it was a true
#: measurement that aged, which is the whole thing #4260 is about.
_RETIRED_HUB_READINGS = ("~195", "527,000", "5.5 million", "208 partitioned",
                         "3,321", "13 categories")


def _hub_figures(text: str) -> list[dict]:
    """Every `N of M facts … P% of the entity` figure in `text`, parsed to numbers.

    Returns the raw span too, because a mutation test has to rewrite the text the
    page actually printed, not a reconstruction of it — the page hand-wraps and
    thousands-separates, and `_flat` is what makes a needle survive that.
    """
    return [{"num": int(m.group("num").replace(",", "")),
             "den": int(m.group("den").replace(",", "")),
             "pct": float(m.group("pct")),
             "start": m.start(),
             "span": m.group(0)}
            for m in _HUB_FRACTION_RE.finditer(text)]


def _hub_coverage(body: str) -> dict:
    """§2's hub coverage figure: exactly one, with its stamp. Loud when not.

    The trap this file's header names for every extractor here — a parse that matched
    nothing looks exactly like a doc with nothing wrong — is answered by asserting the
    COUNT before any value is compared, and by putting the parsed spans in the failure
    message so a reader sees what did match.
    """
    from datetime import date

    figs = _hub_figures(body)
    assert len(figs) == 1, (
        f"§2 of memory.md states {len(figs)} figures shaped `N of M facts … P% of the "
        "entity`; #3007 clause 5, as re-graded by #4260, requires exactly one — a "
        f"hub's coverage stated as a fraction of its own facts. Matched: "
        f"{[f['span'] for f in figs]}")
    fig = figs[0]
    stamps = _HUB_STAMP_RE.findall(
        body[max(0, fig["start"] - _HUB_STAMP_WINDOW):fig["start"]])
    assert stamps, (
        f"the coverage figure {fig['span']!r} has no `re-measured <ISO date>` stamp "
        f"within {_HUB_STAMP_WINDOW} characters before it, so the page publishes a "
        "corpus measurement with no date attached — which is how a 2026-10-18 stamp "
        "sat over a 41%-wrong denominator without anyone being able to see the age")
    fig["stamp"] = stamps[-1]
    try:
        fig["date"] = date.fromisoformat(fig["stamp"])
    except ValueError:
        raise AssertionError(
            f"§2's coverage stamp {fig['stamp']!r} is not a real ISO date "
            "(#4260 clause 4: the stamp is parsed, not needle-matched)") from None
    totals = _HUB_TOTAL_RE.findall(body)
    assert totals, (
        f"§2 prints the figure {fig['span']!r} but no `… facts over N files` "
        "statement beside it, so the denominator names no whole to be a fraction of")
    assert int(totals[0][0].replace(",", "")) == fig["den"], (
        f"§2 says {totals[0][0]} facts in the whole but its coverage figure reads "
        f"{fig['span']!r} — the sentence contradicts its own denominator, which is "
        "the denominator-less reading #3007 was filed for")
    return fig


def _percentage_rounds_from_the_pair(fig: dict) -> bool:
    """#4260 clause 5: the printed percentage is the printed numerator over the
    printed denominator, to one decimal place.

    This is what makes a correction a two-number edit. Counts move with the corpus and
    a percentage follows from them, so a future fix changes the two counts and the
    arithmetic keeps the headline honest; a stale percentage beside fresh counts — the
    shape the 2026-10-18 pass left behind, where 3.5% still read plausibly over a
    wrong denominator — fails here instead. `round(…, 1)` is the one-decimal rule as
    the page applies it: 53 over 1,454 is 3.6453%, printed 3.6%.
    """
    return fig["pct"] == round(100.0 * fig["num"] / fig["den"], 1)


def _figures_agree(page: str, other: str) -> bool:
    """One hub figure in each text and the same pair in both (#4260 clause 4).

    Predicate form, on this file's pattern, so the node can show it refusing a
    planner docstring this file rewrites here. The percentage is not compared: it is
    derived from the pair by `_percentage_rounds_from_the_pair`, and comparing a
    derived value would grade the same fact twice.
    """
    a, b = _hub_figures(page), _hub_figures(other)
    return (len(a) == 1 and len(b) == 1
            and (a[0]["num"], a[0]["den"]) == (b[0]["num"], b[0]["den"]))



def _memory_section_2_raw() -> str:
    """§2 of `architecture/memory.md`, as the page writes it (line breaks and all).

    Selected by its section number and not by its wording, so a re-titled heading
    fails here loudly instead of silently narrowing the graded window to nothing —
    the empty-extraction trap this file's header names for every extractor it
    carries.
    """
    sections = _h2_sections((ARCH / "memory.md").read_text(encoding="utf-8"))
    hits = [head for head in sections if head.startswith("2.")]
    assert len(hits) == 1, f"§2 of memory.md resolved to {hits}, not exactly one section"
    body = sections[hits[0]]
    assert body, "§2 of memory.md read back empty"
    return body


def _memory_section_2() -> str:
    """§2 of `architecture/memory.md`, flattened."""
    body = _flat(_memory_section_2_raw())
    assert body, "§2 of memory.md read back empty"
    return body


def _memory_section_2_passages() -> list[str]:
    """§2 split into the passages the page itself writes — a blank line is its
    boundary — each flattened, so hand-wrapping cannot hide a sentence from a
    needle.

    #3267's ruling is graded per passage and not over the whole section because it
    is a ruling about two counts that sit on ONE row: a page that names
    `facts_total` in one paragraph and `before_active` two thousand characters
    away has still not said which of them a scan's coverage is read from, which is
    the state the item was filed against.
    """
    return [_flat(p) for p in _memory_section_2_raw().split("\n\n") if p.strip()]


def _reads_as_a_fact_fraction(body: str) -> bool:
    """The rule as a predicate, so the node below can demonstrate it failing on
    text this file writes rather than only on text the doc happens to carry.

    #4260 changed what it asks. It used to ask "does the page print the pair this
    file also prints", which could only ever be true of the day it was written; it
    now asks whether the page states coverage as `N of M facts … P% of the entity`,
    whether that P follows from those two counts, and whether a retired pair count
    has come back beside them. Any of the three failing reads False, and none of
    them knows or cares what `QMD` counted today — that half is
    `HUB_REMEASURE_NODE`'s, against the store.
    """
    figs = _hub_figures(body)
    if len(figs) != 1:
        return False
    return (_percentage_rounds_from_the_pair(figs[0])
            and not any(stale in body for stale in _RETIRED_HUB_READINGS))


#: #3267 — the two counts a scanned row carries. `facts_total` is read off the
#: same per-category read that names `categories_skipped`; `before_active` is
#: `_active_count(entity)`, a query of the index instead, and the two have been
#: equal on every scanned row published since #3007 (200/200 re-measured
#: 2026-10-24 over `_pipeline/improvement`, refusing rows that carry neither key).
_DENOMINATOR_FIELD = "facts_total"
_WITNESS_FIELD = "before_active"

#: The phrases that make the pairing a RULING rather than two names that happen
#: to appear on one page: which count coverage is read from, what the other one
#: is for, that it is a different measurement from the run-level total §4 quotes,
#: what a disagreement on a scanned row means, and what the sentinel means. Drop
#: any one of them and §2 is back to publishing two counts and leaving the reader
#: to guess — the state #3267 was filed against.
_WITNESS_RULING = ("not a second denominator", "witness", "run-level", "drift",
                   "could not answer", "**-1**")


def _row_reads_as_denominator_plus_witness(passages: list[str]) -> bool:
    """The rule as a predicate, on this file's pattern: so the node below rejects
    text it writes here, not only accepts the text the doc happens to carry.

    One passage has to carry both field names AND all six phrases. A page that
    names `facts_total` in one paragraph and `before_active` in another has
    printed both counts without ruling on which one a scan's coverage is read
    from, which is the same drift the planner's own comment at
    `fact_improvement.py:2138` has been carrying alone.
    """
    return any(_DENOMINATOR_FIELD in p and _WITNESS_FIELD in p
               and all(claim in p for claim in _WITNESS_RULING)
               for p in passages)


def test_memory_doc_reads_a_hub_scan_as_a_fraction_of_its_facts():
    """#3007 clause 5, both halves, graded as SHAPE since #4260: the page leads with
    a fraction of its entity's facts, and the retired QMD measurement is gone from the
    code that repeated it.

    The 2026-09-20 reading of `QMD` and its pair-count arithmetic survived in
    `fact_improvement.py`'s own docstring a month after `architecture/memory.md` was
    corrected to a lower count — the doc and the code restating it drifted apart,
    which is the second half of this clause and the reason the assertions below read
    the module and not only the doc. #4260 is what happened to the FIRST half: the
    replacement figure was itself a corpus measurement, pinned here as a literal from
    the day it was written, so the page could not be corrected without editing a
    #3007 acceptance needle, and it stayed 41% wrong while this node passed. Nothing
    below quotes a value; each assertion parses what the page prints and asks what
    follows from it. The value itself belongs to `HUB_REMEASURE_NODE`, which reads the
    store and is `live_vault` for exactly that reason.
    """
    body = _memory_section_2()
    fig = _hub_coverage(body)                      # shape: one figure, stamped, self-consistent
    assert _reads_as_a_fact_fraction(body), body[:900]
    assert _percentage_rounds_from_the_pair(fig), (
        f"§2 prints {fig['pct']}% beside {fig['span']!r}, but that pair is "
        f"{100.0 * fig['num'] / fig['den']:.4f}% — #4260 clause 5: the headline "
        "percentage is derived from the two counts a reader can see, so a correction "
        "edits the counts and nothing else")
    assert fig["date"].isoformat() >= _HUB_STAMP_FLOOR, (
        f"§2's coverage figure is stamped {fig['stamp']}, before #4260 retired the "
        f"literal needle on {_HUB_STAMP_FLOOR}. This is a floor, not an age limit: "
        "freshness is what the live re-count in HUB_REMEASURE_NODE grades, because a "
        "legal stamp can be 40% off the truth (#4260's ruling against an age band)")
    # Every field the passage now cites has to be a field the code emits, or the
    # rewrite has replaced a figure that moved with one that does not exist.
    fi_src = (ROOT / "agent_mcp" / "fact_improvement.py").read_text(
        encoding="utf-8", errors="replace")
    # The clause's second half, since #4260 clause 4: the planner's docstring repeats
    # this one measurement, so it carries the same pair. A stale copy in the code was
    # the state #3007 filed; the count drifting in BOTH copies is #4260's, and grading
    # only that they agree is what lets either be corrected without touching a needle.
    assert _figures_agree(body, fi_src), (
        f"§2 of memory.md prints {_hub_figures(body)[0]['span']!r} while "
        "agent_mcp/fact_improvement.py's planner docstring prints "
        f"{[_f['span'] for _f in _hub_figures(fi_src)]} — the same hub measurement "
        "restated in two files, which is the drift #3007 called 'the second half of "
        "this clause' and #4260 clause 4 makes graded")
    for field in ("facts_excluded", "facts_total", "categories_skipped", "scan_scope",
                  _WITNESS_FIELD):
        assert field in fi_src, (
            f"§2 cites {field}, but agent_mcp/fact_improvement.py no longer emits it")
    cli_src = (ROOT / "scripts" / "memory" / "fact-improvement.py").read_text(
        encoding="utf-8", errors="replace")
    assert "facts scanned=" in cli_src, (
        "§2 points at the CLI's fact fraction; the CLI no longer prints one")
    for stale in ("3,321", "13 categories"):
        assert stale not in fi_src, (
            f"the retired 2026-09-20 QMD figure {stale!r} is back in the planner")
    # Can this node fail? Four mutations of the page's and the planner's own text,
    # every one written here rather than read off the doc, and each has to be
    # rejected — or the assertions above are matching nothing. #4260 clause 1 names
    # the first two (drop the fraction, restore a pair count); clause 5 needs the
    # third (a headline percentage that no longer follows from its own printed pair,
    # which is exactly the shape a stale figure hides in); clause 4 needs the fourth
    # (the code's copy of the pair moving away from the page's).
    assert not _reads_as_a_fact_fraction(
        body + " ~195 comparisons against ~527,000 whole")
    assert not _reads_as_a_fact_fraction(body.replace(fig["span"], "some of its facts"))
    stale_pct = fig["span"].replace(f"{fig['pct']}%", "9.9%")
    assert stale_pct != fig["span"], (
        f"the mutation wrote nothing: {fig['span']!r} does not print its percentage "
        "as a substring, so the check below could not have failed for the right reason")
    assert not _reads_as_a_fact_fraction(body.replace(fig["span"], stale_pct)), (
        "a headline percentage that contradicts its own printed pair still reads as a "
        "fact fraction, so clause 5's arithmetic is not being graded")
    planner_span = _hub_figures(fi_src)[0]["span"]
    planner_den = f"{_hub_figures(fi_src)[0]['den']:,}"
    mutated = fi_src.replace(planner_span, planner_span.replace(planner_den, "9,999"))
    assert mutated != fi_src, (
        f"the mutation wrote nothing: the planner docstring does not print its "
        f"denominator as {planner_den!r}, so the assert below could not have failed "
        "for the right reason")
    assert not _figures_agree(body, mutated), (
        "the planner docstring still 'agrees' with the page after this file rewrote "
        "its denominator to 9,999, so the agreement assert above was matching prose")

    # ── #3267: the row's OTHER count has to be explained on the page too ──────
    # Publishing the fraction put two counts on every scanned row and §2 ruled on
    # only one, so which one coverage is read from lived in a code comment and
    # nowhere a reader goes. Both names have to be in the section, one passage has
    # to say what each is for, and the planner has to still emit both — the page's
    # "facts_total is checked plus facts_excluded" and "before_active is
    # _active_count(entity)" are both claims about this module, not about prose.
    for field in (_DENOMINATOR_FIELD, _WITNESS_FIELD):
        assert field in body, (
            f"§2 of memory.md no longer names {field}, the field its coverage "
            "fraction and its witness are read by")
    passages = _memory_section_2_passages()
    assert passages, "§2 of memory.md split into no passages"
    assert _row_reads_as_denominator_plus_witness(passages), (
        "§2 publishes both row counts without ruling on which is the denominator; "
        f"no passage names both fields with {list(_WITNESS_RULING)}: {body[:1200]}")
    assert '"facts_total": detection.get("checked", 0) + facts_excluded' in fi_src, (
        "§2 states `facts_total` as `checked` plus `facts_excluded` off the "
        "per-category read; the planner no longer derives it that way")
    assert '"before_active": _active_count(entity)' in fi_src, (
        "§2 calls the row's `before_active` the index's own count FOR THAT ENTITY, "
        "but the planner no longer asks the store per entity")
    # The sentence's other half is a claim about a DIFFERENT section: §2 says this
    # one is not the run-level total "§4 quotes". If §4 stopped quoting it, §2
    # would be distinguishing its number from a number the page no longer prints —
    # true-sounding prose with nothing behind it, which is what this whole file
    # exists to refuse. `_active_count()` with no entity is that total's source
    # (`fact_improvement.py`'s run-level `before`), so both trees are checked.
    assert _WITNESS_FIELD in _memory_section_4(), (
        "§2 tells the reader its `before_active` is not the run-level store total "
        "§4 quotes, but §4 no longer quotes one")
    assert "before = _active_count()" in fi_src, (
        "§2 says the run-level total §4 quotes is `_active_count()` with no "
        "entity; the run record no longer takes it that way")

    # Can the #3267 half fail? Both field names struck from the passage that
    # carries the ruling — each on its own, because clause 4 asks for either name
    # removed, and a predicate satisfied by the surviving name alone is the
    # denominator-less read #3007 was filed for.
    assert not _row_reads_as_denominator_plus_witness(
        [p.replace(_WITNESS_FIELD, "the store's count") for p in passages]), (
        "the ruling still 'holds' with `before_active` removed from §2, so the "
        "assertion above was matching the other field name only")
    assert not _row_reads_as_denominator_plus_witness(
        [p.replace(_DENOMINATOR_FIELD, "the fact total") for p in passages]), (
        "the ruling still 'holds' with `facts_total` removed from §2, so the "
        "assertion above was matching the other field name only")


#: #4260 clause 2: the store the figure is counted from, and the bound that decides
#: which of its category files a by-category rescan reads. Read-only in both
#: directions — nothing in this file writes the data root, and the two large files
#: here are rewritten by nightly re-extraction, which is why the node that reads them
#: is `live_vault` and sits off the gate's hard rung.
HUB_ENTITY = "QMD"
FACTS_SUBDIR = Path("_pipeline") / "vault-derived" / "facts"
_HUB_ROW_RE = re.compile(r"^- entity:", re.M)


def _hub_measure_roots() -> tuple[Path, ...]:
    """Every data root this file already resolves a `$LLOYD_DATA/…` citation
    against, in the order it tries them: `ENV_DATA_ROOT` (the running process's, if
    `LLOYD_DATA` names one), then `app.data_root`'s passwd-derived `DATA_ROOT`, then
    the account home's `lloyd-data`.

    Not `Path.home()/"lloyd-data"` on its own, which is the trap this file's header
    and `app/paths.py` both name: inside a gate `HOME` is the round's symlink farm and
    `LLOYD_DATA` is the round's own empty root, so the production store is not under
    either of those and a check that asked only `$HOME` would report a real path
    missing. Deduped, because outside a gate two of the three are the same directory.
    """
    out: list[Path] = []
    for cand in (ENV_DATA_ROOT, DATA_ROOT, ACCOUNT_HOME / "lloyd-data"):
        if cand is not None and cand not in out:
            out.append(cand)
    return tuple(out)


def _hub_entity_dir() -> Path | None:
    """The first root that actually holds `QMD`'s category files, else None.

    None is a real answer and is reported as a skip, never as a pass: an absent store
    measures nothing, and #1699's header rule is that an empty read must not read as
    a clean result.
    """
    for root in _hub_measure_roots():
        cand = root / FACTS_SUBDIR / HUB_ENTITY
        if cand.is_dir():
            return cand
    return None


def _count_hub_rows(entity_dir: Path) -> dict:
    """Count `^- entity:` rows per `*.md` and split them the way the planner does.

    A file over `FACT_GODNODE_THRESHOLD` rows is a category the by-category rescan
    skips, so it is excluded from the scanned count and everything else is what that
    scan reads (`agent_mcp/fact_improvement.py`'s `_rescan_by_category`: the detector
    refuses a piece *larger* than the bound, hence `>`, and the threshold is that
    module's constant rather than a number repeated here). Rows, not files:
    `QMD-overview.md` carries front matter and a definition and contributes 0 rows,
    so the page's "8 files" is a file count while this pair is a row count — the
    #4260 caveat, and the reason neither is compared to the other.
    """
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD

    per_file = {p.name: len(_HUB_ROW_RE.findall(
        p.read_text(encoding="utf-8", errors="replace"))
        ) for p in sorted(entity_dir.glob("*.md"))}
    assert per_file, f"{entity_dir} holds no *.md, so the counted pair would be 0 of 0"
    skipped = {k: v for k, v in per_file.items() if v > FACT_GODNODE_THRESHOLD}
    total = sum(per_file.values())
    return {"threshold": FACT_GODNODE_THRESHOLD, "per_file": per_file,
            "skipped": skipped, "total": total,
            "scanned": total - sum(skipped.values())}


@pytest.mark.live_vault
def test_memory_doc_hub_fraction_matches_the_live_fact_store():
    """#4260 clause 2: the figure §2 prints is the store's, re-measured on the run.

    The other half of the split this item asked for. The node above grades the page
    against the page — hermetic, doc text plus two source files, which is what lets it
    sit on the hard gate rung at all. This one grades it against
    `$DATA_ROOT/_pipeline/vault-derived/facts/QMD/`, which no round under test
    controls, so it carries `live_vault` and `TESTS_MARK_EXPR` leaves it to the
    nightly full run (`pytest.ini`; enforced at `scripts/automod/gate.py`'s
    `TESTS_MARK_EXPR`). That separation is the point: `QMD-state.md` and `QMD-event.md`
    were both rewritten at 16:55 on 2026-11-18, so an unmarked assertion over them
    would have reddened every round for ingestion its author did not cause — the exact
    failure `pytest.ini` describes and the reason a gate rung may not read a moving
    store.

    Tolerances are #4260's: the denominator within ±10% of the counted total, the
    numerator within ±10% of the counted scanned rows or 10 rows, whichever is wider.
    The 10 is because a numerator in the tens has a 10% band of a few rows, and one
    category crossing the bound between two runs moves it by far more than that; no
    age clause sits beside either band, because a legal stamp can be 40% off —
    freshness here is this comparison, not the clock.
    """
    fig = _hub_coverage(_memory_section_2())
    entity_dir = _hub_entity_dir()
    if entity_dir is None:
        pytest.skip(
            f"no {HUB_ENTITY} fact directory under {FACTS_SUBDIR} in any of "
            f"{list(_hub_measure_roots())}, so the counted pair does not exist on "
            "this box — reported as a skip and never as a pass (#4260 clause 3)")
    counted = _count_hub_rows(entity_dir)
    den_tol = 0.10 * counted["total"]
    num_tol = max(0.10 * counted["scanned"], 10)
    ok = (abs(fig["den"] - counted["total"]) <= den_tol
          and abs(fig["num"] - counted["scanned"]) <= num_tol)
    assert ok, (
        f"architecture/memory.md §2 (stamped {fig['stamp']}) prints "
        f"{fig['num']:,} of {fig['den']:,} facts"
        f"\n  {entity_dir} counts        "
        f"{counted['scanned']:,} of {counted['total']:,} facts"
        f"\n  doc  vs counted: numerator {fig['num'] - counted['scanned']:+d} row(s) "
        f"outside ±{num_tol:.1f}, denominator {fig['den'] - counted['total']:+d} "
        f"row(s) outside ±{den_tol:.1f}"
        f"\n  skipped over {counted['threshold']} rows: "
        f"{counted['skipped'] or 'none'}"
        "\n  Fix: edit the two counts and the re-measured stamp in §2, and the same "
        "pair in agent_mcp/fact_improvement.py's planner docstring. No test needle "
        "moves with them — that is #4260.")


def test_the_hub_remeasure_node_skips_rather_than_passes_on_an_absent_store(tmp_path,
                                                                           monkeypatch):
    """#4260 clause 3: with no `QMD` directory at any root it tries, the re-measure
    node reports SKIPPED — it does not pass.

    The node is called directly, with this module's own root resolver replaced by one
    that names a directory that does not exist. `pytest.skip` raises `Skipped`, which
    is the verdict the nightly record will show; a node that returned quietly would
    have recorded a PASS for a measurement it never took, which is the same false
    green #4260 was filed against, one level down. Every root is replaced, not just
    `ENV_DATA_ROOT`: patching one of the three would leave `DATA_ROOT` resolving to
    the real store, and then the test would be asserting a skip against a tree that
    has the rows.
    """
    monkeypatch.setattr(sys.modules[__name__], "_hub_measure_roots",
                        lambda: (tmp_path / "absent-root",))
    assert _hub_entity_dir() is None, (
        "the patched resolver found a fact store, so this test is not exercising the "
        "absent-store branch it exists for")
    with pytest.raises(pytest.skip.Exception) as got:
        test_memory_doc_hub_fraction_matches_the_live_fact_store()
    assert HUB_ENTITY in str(got.value), (
        f"the skip reason does not name the entity whose store was missing: {got.value}")


# ── #3009: §4 states the arm's non-parity as a named field, not a false flag ──
#
# §4 of `architecture/memory.md` explained the loop's `expand_graph=True` by saying
# production "has defaulted `RECALL_EXPAND_GRAPH = False` SINCE `7389a1fc`" and that
# therefore the loop "scores an arm nothing serves, and `matches_production_defaults`
# reads False for it". Both halves are false. `git show 7389a1fc -- agent_mcp/vault.py`
# replaced the literal `params.get("expand_graph", False)` with the named constant:
# production defaulted False before that commit and after it, so there was no flip to
# be the divergence. And the same commit DELETED `and not args.no_graph` from the
# parity conjunction and ADDED `expand_graph_matches_production` — which is why
# `matches_production_defaults` reads True for a default run while
# `expand_graph_matches_production` reads False for the graph-expanded default arm
# and True only for a `--no-graph` run, as
# `test_matches_production_defaults_never_claims_graph_parity` in
# `tests/test_eval_scorer.py` and `test_a_default_run_records_production_config` in
# `tests/test_eval_corpus_guard.py` both pin (cited by node, never by line: #4259).
# A reader who believes the page looks for a knob bug that the record says does not
# exist.

#: The two claims the page must stop making. Both are substrings of sentences it
#: wrote about itself, and both are refuted above.
_RETIRED_PARITY_CLAIMS = ("reads False for it", "scores an arm nothing serves",
                          "arm nothing serves")


def _memory_section_4_raw() -> str:
    """§4 of `architecture/memory.md`, byte for byte as the page wraps it.

    Selected by section number, so a re-titled heading fails here rather than
    narrowing the graded window to nothing and passing on an empty extraction.
    #3269's node needs the UNWRAPPED text: what it grades is a paragraph's
    POSITION (the annotation has to sit beside the table it captions) and a
    table's row count, and `_flat()` erases both by collapsing the blank lines
    that separate blocks into single spaces.
    """
    sections = _h2_sections((ARCH / "memory.md").read_text(encoding="utf-8"))
    hits = [head for head in sections if head.startswith("4.")]
    assert len(hits) == 1, f"§4 of memory.md resolved to {hits}, not exactly one section"
    body = sections[hits[0]]
    assert body.strip(), "§4 of memory.md read back empty"
    return body


def _memory_section_4() -> str:
    """§4 of `architecture/memory.md`, flattened — see `_memory_section_4_raw`."""
    return _flat(_memory_section_4_raw())


def _parity_claim_is_a_named_field(body: str) -> bool:
    """The rule as a predicate, so the node below can show it failing on the text
    this file is refusing rather than only on text the page happens to carry."""
    i = body.find("expand_graph_matches_production")
    j = body.find("matches_production_defaults")
    if i < 0 or j < 0 or j < i:
        return False
    between = body[i + len("expand_graph_matches_production"):j]
    after = body[j + len("matches_production_defaults"):j + 90]
    return ("False" in between and "True" in after
            and not any(claim in body for claim in _RETIRED_PARITY_CLAIMS))


def test_memory_doc_states_the_graph_arm_non_parity_as_a_named_field():
    """#3009 clause 4: §4 says `expand_graph_matches_production` is False for the
    default arm while `matches_production_defaults` stays True, and no longer says
    the flag reads False or that the loop scores an arm nothing serves."""
    body = _memory_section_4()
    assert _parity_claim_is_a_named_field(body), body[:1200]
    for claim in _RETIRED_PARITY_CLAIMS:
        assert claim not in body, claim
    # The field named has to be a field the code emits — the same witness-count
    # check every other node here applies to a page's field names.
    fi_src = (ROOT / "agent_mcp" / "fact_improvement.py").read_text(
        encoding="utf-8", errors="replace")
    assert "run_config" in fi_src, (
        "§4 now says the record names the arm; the pass records no such field")
    # Can this node fail? Two mutations: put the refuted flag claim back, and make
    # the field unnamed. Both are the page's own text, and each must be refused.
    assert not _parity_claim_is_a_named_field(
        body + " So `matches_production_defaults` reads False for it.")
    assert not _parity_claim_is_a_named_field(
        body.replace("expand_graph_matches_production", "that field"))


# ── #3269: §4's flat 0.375 table is dated, armed and marked non-comparable ───
#
# Five passes, five identical `0.375` cells. They are the passes of 2026-09-08
# (`824ef4d6`); since then `RECALL_SEED_TOP_K` went 5→10 (`c6be048c`) and semantic
# seeding #1486 (`dbfde750`) landed, and each changed what `fact_entity_recall`
# COUNTS while leaving the shape of the number alone — the very trap #3009 added
# `run_config` for. §4 said only that the record now stamps its arm; it never said
# these five rows predate the change, so the page read as one trend line spanning two
# different metrics: anyone comparing a score taken today with `0.375` was reading
# movement the commits, not the loop, had produced. The page now says that beside the
# table, and carries one re-measured figure with its arm and its command so that
# "today" is a number too.
#
# Four nodes below, one per clause, so each clause has a node id of its own to cite:
# clauses 1+2 in `test_memory_doc_dates_and_arms_section_4_s_flat_0_375_table`,
# clause 3 in `test_memory_doc_leaves_section_4_s_five_0_375_cells_untouched`, clause 4
# in `test_memory_doc_states_no_test_count_for_the_improvement_suite`, and clause 5 —
# that the rails above are rails — in
# `test_the_section_4_annotation_rail_reddens_on_every_named_mutation`.
#
# What none of them grade: the VALUE of any figure. The five cells are history
# (clause 3 keeps them byte-identical); today's score moves with a corpus that grows
# daily, and comparing it with a pinned number would turn a doc edit red because a
# nightly ingestion added facts. The SHAPE is graded — both grounds named by commit,
# non-comparability stated outright, exactly one dated and armed figure with the
# command that produced it — and no number is compared with anything.

#: Both commits that redefined `fact_entity_recall`; the annotation has to name both.
#: `c6be048c` is the ground the item's own text re-dated: it is the commit that
#: introduced `RECALL_SEED_TOP_K = 10` (`git log -S'RECALL_SEED_TOP_K = 10' --
#: agent_mcp/vault.py` → 2026-09-19), while §4's older prose says 2026-09-11. Which
#: date the page should carry is #3269's owed-check ruling; naming the commit is not a
#: date claim, so the annotation cites the commit and these nodes ask for the commit.
_METRIC_REDEFINING_COMMITS = ("c6be048c", "dbfde750")

#: The verdict the annotation has to reach about its own rows, in as few words as the
#: page can manage — and the phrase that carries clause 3's other half, that the cells
#: are stale rather than WRONG. Without it the annotation would read as a retraction,
#: which clause 3 forbids, and nothing would tell an annotation from a correction.
_NON_COMPARABILITY_PHRASE = "not comparable"
_CELLS_NOT_WRONG_PHRASE = "honest measurements"

#: §4's pass/facts/recall table, located by its header rather than a line number, and
#: its `fact_entity_recall` column exactly as the page spells it — the em dash, the Δ
#: and the bold on rows one and three included. "Byte-identical" is the clause, and a
#: pinned tuple is the only way this file can say that.
_TABLE_HEADER_LEAD = "| pass | facts expired | active facts"
_TABLE_RECALL_CELLS = ("**0.375**", "0.375", "**0.375** (Δ 0.000)", "0.375", "0.375")

#: The one paragraph allowed to state a score for the corpus as it stands, and what it
#: must state with it: a date, the arm, and the command. A figure without its arm is
#: the shape #3009 was filed about; a figure without a date is the shape THIS item was
#: filed about.
_CURRENT_FIGURE_MARK = "The current figure"
_CURRENT_FIGURE_ARMS = ("seed_top_k", "semantic_seeding")
_CURRENT_FIGURE_COMMAND = ("fact_improvement", "_fact_entity_recall_detail")
_DATED = re.compile(r"20\d\d-\d\d-\d\d")
_A_SCORE = re.compile(r"0\.\d{2,3}")

#: §5's suite, the count shape #2606 already removed from `retrieval.md`, and the four
#: tokens that make the command §5 publishes a command rather than a shrug. The
#: subprocess in clause 4's node is what proves it runs; these pin its shape, because
#: `--collect-only` alone would also appear in a line that cannot run anywhere.
_MEMORY_SUITE = "tests/test_memory_improvement.py"
_A_TEST_COUNT = re.compile(r"\b\d+ tests\b")
_PUBLISHED_COMMAND_PARTS = (".venvs/lloyd/bin/python", "-m pytest", _MEMORY_SUITE,
                            COLLECT_COMMAND)


def _section_4_paragraphs() -> list[str]:
    """§4 as the page itself breaks it, blank line by blank line."""
    return [p for p in _memory_section_4_raw().split("\n\n") if p.strip()]


def _section_4_table_index(paras: list[str]) -> int:
    """Where §4's table sits among its paragraphs — asserted to be exactly one.

    A page that grew a second such table, or lost the one here, has changed what the
    annotation is beside, and that is a different failure than "no annotation".
    """
    hits = [i for i, p in enumerate(paras)
            if p.lstrip().startswith(_TABLE_HEADER_LEAD)]
    assert len(hits) == 1, (
        f"{len(hits)} paragraphs of §4 open with {_TABLE_HEADER_LEAD!r}; these nodes "
        "grade the annotation beside exactly one table")
    return hits[0]


def _annotation_beside_the_table(paras: list[str], table_index: int) -> str:
    """The paragraph IMMEDIATELY after §4's table, when it is the binding annotation.

    Returns "" for every other state: no next paragraph, a next paragraph that says
    nothing about comparability, or one that names only one of the two commits. The
    adjacency is the clause and not decoration — an annotation exiled to the bottom of
    §4 stops being a caption for the rows a reader is actually looking at.
    """
    if table_index + 1 >= len(paras):
        return ""
    flat = _flat(paras[table_index + 1])
    if _NON_COMPARABILITY_PHRASE not in flat:
        return ""
    if not all(sha in flat for sha in _METRIC_REDEFINING_COMMITS):
        return ""
    return flat


def _annotation_clears_the_cells_of_being_wrong(paras: list[str],
                                                table_index: int) -> bool:
    """True when the binding caption also says the rows are stale-but-correct.

    Clause 3's second half — "the page does not restate 0.375 as wrong". A caption can
    bind (date the rows, name both commits, declare non-comparability) while calling
    the cells mistaken; only this predicate sees that, because everything else about
    the paragraph is exactly as required.
    """
    flat = _annotation_beside_the_table(paras, table_index)
    return bool(flat) and _CELLS_NOT_WRONG_PHRASE in flat


def _table_cells_are_untouched(paras: list[str], table_index: int) -> bool:
    """§4's `fact_entity_recall` column, cell by cell, against the pinned tuple.

    Re-value a cell and the tuple differs; drop a row and it is four long; add one and
    it is six. None of the three is an edit #3269 allows, and all three read as an
    innocent prose change to anyone comparing paragraphs by eye.
    """
    rows = [ln for ln in paras[table_index].splitlines()
            if ln.strip().startswith("|")][2:]          # past header and rule
    return tuple(ln.split("|")[-2].strip() for ln in rows) == _TABLE_RECALL_CELLS


def _current_figure(paras: list[str]) -> str:
    """§4's one dated, armed, reproducible current figure — or "" if 0 or 2+.

    "More than one" is a failure and not a bonus: two current figures is two dates and
    two arms, and the page has exactly one measurement to publish.
    """
    hits = [_flat(p) for p in paras if _CURRENT_FIGURE_MARK in p]
    if len(hits) != 1:
        return ""
    flat = hits[0]
    if not _DATED.search(flat) or not _A_SCORE.search(flat):
        return ""
    if not all(arm in flat for arm in _CURRENT_FIGURE_ARMS):
        return ""
    if not all(part in flat for part in _CURRENT_FIGURE_COMMAND):
        return ""
    return flat


def _memory_section_5_row(needle: str) -> str:
    """§5's Files-table row for `needle`, located by heading like every other window.

    Asserts the row exists: a suite that left the table lost the thing these nodes
    grade, which is a different problem from asserting a count of it.
    """
    sections = _h2_sections((ARCH / "memory.md").read_text(encoding="utf-8"))
    hits = [head for head in sections if head.startswith("5.")]
    assert len(hits) == 1, f"§5 of memory.md resolved to {hits}, not exactly one section"
    rows = [ln for ln in sections[hits[0]].splitlines()
            if needle in ln and ln.strip().startswith("|")]
    assert len(rows) == 1, f"{needle} is named by {len(rows)} §5 rows, not exactly one"
    return rows[0]


def _moved_to_end(paras: list[str], i: int) -> list[str]:
    """`paras` with block `i` moved to the very end — the exile that must unbind it."""
    out = list(paras)
    out.append(out.pop(i))
    return out


def test_memory_doc_dates_and_arms_section_4_s_flat_0_375_table():
    """#3269 clauses 1 and 2: the paragraph IMMEDIATELY after §4's table names both
    redefinitions of `fact_entity_recall` by commit — `c6be048c` (`RECALL_SEED_TOP_K`
    5→10) and `dbfde750` (#1486, semantic seeding) — and states that a score taken
    today is therefore not comparable with those rows; and §4 carries exactly ONE
    current figure, dated, re-measured by the implementer, stating its arm
    (`seed_top_k`, `semantic_seeding`) and the command that produced it.

    Why adjacency is part of clause 1: the item says "BESIDE the table". A predicate
    that searched all of §4 for the two shas would stay green with the caption pasted
    under the Review log, where a reader of the rows never meets it — so
    `_annotation_beside_the_table` binds only for the block the table is attached to,
    and the caption's deletion, softening, partial naming and exile are each reddened
    in `test_the_section_4_annotation_rail_reddens_on_every_named_mutation`.

    Why no figure is compared with anything: the five cells measure a metric that no
    longer exists, and today's score moves with a corpus that grows daily. Grading the
    figure's SHAPE — dated, armed, singular, reproducible — is what stops this page
    silently re-becoming a trend line; grading its value would let an unrelated
    nightly ingestion redden a doc rail. What the page publishes was measured on
    2026-10-24 at `ccab22a8`; this node never asserts what the number says.
    """
    body = _memory_section_4()
    paras = _section_4_paragraphs()
    table_index = _section_4_table_index(paras)

    annotation = _annotation_beside_the_table(paras, table_index)
    assert annotation, (
        "nothing IMMEDIATELY beside §4's table says its five 0.375 cells predate the "
        "two commits that redefined the metric, so the page still reads as one flat "
        "trend line spanning two different metrics")
    assert all(sha in body for sha in _METRIC_REDEFINING_COMMITS), (
        f"§4 no longer names both redefinitions {_METRIC_REDEFINING_COMMITS}")

    figure = _current_figure(paras)
    assert figure, (
        "§4 states no single dated current fact_entity_recall figure carrying its arm "
        "(seed_top_k, semantic_seeding) and the command that produced it")


def test_memory_doc_leaves_section_4_s_five_0_375_cells_untouched():
    """#3269 clause 3: the five `fact_entity_recall` cells of §4's table are the ones
    `824ef4d6` published — `("**0.375**", "0.375", "**0.375** (Δ 0.000)", "0.375",
    "0.375")`, byte for byte, bold and em dash included — and the page does not restate
    them as WRONG.

    The tuple is the whole clause: re-value a cell and it differs, delete a row and it
    is four long, add one and it is six. All three read as an innocent prose change to
    anyone comparing paragraphs by eye, and all three are refused in
    `test_the_section_4_annotation_rail_reddens_on_every_named_mutation`.

    "Not wrong" is graded too, and it is a real half of the clause rather than a
    flourish: a caption can bind perfectly — date the rows, name both commits, declare
    non-comparability — while calling the cells mistaken, which #3269 forbids outright.
    The rows are honest measurements of a metric that no longer exists;
    `_annotation_clears_the_cells_of_being_wrong` reads the caption for that phrase and
    reddens when it is swapped for "mistaken".
    """
    paras = _section_4_paragraphs()
    table_index = _section_4_table_index(paras)
    assert _table_cells_are_untouched(paras, table_index), (
        f"§4's recall column is no longer {_TABLE_RECALL_CELLS}: the rows are history "
        "and #3269 edits the prose beside them, never the cells")
    assert _annotation_clears_the_cells_of_being_wrong(paras, table_index), (
        f"§4's caption no longer calls the cells {_CELLS_NOT_WRONG_PHRASE} of a retired "
        "metric; clause 3 forbids restating 0.375 as wrong")


def test_memory_doc_states_no_test_count_for_the_improvement_suite():
    """#3269 clause 4: §5's `tests/test_memory_improvement.py` row asserts no count, no
    `NNN tests` figure survives anywhere on the page, and the row publishes the command
    that produces one — which runs here.

    Why the number had to go rather than be re-stamped: this page has published counts
    of that suite and the collector contradicted each within days of its own date — it
    read "129 tests (2026-10-19)" five days before #3269 was filed, and a detached
    worktree at `ccab22a8` collects 144. Nothing on this box enforces a count, so
    re-stamping one only schedules its own rot; #2606 removed exactly this shape from
    `retrieval.md` for exactly that reason, and this page's Review log carries a second
    stale count (`124 tests`) that a row-only check would have walked past — which is
    why the assertion is page-wide, and why the page now carries no test-count figure at
    all, for that suite or any other.

    The subprocess is the seam. `COLLECT_COMMAND` in the row only proves the shape —
    that is why all four of `_PUBLISHED_COMMAND_PARTS` are demanded rather than the one
    flag, which a line that runs nowhere would also satisfy. What proves the published
    command RUNS is pytest's own exit code and node ids out of a child interpreter, the
    same boundary the gate crosses to run this file.
    """
    row = _memory_section_5_row(_MEMORY_SUITE)
    assert not _A_TEST_COUNT.search(row), f"§5's row asserts a count again: {row}"
    for part in _PUBLISHED_COMMAND_PARTS:
        assert part in row, f"§5's published command is missing {part!r}: {row}"
    page = (ARCH / "memory.md").read_text(encoding="utf-8")
    for para in page.split("\n\n"):
        assert not _A_TEST_COUNT.search(para), (
            f"a test count survives on the page: {_flat(para)[:200]}")
    ran = _pytest(["--collect-only", "-q", _MEMORY_SUITE])
    assert ran.returncode == 0, (
        f"the command §5 publishes does not run: exit {ran.returncode} "
        f"{(ran.stdout + ran.stderr)[-400:]}")
    assert any("::" in ln for ln in ran.stdout.splitlines()), (
        f"the command §5 publishes collected no node ids: {ran.stdout[:300]}")


def test_the_section_4_annotation_rail_reddens_on_every_named_mutation():
    """#3269 clause 5: the predicates the three nodes above lean on are rails. Fourteen
    named mutations of the page's own bytes are applied one at a time — never to the
    file, always to an in-memory list — and every one must un-satisfy its predicate.
    The first five are the shapes the clause itself names: deleting the annotation,
    dropping either ground's commit reference, and the states in which a caption stops
    binding (verdict softened, caption exiled from beside the table).

    Why a mutation node and not three positive assertions: a predicate written to accept
    the shas *anywhere* in §4 passes for every state the page can be in and still looks
    exactly like the rail #3269 asked for. The only evidence that separates the two is a
    mutation that must fail, so each is named here beside the predicate it reddens, and
    `len(cases)` is pinned to fourteen so an edit cannot quietly drop one and keep the
    node green.

    The positives come first: unmutated, all four predicates hold. Without them a
    universally-false predicate would prove the mutations beautifully and mean nothing.
    """
    paras = _section_4_paragraphs()
    table_index = _section_4_table_index(paras)
    figure_hits = [j for j, p in enumerate(paras) if _CURRENT_FIGURE_MARK in p]
    assert len(figure_hits) == 1, (
        f"{len(figure_hits)} paragraphs of §4 carry {_CURRENT_FIGURE_MARK!r}: clause 5 "
        "mutates the ONE figure clause 2 publishes, so it needs exactly one to mutate")
    figure_index = figure_hits[0]
    row = _memory_section_5_row(_MEMORY_SUITE)

    def replace(i: int, new: str) -> list[str]:
        return [p if j != i else new for j, p in enumerate(paras)]

    def caption_binds(pars: list[str]) -> bool:
        return bool(_annotation_beside_the_table(pars, table_index))

    # Positives: the page as it stands satisfies everything the mutations take away.
    assert caption_binds(paras), "the caption does not bind even unmutated"
    assert _annotation_clears_the_cells_of_being_wrong(paras, table_index)
    assert _table_cells_are_untouched(paras, table_index)
    assert _current_figure(paras), "the current figure is unshaped even unmutated"
    assert not _A_TEST_COUNT.search(row), "§5's row holds a count even unmutated"

    dropped_row = "\n".join(
        ln for ln in paras[table_index].splitlines()
        if "*before the one-fact-per-action guard*" not in ln)
    cases: list[tuple[str, bool]] = [
        ("the annotation is deleted outright",
         caption_binds([p for j, p in enumerate(paras) if j != table_index + 1])),
        ("the comparability verdict is softened",
         caption_binds(replace(table_index + 1, paras[table_index + 1].replace(
             _NON_COMPARABILITY_PHRASE, "in the same units")))),
        ("RECALL_SEED_TOP_K's commit goes unnamed",
         caption_binds(replace(table_index + 1, paras[table_index + 1].replace(
             _METRIC_REDEFINING_COMMITS[0], "that commit")))),
        ("semantic seeding's commit goes unnamed",
         caption_binds(replace(table_index + 1, paras[table_index + 1].replace(
             _METRIC_REDEFINING_COMMITS[1], "that commit")))),
        ("the caption is exiled to the bottom of §4",
         caption_binds(_moved_to_end(paras, table_index + 1))),
        ("the caption calls the cells mistaken, not stale",
         _annotation_clears_the_cells_of_being_wrong(replace(
             table_index + 1, paras[table_index + 1].replace(
                 _CELLS_NOT_WRONG_PHRASE, "mistaken")), table_index)),
        ("a row's score is re-valued",
         _table_cells_are_untouched(replace(
             table_index,
             paras[table_index].replace("**0.375** (Δ 0.000)", "**0.412** (Δ 0.037)")),
             table_index)),
        ("a row is deleted",
         _table_cells_are_untouched(replace(table_index, dropped_row), table_index)),
        ("the figure loses its marker",
         bool(_current_figure(replace(figure_index, paras[figure_index].replace(
             _CURRENT_FIGURE_MARK, "An older figure"))))),
        ("the figure loses its date",
         bool(_current_figure(replace(figure_index, re.sub(
             _DATED, "some date", paras[figure_index]))))),
        ("the figure loses its seed_top_k arm",
         bool(_current_figure(replace(figure_index, paras[figure_index].replace(
             "seed_top_k", "the seed knob"))))),
        ("the figure loses its semantic_seeding arm",
         bool(_current_figure(replace(figure_index, paras[figure_index].replace(
             "semantic_seeding", "the seeding switch"))))),
        ("the figure loses its command",
         bool(_current_figure(replace(figure_index, paras[figure_index].replace(
             "_fact_entity_recall_detail", "measured somehow"))))),
        ("a second current figure is published",
         bool(_current_figure(paras + [paras[figure_index]]))),
    ]
    for label, still_passes in cases:
        assert not still_passes, (
            f"{label}, and the predicate passed anyway — that predicate is not a rail")
    assert len(cases) == 14, (
        f"{len(cases)} mutations, not fourteen: the docstring's count and the clause-5 "
        "coverage are this node's whole claim, and a dropped case is a clause quietly "
        "unpinned")

    # The one mutation that must go the other way: §5's count rail is a refusal, so its
    # control is that the figure the row used to carry is the shape it refuses.
    assert _A_TEST_COUNT.search(row.replace("**No count is stated for it here**",
                                            "129 tests")) is not None, (
        "the count regex would not have caught 129, the figure §5's row carried before "
        "#3269 de-numbered it")


# ── #3008: §2 cannot credit the detail field with a state it never had ───────
#
# §2 credited `fact_entity_recall_detail` with telling "20 queries moved by zero"
# apart from "the eval never ran" — a claim that holds only inside a pass that
# ASKED for the score. A pass that never requested one nulls the pair for a third
# reason and the artefact could not say which; #3008 added the status field so the
# record states its state. This node bars the unscoped claim from returning and
# requires the replacement's field names to stay named.

#: The three states the status field takes, quoted as the code spells them.
_EVAL_STATES = ("not_requested", "measured", "requested_not_measured")


def _states_its_own_eval_state(body: str) -> bool:
    """The rule as a predicate, on #3007's pattern: so the node below can
    demonstrate it rejecting text this file writes, not only accept the text
    the doc happens to carry."""
    if ("or the eval never ran" in body or "fact_entity_recall_status" not in body):
        return False
    # Each value has to appear AS that value: plain `in` lets the bare
    # "measured" be satisfied by the substring inside "requested_not_measured",
    # so a page naming one state would pass. Underscores are word characters,
    # so the lookarounds are what separate the two spellings.
    return all(re.search(rf"(?<![A-Za-z_]){state}(?![A-Za-z_])", body)
               for state in _EVAL_STATES)


def test_memory_doc_lets_the_record_name_its_own_eval_state():
    """#3008 clause 5: §2 must not claim the null detail pair answers "the eval
    never ran" unscoped.

    The barred reading is the one that treats a null as "did not run" full
    stop — byte-identical nulls for a broken eval and a never-asked nightly
    pass, which is exactly what every record back to 2026-10-03 carried. The
    replacement states the field and its values, because the artefact is what
    gets read at 3am, and it has to be a field the code really emits.
    """
    body = _memory_section_2()
    assert _states_its_own_eval_state(body), body[:1200]
    fi_src = (ROOT / "agent_mcp" / "fact_improvement.py").read_text(
        encoding="utf-8", errors="replace")
    assert '"fact_entity_recall_status"' in fi_src, (
        "§2 cites a record field the code no longer emits")
    # Can this node fail? Two mutations written here: put the unscoped claim
    # back, and drop the field name. Each must be rejected.
    assert not _states_its_own_eval_state(
        body + " with nothing to say whether 20 queries moved by zero or"
               " the eval never ran")
    assert not _states_its_own_eval_state(
        body.replace("fact_entity_recall_status", "the status field"))


# --------------------------------------------------------------------------- #
# tools.md § Subagents (`Task`): the page must name the caller 8ac6f4a8
# shipped, and the review-log line that recorded it missing must say so now
# (#3054)
# --------------------------------------------------------------------------- #

#: The two false sentences `9fc111f7` (2026-09-21, "arch-review: doc:tools —
#: current") put in the page, verbatim. Both were overtaken three days after
#: they were written — `8ac6f4a8` shipped the caller on 2026-09-24 — and every
#: later pass read the stale wording rather than the tree: the section's claim
#: is what generated #1135's owed entry, the review-log line what generated
#: #3054. Typed here rather than read back out of the doc, because a node whose
#: needle comes from the page it is grading cannot fail.
STALE_SUBAGENT_CALLER_PASSAGE = (
    "no tool, route or UI verb calls either one (#1135), so a hung `Task` "
    "holds its 660 s call budget until the aggregator restarts")
STALE_SUBAGENT_CALLER_LOG = (
    "a stopped `Task` child still has no caller behind "
    "`steer()`/`cancel_run()` (#1135)")

#: What the section has to say instead. The two verbs are the live ones
#: (`app/routers/subagents.py`, proxied to the aggregator's `control_request`),
#: the panel is the end a person presses, the 403 is what a request naming some
#: other session meets, and the last two needles are the ruling the caller acts
#: under — "a Mission Control caller exists" on its own would read as the
#: widening having been built.
SUBAGENT_CALLER_NEEDLES = (
    "POST /api/subagents/{task_id}/cancel",   # the stop verb
    "/steer",                                 # the append verb
    "RunningAgentsPanel.tsx",                 # the panel's stop button
    "for the spawning session",               # who the route acts for
    "403",                                    # what a foreign session meets
    "orchestrator-session",                   # the ratified authority rule
    "widening DECLINED",                      # ... and that it was ruled, not assumed
)

#: A count of steering requests may not appear undated anywhere on the page:
#: the one figure that exists was measured over owed-check's own window, and a
#: zero copied into prose rots the first time someone clicks the button.
STEERING_TRAFFIC_PHRASES = ("zero requests", "requests served", "served zero")


def _subagent_section() -> str:
    """§ Subagents (`Task`) — the page's last section before the review log."""
    text = (ARCH / "tools.md").read_text(encoding="utf-8")
    start = text.index("### Subagents (`Task`)")
    return text[start:text.index("## Review log", start)]


def _subagent_caller_gaps(body: str) -> list[str]:
    """Every way the subagent section can fail the claim it now makes.

    A predicate rather than bare assertions so the node below can show it
    rejecting the sentences #3054 removed and not only accept the ones it
    wrote: an absence check whose pattern matches nothing anywhere is a green
    light permanently fixed on.
    """
    gaps = []
    if STALE_SUBAGENT_CALLER_PASSAGE in body:
        gaps.append("still claims no tool, route or UI verb calls "
                    "steer()/cancel_run()")
    gaps.extend(f"the section does not name {needle!r}"
                for needle in SUBAGENT_CALLER_NEEDLES if needle not in body)
    return gaps


def test_the_tools_page_names_the_live_subagent_control_caller():
    """Clause 3: the page cannot keep claiming a stop path that is one route away.

    `8ac6f4a8` (2026-09-24) shipped `app/routers/subagents.py` and the Running
    Agents panel's stop button; the §Subagents passage went on saying nothing
    calls `steer()`/`cancel_run()` through four later edits of the same page,
    and each reading re-filed the finding (#1135's owed entry, then #3054). The
    rewrite has to carry the caller's *shape* and not just its existence: the
    body names a session, the aggregator builds a `CallerScope` from it, and
    the ratified `orchestrator-session` rule refuses 403 anything not the
    spawning session — which is the whole content of "Mission Control is
    already served acting FOR the spawning session".
    """
    body = _flat(_subagent_section())
    assert not _subagent_caller_gaps(body), _subagent_caller_gaps(body)

    # Can this node fail? The passage exactly as `9fc111f7` left it, through
    # the same reader. If that text stopped flagging, the green above would be
    # reporting a correction no sentence could have violated.
    stale = _flat("Nothing can stop a wedged child from outside the process: "
                  "`_subagent_registry.steer()` and `cancel_run()` (#411) "
                  "exist, the child honours both — it gets a real "
                  "`cancel_event` and answers `stop_reason: cancelled` — and "
                  + STALE_SUBAGENT_CALLER_PASSAGE + ".")
    assert _subagent_caller_gaps(stale) == (
        ["still claims no tool, route or UI verb calls steer()/cancel_run()"]
        + [f"the section does not name {needle!r}"
           for needle in SUBAGENT_CALLER_NEEDLES]), _subagent_caller_gaps(stale)


def test_the_tools_page_review_log_records_the_caller_rather_than_its_absence():
    """Clause 4: the dated review entry stays dated, and the traffic count stays out.

    A review log is a record of what a pass saw, so the fix is not to delete
    the 2026-09-21 entry but to end the clause that still reads as a live gap —
    that clause is what the 2026-10-20 owed pass read and filed. What the
    correction has to add is the thing that ended it: the commit, the verbs, and
    the policy the caller answers to. And the served-request figure owed-check
    measured for the route ("zero requests in ten days of logging") stays off
    the page: re-measuring it needs live traffic, so #3054's owed list owns the
    number and its date, not this page.
    """
    text = (ARCH / "tools.md").read_text(encoding="utf-8")
    log = _flat(text[text.index("## Review log"):])
    assert STALE_SUBAGENT_CALLER_LOG not in log, (
        "the review log still states the missing caller as today's state")
    for needle in ("8ac6f4a8", "POST /api/subagents/{task_id}/cancel",
                   "orchestrator-session"):
        assert needle in log, f"the correction does not name {needle!r}"

    # The sentence the check exists to catch, through the same reader.
    assert STALE_SUBAGENT_CALLER_LOG in _flat(
        "The §5 classification gaps are still open (#1326) and a stopped "
        "`Task` child still has no caller behind "
        "`steer()`/`cancel_run()` (#1135).")

    section = _flat(_subagent_section())
    for phrase in STEERING_TRAFFIC_PHRASES:
        assert phrase not in log, f"the page published an undated {phrase!r}"
        assert phrase not in section, f"the page published an undated {phrase!r}"
    assert "zero requests" in _flat(
        "the dispatch half is shipped and has served zero requests in ten "
        "days of logging"), (
        "the traffic phrases above are not the spellings a real count takes, "
        "so the absence checks would never have fired")


# ── #3082: the prefetch passage's read rule is the rule the code enforces ─────

#: The decision sentence `subliminal.md` states for the cheap half of prefetch. This
#: one read has been described three different ways on this page — that passing
#: `plan_mode` avoids it, that #2598 made that avoidance moot, and (now) that it
#: happens only while a reader can still be reached — so the current rule is graded as
#: a sentence rather than left as a reading.
_PREFETCH_READ_RULE = "reads the session JSON only if a reader can still be reached"

#: Claims about this read that are false of the code, including the two this page has
#: actually published. Both directions are listed deliberately: "reads it every turn"
#: was true until #3082 and "never reads it" becomes true the day someone deletes the
#: plan-mode fallback, and a pin that watches only one half leaves the other to be
#: rediscovered by a reader who assumes the page.
_PREFETCH_READ_MISSTATEMENTS = (
    "no longer happens",                  # the #2598 sentence that filed #3082
    "reads the session JSON anyway",      # the same sentence, other half
    "always reads the session JSON",
    "reads the session JSON on every",
    "never reads the session JSON",
)


def _prefetch_read_claim(text: str) -> str:
    """The one block of a doc stating the #3082 read rule, soft wraps collapsed.

    The unit is a blank-line-separated block, not a `## ` section: the passage sits
    inside a longer section, and grading the section would grade sentences this node
    never chose. Exactly one block may carry the rule — two would mean the extractor
    is grading a claim nobody decided to grade, which is #2606's reason for wanting one
    `Re-measured` paragraph.
    """
    units = [re.sub(r"\s+", " ", u).strip() for u in re.split(r"\n\s*\n", text)]
    hits = [u for u in units if _PREFETCH_READ_RULE in u]
    assert len(hits) == 1, (
        f"{len(hits)} blocks carry {_PREFETCH_READ_RULE!r}; the node below grades one, "
        "and this read has been stated wrongly here often enough that a second "
        "spelling is drift rather than emphasis")
    return hits[0]


def _stale_read_claims(claim: str) -> list[str]:
    """Which retired claims about this read a block carries. Kept separate from the
    node so the control below can show the check fires on text, not on nothing.
    """
    return [s for s in _PREFETCH_READ_MISSTATEMENTS if s in claim]


def test_the_subliminal_page_states_the_read_rule_the_prefetch_code_enforces(
        tmp_path, monkeypatch):
    """#3082: the page's sentence about the session-JSON read is checked against the
    function it describes.

    The passage is the third account of one read. `architecture/subliminal.md` said
    callers pass `plan_mode` so prefetch would not re-read the session JSON; the arch
    review that filed #3082 amended that to say #2598 had voided the saving; and this
    round changed the behaviour so the saving happens again on the turn with neither
    reader. A sentence corrected twice in ten days of one file's history is the kind
    worth pinning rather than re-reading.

    Graded the way this file's header asks. The extracted block is unique and
    non-empty; its terms are compared to what `app.prefetch` actually does — the
    behaviour is observed here rather than trusted from
    `tests/test_prefetch_session_meta_read.py`, because the claim being checked is
    precisely that the prose and the behaviour agree, and a node that cites another
    file's fixtures for its own subject is grading a rumour; and the check is shown able
    to fail, both ways, on text this test writes.

    The behaviour the sentence stands for has three outcomes, and the node asserts all
    three: no read when the caller supplied `plan_mode` and the store is drained, one
    read when a note is waiting, one when the caller passed no flag. That last pair is
    why the page may not say the file is never read.
    """
    import inspect

    from app import prefetch
    from app import next_session_notes as nsn

    claim = _prefetch_read_claim(_text("subliminal.md"))

    # The rule has to name both readers and the thing that decides between them, or it
    # is a sentence about prefetch and not a rule about this read.
    for term in ("plan_mode", "next-session store", "#2598"):
        assert term in claim, (
            f"the read rule no longer names {term!r}, so it no longer says when the "
            f"parse happens: {claim[:180]}…")
    assert _stale_read_claims(claim) == [], (
        f"the page re-published a retired claim about this read: "
        f"{_stale_read_claims(claim)}")

    # The tree side, observed rather than read: the peek the passage names is what
    # decides, and the session JSON is parsed only for a turn that has a reader.
    src = inspect.getsource(prefetch._prefetch_prepare)
    assert "peek_next_session_notes" in src, (
        "the page says the note store decides whether the session JSON is parsed, but "
        "_prefetch_prepare no longer asks it, so the sentence describes a read that "
        "happens on every turn again")

    store = tmp_path / "next_session_notes.json"
    monkeypatch.setenv(nsn.STORE_PATH_ENV, str(store))
    store.write_text('{"version": 1, "notes": []}', encoding="utf-8")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "turn.json").write_text(
        '{"session_id": "turn", "platform": "mission-control", '
        '"plan": {"plan_mode": true}}', encoding="utf-8")
    monkeypatch.setattr("app.paths.SESSIONS_DIR", sessions)

    real = prefetch._read_session_meta
    counted: list = []
    monkeypatch.setattr(prefetch, "_read_session_meta",
                        lambda sid: (counted.append(sid), real(sid))[1])

    prefetch._prefetch_prepare("what is the djev port again", "turn", False)
    assert counted == [], (
        "the page says the file is read only while a reader can be reached; this turn "
        f"supplied plan_mode against a drained store and read it {len(counted)}×")

    nsn.write_next_session_note(source="nightly:brief",
                                summary="GPU 2 is the only box still running djev.",
                                content="djev moved to GPU 2 on port 8012.")
    counted.clear()
    prepared = prefetch._prefetch_prepare("what is the djev port again", "turn", False)
    assert prepared is not None and len(counted) == 1, (
        f"a note was waiting and the platform gate read the session JSON {len(counted)}×"
        "; the page's rule says once, for the reader that needs it")

    store.write_text('{"version": 1, "notes": []}', encoding="utf-8")
    counted.clear()
    prepared = prefetch._prefetch_prepare("what is the djev port again", "turn", None)
    assert prepared is not None and len(counted) == 1, (
        f"the plan-mode fallback read the session JSON {len(counted)}× on a turn with "
        "an empty store, so the page cannot claim the file is never read")

    # Shown to be able to fail, in both directions, on text this test writes: a page
    # that states the rule twice is not gradable by one node, and a block carrying a
    # retired claim must be named. Without these two the assertions above could be a
    # pattern over an empty set.
    duplicated = (f"{_PREFETCH_READ_RULE} when a reader needs it.\n\nbody\n\n"
                  f"{_PREFETCH_READ_RULE} when a reader needs it.\n")
    with pytest.raises(AssertionError) as exc:
        _prefetch_read_claim(duplicated)
    assert "2 blocks" in str(exc.value), (
        f"the uniqueness rail did not fire on a doubled rule: {exc.value}")
    assert _stale_read_claims(
        "…the saving that parameter was added for no longer happens.") == [
        "no longer happens"], (
        "the retired-claim check does not catch the sentence that filed this item, so "
        "it would not catch its return")


# --------------------------------------------------------------------------- #
# tools.md §6 `autonomy_run_task`: the row states the blocking call once, and no
# row on the page argues with the schema it inventories (#3129)
# --------------------------------------------------------------------------- #

#: The §6 row at this round's base `68fe6c2c`, verbatim, without its leading
#: cells. Typed here rather than extracted from the page, because a node whose
#: needle is read out of the doc it grades cannot fail. Its parenthetical did
#: nothing but cancel the tool's own registered description — §10's first rule
#: is that the name and description are all a model reads before it calls, so a
#: row whose job is to contradict the schema is a note that the schema is the
#: thing to fix, which is what #3129 changed in the same diff.
STALE_RUN_TASK_ROW = (
    'Run a task now, inside the aggregator. The call blocks until the run ends '
    '(its own description says "background", which is wrong)')

#: What the row now has to say for itself. "waits for the run to finish" is the
#: single statement of the blocking behaviour — the handler awaits `run_task`
#: and returns its JSON — and `autonomy_get_task` is where the outcome of a run
#: that outlived its own call is read.
RUN_TASK_ROW_NEEDLES = (
    "waits for the run to finish",
    "autonomy_get_task",
)

#: The phrase the contradicting parenthetical was built from. Graded over the
#: tool rows rather than the page: "which is wrong" is legitimate prose about
#: something else, and only a row may not say it about a schema.
CONTRADICTING_PARENTHETICAL = "which is wrong"


def _tool_rows(text: str) -> list[str]:
    """Every table row in tools.md whose first cell is a backticked name.

    That is the shape §6's per-module tool tables take (202 such rows today), so
    the parenthetical sweep below runs over the inventory rather than over the
    page's prose.
    """
    return [ln for ln in text.splitlines()
            if ln.startswith("| `") and ln.count("|") >= 3]


def _autonomy_run_task_row(text: str) -> str:
    """§6's `#### autonomy` row for `autonomy_run_task` — exactly one of them."""
    rows = [ln for ln in _tool_rows(text)
            if ln.startswith("| `autonomy_run_task` |")]
    assert len(rows) == 1, (
        f"{len(rows)} rows begin with '| `autonomy_run_task` |'; the node below "
        "grades one, and a second spelling is drift rather than emphasis")
    return rows[0]


def _row_contradictions(row: str) -> list[str]:
    """Every way §6's `autonomy_run_task` row can fail the claim it now makes.

    A predicate rather than bare assertions so the node can show it rejecting
    the row #3129 replaced, not only accept the one it wrote.
    """
    gaps = []
    if STALE_RUN_TASK_ROW in row:
        gaps.append("still carries the parenthetical that cancels the schema")
    if CONTRADICTING_PARENTHETICAL in row:
        gaps.append("still carries a '(which is wrong)' parenthetical")
    if "background" in row.lower():
        gaps.append("still states the run as backgrounded")
    gaps.extend(f"the row does not state {needle!r}"
                for needle in RUN_TASK_ROW_NEEDLES if needle not in row)
    return gaps


def test_the_tools_page_states_the_blocking_run_row_without_cancelling_the_schema():
    """Clause 3: one row, the blocking behaviour stated once, no contradiction.

    The row used to end with a parenthetical saying the tool's own description
    called the run "background" when it was not. Half of that was true and
    the other half was a permanent note that `agent_mcp/autonomy.py` was lying
    — and a model reads the description, not this table, when it chooses a tool,
    so the doc could not repair the harm. #3129 fixed the registered description
    and the row together, so the page states the behaviour and stops.
    """
    text = _text("tools.md")
    row = _autonomy_run_task_row(text)
    assert row.startswith("| `autonomy_run_task` | FX | `id` |"), (
        f"the row's classification cells moved out from under this node: {row}")
    gaps = _row_contradictions(_flat(row))
    assert not gaps, gaps

    # The same phrase may say something true in prose, so the sweep is scoped to
    # rows — and that scoping has to be shown to have something to read.
    rows = _tool_rows(text)
    assert len(rows) > 50, (
        f"the row extractor found {len(rows)} rows; it is the whole mechanism of "
        "the sweep below, so a shrunk set means the sweep reads nothing")
    offending = [ln for ln in rows if CONTRADICTING_PARENTHETICAL in ln]
    assert offending == [], (
        f"a tool row still contradicts its own schema: {offending}")

    # Can these checks fail? The row exactly as `68fe6c2c` left it, through both
    # readers. Without this the green above could be a pattern over an empty set.
    assert _row_contradictions(_flat(STALE_RUN_TASK_ROW)) == [
        "still carries the parenthetical that cancels the schema",
        "still carries a '(which is wrong)' parenthetical",
        "still states the run as backgrounded",
        "the row does not state 'waits for the run to finish'",
        "the row does not state 'autonomy_get_task'",
    ], _row_contradictions(_flat(STALE_RUN_TASK_ROW))
    stale_row = f"| `autonomy_run_task` | FX | `id` | {STALE_RUN_TASK_ROW} |"
    assert [ln for ln in _tool_rows(stale_row)
            if CONTRADICTING_PARENTHETICAL in ln] == [stale_row], (
        "the row extractor would not have seen a row carrying the parenthetical, "
        "so the sweep above would be reading nothing")


# --------------------------------------------------------------------------- #
# tools.md §4's per-call-timeout paragraph names the method that actually
# clamps a declared budget (#3129, stale citation fixed while in the same doc)
# --------------------------------------------------------------------------- #

#: The two spellings, so the node can show its absence check firing on the one
#: the page carried: `MCPPool` has no `_call_timeout` at this base — the method
#: is `timeout_for` (`app/harness/mcp_pool.py:606-620`).
DEAD_TIMEOUT_METHOD = "MCPPool._call_timeout"
LIVE_TIMEOUT_METHOD = "MCPPool.timeout_for"


def _timeout_paragraph(text: str) -> str:
    """The §4 "Invoke." block — the one paragraph stating the per-call bound.

    Block-scoped and asserted unique for the same reason the prefetch node above
    is: a check that silently matched two paragraphs would be grading a claim
    nobody decided to grade.
    """
    units = [re.sub(r"\s+", " ", u).strip() for u in re.split(r"\n\s*\n", text)]
    hits = [u for u in units if "The call bound is `CALL_TIMEOUT_SECONDS`" in u]
    assert len(hits) == 1, (
        f"{len(hits)} blocks state the per-call bound; this node grades the one "
        "§4 paragraph that does")
    return hits[0]


def test_the_tools_page_names_the_method_that_clamps_a_declared_call_budget():
    """#3129's drive-by: a citation of a method that does not exist sends a
    reader to a class with no such member.

    The §4 paragraph credited the clamping to `MCPPool._call_timeout`. The live
    method is `MCPPool.timeout_for`, and the item's own body carried the same
    dead name and a range starting mid-docstring, which is how both survived a
    review pass: nothing in the tree is checked against a prose symbol, so the
    only thing that fails is the reader's next grep.
    """
    para = _timeout_paragraph(_text("tools.md"))
    assert LIVE_TIMEOUT_METHOD in para, (
        f"§4 no longer names {LIVE_TIMEOUT_METHOD}: {para[:200]}…")
    assert DEAD_TIMEOUT_METHOD not in para, (
        f"§4 still cites the dead {DEAD_TIMEOUT_METHOD}")
    # The claim is about behaviour, not just spelling: the method has to be the
    # one that clamps, so a rename that moved the logic elsewhere is caught.
    src = (ROOT / "app" / "harness" / "mcp_pool.py").read_text(encoding="utf-8")
    assert "def timeout_for(" in src and DEAD_TIMEOUT_METHOD not in src, (
        "the doc's live name is not the tree's live name")
    # Shown able to fail, on the sentence as it was written.
    assert DEAD_TIMEOUT_METHOD in _flat(
        "The call bound is `CALL_TIMEOUT_SECONDS` 660 s, and while "
        "`harness.mcp_pool.per_tool_timeouts` is true, "
        "`MCPPool._call_timeout` uses the lesser of it and 660 s.")


# --------------------------------------------------------------------------- #
# corpus-wide — a `path.ext:N-M` range is read by no rail, so no doc may write
# one; and neither is a line number on a bare basename (#3292, 2026-10-25)
# --------------------------------------------------------------------------- #

#: The range spelling, including the basename half. Deliberately NOT `_CITATION`
#: with a `-END` bolted on: `_CITATION` requires a directory in the path
#: (`cited_citations` then drops anything without a `/`), and 9 of the corpus's 38
#: ranges are spelled as a bare basename (`mcp_pool.py:606-620`,
#: `_common.py:592-600`), so a rule built on `_CITATION` would be blind to exactly
#: the spans no other rule can ever own. `_EXT` is the same alternation the path
#: rails read, which is what makes `.ts` and `.yaml` ranges fail here too: the
#: span rule is `ast.parse`-only, so no extension outside `.py` has a gradeable
#: line either way.
_RANGE_CITATION = re.compile(
    r"\A(?P<pre>\$LLOYD_DATA/|~/)?"
    r"(?P<path>[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*\.(?:" + _EXT + r"))"
    r":(?P<start>\d+)-(?P<end>\d+)\Z")

#: A line number — single or range — on a path with no directory in it. Invisible
#: to `cited_citations` by construction, so graded by neither rail: not the path
#: existence check, not the span rule, not the file's line count.
#:
#: Deliberately NOT bounded by `_EXT`, which makes this the one half of the rule
#: wider than the path rails it stands beside. A basename number is unread for the
#: same reason whatever the extension is — there is no directory to resolve it
#: against — so keying this to the list of code extensions would leave a
#: `name.jinja:91`-shaped span outside the rule while the node's own sentence claimed
#: the spelling was retired corpus-wide. A numberless basename stays allowed, because
#: that form simply does not assert a line (`config.yaml` appears 92 times that way,
#: and `chat_template.jinja` once since #3292 re-pointed its number out). A port
#: survives because the extension group is alphabetic, and `0.0.0.0:8080` and
#: `127.0.0.1:8501` have digits where `jinja` sits.
_BASENAME_LINE_CITATION = re.compile(
    r"\A(?P<path>[A-Za-z0-9_.\-]+\.[A-Za-z]{1,8})"
    r":(?P<lines>\d+(?:-\d+)?)\Z")


def _line_citation_gaps(text: str) -> list[str]:
    """Every PATH-shaped line citation in this text that no rail reads, as written.

    Shared by the two claim nodes and both of their controls, in the shape
    `_body_ruling_gaps` established: a control seeds text and asks THIS function
    what it finds, so a green live run can never be an extractor that quietly found
    nothing to complain about.

    Two spellings land here, and both are the same defect — a number a reader
    cannot check and a grader cannot see:

      * a RANGE (`foo/bar.py:3-4`). `_CITATION` ends at
        `(?::(?P<line>\\d+))?\\Z`, so the trailing `-4` makes the whole span fail to
        match and `cited_citations` returns nothing for it: 38 occurrences of 35
        distinct ranges across 18 of the 36 docs were graded by neither rail at
        `22829b49`, including two in
        `workers-jobs.md` that #3283's hand review found stale while the span rule
        reported `mis_anchored=0` for the doc.
      * a BASENAME line (`bar.py:3`, `chat_template.jinja:91`). `cited_citations`
        skips any path with no `/` in it, so a number whose file was never localized
        is invisible however correct it is — and invisible for a reason that has
        nothing to do with the extension, which is why this half of the rule does not
        consult `_EXT`.
    """
    out: list[str] = []
    for span in _CODE_SPAN.findall(text):
        s = span.strip()
        if s in out:
            continue
        if _RANGE_CITATION.match(s) or _BASENAME_LINE_CITATION.match(s):
            out.append(s)
    return out


def _live_corpus_line_citations() -> dict[str, list[str]]:
    """What the rails cannot read, per doc, over the whole glob."""
    return {slug: _line_citation_gaps(_text(slug)) for slug in PATH_DOC_SLUGS}


@pytest.mark.parametrize("slug", PATH_DOC_SLUGS)
def test_the_corpus_writes_no_line_citation_a_rail_cannot_read(slug):
    """No architecture doc cites a `path.ext:N-M` range, and none cites a line
    number on a bare basename — the two spellings no rail reads (#3292, clauses 3
    and 4).

    Parameterized over `PATH_DOC_SLUGS` with `ARCH_DOC_SURFACE` as the vacuity
    guard, the same pair the resolution node and the span rule read — so a doc
    landing tomorrow is graded the moment it lands.

    The two halves are bounded differently on purpose, and the difference is the
    two extractors' own. The RANGE half is keyed on `_EXT`, because a range is a
    path-shaped citation and `_EXT` is the set of extensions the path rails resolve
    at all — `tools.md`'s `qmd/src/store.ts:1463-1470` and `skills.md`'s
    `config.yaml:842-843` are why that set is not `.py`. The BASENAME half ignores
    `_EXT` and takes any alphabetic extension: a number on a bare file name has no
    directory to resolve whatever it is called, so bounding it by the code-extension
    list would leave a `name.jinja:91`-shaped span readable-by-nothing while this
    node's sentence said the spelling was retired. (`harness.md` wrote exactly that
    span and lost its number in this round; ports survive, since
    `0.0.0.0:8080`/`127.0.0.1:8501` have digits where the extension has to be.)

    Both spellings are refused rather than graded because neither can be graded:
    a range's end line is checked by nothing (not even "is it < the file's line
    count", which is all #2583's resolution node asked), and a basename's number
    is checked against no file at all. The replacement is the form #2971 settled
    on for `workers/queue.py:<n>`: a slash-bearing path whose line the span rule
    grades, or the same path with no number at all — 92 backticked
    `` `config.yaml` `` pointers in this corpus already take that second form.

    One unreadable spelling is deliberately NOT refused here: a continuation RANGE,
    `` `:68-71` `` — a range with no path at all, which `bare_anchor_citations`
    ignores because its pattern is `` `:(?P<line>\\d+)` `` with no hyphen arm. Ten sat
    in the corpus at this round's base; two are gone (`djev.md`'s `:83-86` and
    `skills.md`'s `:269-271`), because each sits on a line that already names the file,
    so dropping the end line yields an anchor the span rule grades green — they are now
    2 of the 22 graded continuations. The remaining eight (`djev.md` 2,
    `infrastructure.md` 2, and one each in `memory.md`, `skills.md`, `vllm.md`,
    `workers-jobs.md`) sit on lines naming no file, so their number can only be graded
    by spelling a path on the line, and that was measured with `anchor_span_report`
    before deciding rather than assumed: two such spellings are objected
    (`` `app/djev_shadow.py:68` `` and
    `` `workers/sources/automod_regression.py:690` `` both land inside a docstring),
    two are silently ungraded (`` `app/memory.py:46` ``, `` `workers/jobs.py:2549` ``),
    and the rest are claims about how a file looked at a named sha whose lines have
    since moved out from under the number — `vllm.md`'s own Review log says of its
    `:61-66` that it is "left as it stand[s]" inside a reading pinned by sha256.
    Re-pointing those eight means re-deriving eight review-log claims against the trees
    they describe, which is #3139's doc-accuracy shape; it is recorded on #3292 rather
    than guessed at here, and refusing them from this node would only turn the suite red
    over text that is not this item's acceptance.
    """
    assert len(PATH_DOC_SLUGS) == ARCH_DOC_SURFACE, (
        f"the path surface holds {len(PATH_DOC_SLUGS)} docs and "
        f"ARCH_DOC_SURFACE says {ARCH_DOC_SURFACE}, so this sweep is reading a "
        "corpus that is not the one the other rails grade")
    gaps = _line_citation_gaps(_text(slug))
    assert not gaps, (
        f"{slug} cites {gaps} — a line RANGE that `_CITATION` cannot match, or a "
        "line number on a path with no directory in it, which `cited_citations` "
        "drops. Neither is graded by the resolution node or the span rule: the "
        "number reads as checked and never was. Write "
        "(`app/harness/mcp_pool.py:606`) — a slash the extractor returns and the "
        "span rule grades — or the #2971 pointer, the path with no number.")


def test_the_unreadable_line_citation_check_sees_every_kind_it_names():
    """Extractor-proof for the node above, and the reason it is a refusal and not
    a grade: a planted range of each source kind has to be reported BY NAME.

    Seeded text only, and the live corpus asserted clean first — the
    `_body_ruling_gaps` shape, for the reason every other extractor proof in this
    file exists: a fixture that "passes" because the pattern matched nothing is
    indistinguishable from a corpus that really is clean. Re-measured at this
    round's base with these two patterns, the live assertion failed in 23 of the 36
    docs: 35 distinct RANGES in 18 of them (#3292's "38" counts a span once per doc),
    and 43 distinct BASENAME numbers in 16 — 8 of which are the ranges the item's
    nine occurrences are, and 35 of which are single-line numbers the item never
    counted because it measured ranges only. That is also why the rule covers
    `chat_template.jinja:91`, whose extension no path rail resolves.
    """
    seeded = ("a python range (`foo/bar.py:3-4`), a typescript one "
              "(`foo/bar.ts:3-4`), a config one (`foo/config.yaml:3-4`), a bare "
              "basename number (`baz.py:9`), a basename number on an extension no "
              "path rail resolves (`chat_template.jinja:91`), and — as controls — a "
              "graded anchor (`app/foo/bar.py:3`) and a pointer (`app/foo/bar.py`), a "
              "numberless basename (`config.yaml`) and a port (`0.0.0.0:8080`).")
    found = _line_citation_gaps(seeded)
    for want in ("foo/bar.py:3-4", "foo/bar.ts:3-4", "foo/config.yaml:3-4",
                 "baz.py:9", "chat_template.jinja:91"):
        assert want in found, (
            f"the check did not report the planted {want}; the green live run is "
            f"an extractor that found nothing. It found only {found}")
    assert "app/foo/bar.py:3" not in found, (
        "a single slash-bearing anchor is the form this rule exists to allow — the "
        "span rule grades it — so reporting it would turn the refusal into a ban on "
        "citations, and the corpus would be rewritten to earn nothing")
    assert "app/foo/bar.py" not in found, (
        "the #2971 pointer form is reported too, so the rule cannot be satisfied "
        "only by deleting every citation in the doc")
    assert "config.yaml" not in found, (
        "a basename with no number is the form the corpus already writes 92 times "
        "and asserts no line, so refusing it would ask for a slash no extractor "
        "needs in order to say nothing")
    assert "0.0.0.0:8080" not in found, (
        "the basename pattern is extension-shaped, and a host:port has digits where "
        "an extension has to be — `infrastructure.md` and `voice.md` cite live "
        "listen addresses, and a rule that reports them is a rule that will be "
        "loosened by whoever meets it first")

    swept = _live_corpus_line_citations()
    dirty = {slug: gaps for slug, gaps in swept.items() if gaps}
    assert not dirty, (
        f"the live corpus already fails the claim node in {sorted(dirty)}, so the "
        "seeded cases above would prove nothing about the live run")
    # Both sides of this are values the code produced — what the sweep enumerated
    # and what the glob finds on disk — pinned against #3292's literal. The
    # assertion it replaces, `len(PATH_DOC_SLUGS) == ARCH_DOC_SURFACE == 36`,
    # compared the surface with the constant declared beside it, so it could only
    # ever report the two agreeing; a sweep that read a shorter corpus than the
    # claim node would still have passed it. `ARCH_DOC_SURFACE` stays where clause
    # 1 wants it — the claim node's own vacuity guard — and does no work here.
    on_disk = len(list(ARCH.glob("*.md")))
    assert len(swept) == on_disk == 36, (
        f"the control swept {len(swept)} docs while the glob finds {on_disk} and "
        "#3292 measured 36, so a green seeded run says nothing about the corpus "
        "the claim node grades")


# --------------------------------------------------------------------------- #
# architecture/vllm.md §2.1 — where the Xid 79 report lives (#3300)
# --------------------------------------------------------------------------- #

#: The three claims §2.1 made about the unit's `Documentation=` line, in the
#: whitespace-collapsed spelling `_flat` produces. The page is hand-wrapped, so all
#: three cross a newline in the bytes and none of them may be matched raw (the
#: failure #2194 lost a node to). Each is a sentence the page sent a reader away
#: with while the line it discusses was dead: the report was findable, the prose told
#: them not to look, and the work of repointing it was forwarded to an item that
#: closed 2026-10-24 with the repo half unattempted.
RETIRED_XID79_DOC_CLAIMS = (
    "which has never existed in this tree",
    "do not go looking for it there",
    "is pointing it at the report above",
)

#: §2.1 as the shipped page carried those claims, quoted from `architecture/vllm.md`
#: before #3300 rewrote the paragraph. It is a fixture, not a live citation, and it is
#: the only place in this repo where the dead `/home/alansrobotlab/lloyd/…` target is
#: still written down — deliberately, because the node below proves the absence check
#: can fire by firing on this instead.
XID79_STALE_PARAGRAPH = (
    "The unit's own `Documentation=` line points at\n"
    "`file:///home/alansrobotlab/lloyd/gpu-xid79-falloff-report.md`, which has\n"
    "never existed in this tree. Harmless, but do not go looking for it there — the\n"
    "line is the one route from `systemctl status nvidia-power-limit.service` to why\n"
    "the clamp exists at all, so a reader under an incident takes a dead path: #3138\n"
    "is pointing it at the report above, in both the repo copy and the installed\n"
    "one."
)


def _vllm_subsection(heading_prefix: str) -> str:
    """One `### N.N …` subsection of `architecture/vllm.md`, up to the next heading.

    `_section()` windows on `## `, and #1787's lesson is that a `### ` child read
    through it runs to the next `## ` — here that would be §2.2 onward, so a retired
    sentence that survived in §2.5 would pass as §2.1's. The §2.5 decoy paragraph is
    explicitly not this node's business (#3138 ruled it a separate change), and the
    narrow window is what keeps that true rather than merely claimed.
    """
    text = _text("vllm.md")
    m = re.search(rf"^### {re.escape(heading_prefix)}.*?$(.*?)(?=^### |^## |\Z)",
                  text, re.MULTILINE | re.DOTALL)
    assert m, f"no '### {heading_prefix}…' subsection in vllm.md"
    return m.group(1)


def _xid79_claim_gaps(text: str) -> list[str]:
    """Which retired §2.1 claims this text still makes, read through `_flat`."""
    flat = _flat(text)
    return [phrase for phrase in RETIRED_XID79_DOC_CLAIMS if phrase in flat]


def test_vllm_section_2_1_sends_the_reader_to_the_report_and_names_no_forward():
    """Clause 4: the paragraph about the unit's doc line states where the report is.

    The positive half is the one thing an incident reader needs: the path, spelled
    `~/rma/gpu-xid79-falloff-report.md`, resolving against the passwd home for the
    same reason `_resolve` gives — inside a gate `Path.home()` is the round's symlink
    farm, which holds no `rma/`. The negative half retires the three phrases above,
    and the item's third requirement is the one a reword most easily loses: forwarding
    a reader to `#3138` as work in progress. That item closed 2026-10-24 with the repo
    half unattempted, and a closed item is not an owner, so the whole subsection is
    checked for the number rather than for one phrasing of the forward.

    The fixture is what makes this a test rather than a description. It is the retired
    paragraph quoted off the page, and if the reader stopped flagging on it, the
    absence asserted first would be a pattern that could never have been violated —
    the green light fixed on.
    """
    body = _vllm_subsection("2.1")

    assert "`~/rma/gpu-xid79-falloff-report.md`" in body, (
        "§2.1 no longer states where the Xid 79 report lives, so the paragraph "
        "discussing the unit's documentation line has lost the target it points at")
    assert (ACCOUNT_HOME / "rma/gpu-xid79-falloff-report.md").is_file(), (
        "the path §2.1 states does not resolve against the account home, which is the "
        "same dead-path bug this round exists to close")

    assert not _xid79_claim_gaps(body), (
        f"§2.1 still sends a reader away from the report: {_xid79_claim_gaps(body)}")
    assert "#3138" not in body, (
        "§2.1 still forwards to a closed item as if the repointing were in progress; "
        "#3138 closed 2026-10-24 with the repo half unattempted")
    assert "systemctl status nvidia-power-limit.service" in _flat(body), (
        "the reason the line matters at all is that it is what `systemctl status` "
        "prints under an incident; the paragraph has to keep saying so")

    assert _xid79_claim_gaps(XID79_STALE_PARAGRAPH) == list(RETIRED_XID79_DOC_CLAIMS), (
        "the three retired phrases did not all fire on the paragraph they were taken "
        "out of, so the absence asserted above is a pattern that could never have "
        "matched this page")
    assert "#3138" in XID79_STALE_PARAGRAPH, (
        "the fixture no longer carries the forward the section is required to drop, "
        "so the check on the live page would pass on a paragraph that kept it")


# --------------------------------------------------------------------------- #
# authority-surfaces.md's decision ladder: the Bash-substrate row (#3564)
#
# The ladder's only sandbox row was row 4, `agent_mcp/_tool_sandbox.py`, whose
# Sessions-answered column says "Bench and eval sessions". There is a second
# sandbox over the same verb — `agent_mcp/_path_sandbox.py`, which bwrap-binds the
# protected trees read-only into every Bash child of every session that is NOT
# bench/eval — and no row named it, while the doc's own completeness rule says a
# guard with no row is the doc being wrong. The row is the whole fix: the alarm
# half shipped earlier in `431ef5d2` (#2320), so the nodes below grade the row and
# the numbering it disturbed, and assert against the tree that the symbols it cites
# are still there.
# --------------------------------------------------------------------------- #

#: One ladder row: `| N | Surface | Module | Question |`. The header (`| # |`) and
#: the separator (`|---|`) cannot match, since the first cell has to be a number.
_LADDER_ROW = re.compile(r"^\|\s*(\d+)\s*\|\s*([^|]*)\|\s*([^|]*)\|([^|]*)\|",
                         re.MULTILINE)

_SUBSTRATE_MODULE = "agent_mcp/_path_sandbox.py"


def _ladder_rows(text: str) -> list[tuple[int, str, str, str]]:
    """`(N, Surface, Module, Question)` for every row of the ladder table.

    Extracted from the section rather than grepped from the file, so a table copied
    anywhere else in the doc cannot satisfy these nodes — and so the row count the
    prose quotes can be compared against a parse instead of against another number.
    """
    parts = text.split("## The ladder", 1)
    assert len(parts) == 2, (
        "authority-surfaces.md lost its `## The ladder` heading, so every node here "
        "would be reading a table that is not the one the doc points at")
    table = parts[1].split("\n## ", 1)[0]
    return [(int(n), surf.strip(), mod.strip(), ques.strip())
            for n, surf, mod, ques in _LADDER_ROW.findall(table)]


def _substrate_rows(rows: list[tuple[int, str, str, str]]) -> list:
    """Ladder rows whose MODULE cell names the Bash substrate.

    Module-cell-only, deliberately: the row's whole claim is which sessions the
    substrate covers, and a module named in the Question cell instead says nothing
    about what enforces it.
    """
    return [r for r in rows if _SUBSTRATE_MODULE in r[2]]


def _body(text: str) -> str:
    """Everything above `## Review log`, where dated numbering claims live."""
    body = text.split("## Review log", 1)[0]
    assert len(text.split("## Review log", 1)) == 2, (
        "authority-surfaces.md lost its `## Review log` heading; without it the "
        "citation node cannot scope itself and starts policing records it must not")
    return body


def test_authority_ladder_has_a_row_for_the_bash_substrate():
    """#3564 clause 1: the substrate that covers every non-bench session is in the
    table, in the column that says what enforces it.

    The doc's reason for demanding rows is that "a guard's position in the ladder is
    only real if every caller passes it". Row 4 passes that test for bench and eval
    sessions; the surface covering every OTHER session was the one missing, so a
    reader of the ladder concluded the interactive turn's shell had no kernel-level
    write guard at all.
    """
    rows = _ladder_rows(_text("authority-surfaces.md"))
    assert rows, "no ladder rows parsed — the table's shape changed, not its content"
    hit = _substrate_rows(rows)
    assert len(hit) == 1, (
        f"{_SUBSTRATE_MODULE} appears in {len(hit)} Module cells; the substrate is one "
        "surface and a second row for it is a second definition of the same guard")
    _, surf, mod, ques = hit[0]
    row_text = " ".join((surf, mod, ques))
    assert re.search(r"not\*\* bench/eval|not bench/eval", row_text), (
        f"the substrate row does not say it covers sessions that are NOT bench/eval "
        f"(which is the whole distinction from row 4): {row_text[:260]!r}")
    assert re.search(r"[Bb]ash", row_text), (
        "the substrate row never says Bash, so a reader cannot tell which verb it "
        "sits on — the row exists to answer 'can a shell child write here'")
    assert (ROOT / _SUBSTRATE_MODULE).is_file(), (
        f"{_SUBSTRATE_MODULE} is cited by the ladder but is not a file on this tree")

    # That the Module column is load-bearing is shown, not claimed: moving the path
    # into the Question cell and leaving a plausible module in the column must leave
    # the row undiscoverable by the check above.
    moved = _text("authority-surfaces.md").replace(
        f"| `{_SUBSTRATE_MODULE}` |", "| `app/harness/safety.py` |", 1)
    assert moved != _text("authority-surfaces.md"), (
        "the seeded move did not take, so the assertion below proves nothing")
    assert not _substrate_rows(_ladder_rows(moved)), (
        "a row whose Module cell names a different module is still found by "
        "_substrate_rows, so the column being checked is not the one this node grades")


def test_authority_substrate_row_names_the_bind_list_derivation():
    """#3564 clause 2: the row states WHERE the shell's read-only set comes from, by
    symbol, and the symbols are checked against the module.

    Two separately defined sets is the failure this doc names over and over. The
    substrate's bind list is derived from the write deny set in one expression, and
    the row has to carry that relationship — a reader deciding whether a new
    protected tree is protected from the shell should not have to open the module to
    find out, and a rename should rot the row rather than leave it smoothly wrong.
    """
    rows = _ladder_rows(_text("authority-surfaces.md"))
    hit = _substrate_rows(rows)
    assert hit, f"no ladder row names {_SUBSTRATE_MODULE}, so there is nothing to grade"
    row_text = " ".join(hit[0][1:])
    for sym in ("PROTECTED_SHELL_RO_ROOTS", "PROTECTED_WRITE_ROOTS"):
        assert sym in row_text, (
            f"the substrate row does not name {sym}, so it states an outcome instead of "
            "the derivation the row exists to record")
    assert re.search(r"derived|derivation", row_text, re.I), (
        "both symbols are present but the row never says one is DERIVED from the "
        "other, which is the property that keeps the two sets from drifting")

    src = (ROOT / "app/harness/protected_paths.py").read_text(encoding="utf-8")
    for sym in ("PROTECTED_SHELL_RO_ROOTS", "PROTECTED_WRITE_ROOTS"):
        assert re.search(rf"^{sym}\b", src, re.MULTILINE), (
            f"{sym} is no longer a module-level name in app/harness/protected_paths.py, "
            f"so the ladder row cites a symbol that has moved — re-point the row")
    assign = re.search(r"^PROTECTED_SHELL_RO_ROOTS.*?\n\)", src, re.MULTILINE | re.DOTALL)
    assert assign, (
        "PROTECTED_SHELL_RO_ROOTS is no longer a single module-level tuple literal, so "
        "the derivation the row states has to be re-read before the row is trusted")
    assert "PROTECTED_WRITE_ROOTS" in assign.group(0), (
        "PROTECTED_SHELL_RO_ROOTS no longer mentions PROTECTED_WRITE_ROOTS in its own "
        "definition: the sets are separately defined now, and the row's claim that one "
        "is derived from the other is false")


def test_authority_substrate_row_names_the_witness_for_its_off_state():
    """#3564 clause 3: the row says what `fallback: true` IS, and who grades it.

    The substrate's degraded state is total and silent — bwrap missing or the profile
    failing means the shell child runs unsandboxed, and a green `/health` says nothing
    either way. #3564 asked whether anything alarms on the field; it does since
    `431ef5d2` (#2320), so the row carries the name of that check rather than
    re-describing it, and this node checks the check is still the one that reads it.
    """
    rows = _ladder_rows(_text("authority-surfaces.md"))
    hit = _substrate_rows(rows)
    assert hit, f"no ladder row names {_SUBSTRATE_MODULE}, so there is nothing to grade"
    row_text = " ".join(hit[0][1:])
    assert "fallback" in row_text, (
        "the row never uses the word `fallback`, so a reader who sees the field on "
        "/state cannot connect it to the ladder")
    assert re.search(r"unsandbox|un-sandbox", row_text, re.I), (
        "`fallback` is named without saying in words that the command then runs "
        "UNSANDBOXED — the field is only meaningful as that consequence")
    assert "scripts/service_health_check.py" in row_text, (
        "the row names no witness for the off-state; a status key nobody alarms on is "
        "the silent-total-off failure the item was written about")

    chk = (ROOT / "scripts/service_health_check.py").read_text(encoding="utf-8")
    assert re.search(r'^PATH_SANDBOX_KEY\s*=\s*"protected_path_sandbox"', chk,
                     re.MULTILINE), (
        "scripts/service_health_check.py no longer publishes the "
        "protected_path_sandbox key, so the row points its off-state at a check that "
        "does not read it")
    body = re.search(r"^def check_path_sandbox\b.*?(?=^def |\Z)", chk,
                     re.MULTILINE | re.DOTALL)
    assert body, (
        "check_path_sandbox is gone from scripts/service_health_check.py; the row's "
        "claim that a nameable alarm exists needs re-deriving before it is repeated")
    assert '"fallback"' in body.group(0) or "'fallback'" in body.group(0), (
        "check_path_sandbox no longer reads the `fallback` field, so the ladder's "
        "witness for the off-state is a pointer to a check that ignores it")
    assert re.search(r"\bred\b", body.group(0)), (
        "check_path_sandbox no longer grades anything red, so the row's off-state has a "
        "reader but no alarm — which is the state #3564 asked to be made nameable")


def test_authority_ladder_citations_resolve_after_the_row_was_inserted():
    """#3564 clause 4: the ladder is referenced by number in prose, and a new row in
    the middle moves every number below it.

    Above `## Review log`, the doc says "asks layer 10 first", "a superset of layer 6",
    "the protected-write escape in layer 3" and "fifteen rows above" — the first two
    moved again when #3560 inserted the capability-ceiling row at 7. Each has to
    resolve against the table the reader can see. Below that heading, `row 1` / `row 3`
    / `row 5` are dated records of the numbering of their time — the doc says so about
    its own entries — so they are excluded, and this node's exclusion is asserted to
    be doing work rather than being a no-op slice.
    """
    text = _text("authority-surfaces.md")
    rows = _ladder_rows(_body(text))
    assert rows, "no ladder rows parsed above the Review log"
    nums = [n for n, *_ in rows]
    assert nums == list(range(1, len(nums) + 1)), (
        f"the ladder's first cells are {nums}; a gap or a repeat means the numbers "
        "prose cites no longer identify rows, which is the hazard of inserting a row")

    cited = [int(m) for m in re.findall(r"\blayer[s]?\s+(\d+)\b|\brow[s]?\s+(\d+)\b",
                                        _body(text), re.I) for m in m if m]
    assert cited, (
        "no layer/row citation found above the Review log — either the prose stopped "
        "citing the ladder or the extraction broke; a check over an empty set reports "
        "clean on any numbering")
    dangling = sorted({c for c in cited if c not in nums})
    assert not dangling, (
        f"prose cites {dangling}, which is not a row of the ladder (rows {min(nums)}"
        f"-{max(nums)}): a row was inserted or removed and the citations did not move "
        "with it")

    stated = re.search(r"(\d+|\w+[- ]\w+|\w+) rows above", _body(text))
    assert stated, (
        "the completeness paragraph no longer states the row count, so the sentence "
        "that tells a reader to check every row has lost its number to verify")
    assert _word_to_int(stated.group(1)) == len(nums), (
        f"the prose says {stated.group(1)!r} rows and the table parses to {len(nums)}: "
        "the count sentence is the thing a reader trusts when a row is missing")

    # The Review-log exclusion must be load-bearing, and both directions of the
    # numbering rule must be able to fail.
    log = text.split("## Review log", 1)[1]
    log_cites = [int(m) for m in re.findall(r"\brow[s]?\s+(\d+)\b", log, re.I)
                 for m in m if m]
    assert log_cites, (
        "the Review log holds no `row N` mention, so scoping the check above to the "
        "body is untested and would silently start rewriting dated records")
    whole = [int(m) for m in re.findall(r"\blayer[s]?\s+(\d+)\b|\brow[s]?\s+(\d+)\b",
                                        text, re.I) for m in m if m]
    assert len(whole) > len(cited), (
        f"the body sees {len(cited)} citations and the whole file {len(whole)} — equal "
        "counts mean the split excludes nothing, so the dated records are being graded "
        "as live claims")

    # That the dangling check can fail is proved on the mutation an insertion
    # actually risks: a `layer N` citation left standing past the top of the table.
    # Out of range now that the ladder runs 1-15, so it has to be caught rather than
    # read as fine. (#3560 is the second row inserted mid-table, and the citation
    # seeded here was `layer 8` before #3564 and `layer 9` before that — a row added
    # above it is exactly what moves it.)
    stale = _body(text).replace("asks layer 10 first", "asks layer 16 first", 1)
    assert stale != _body(text), (
        "the seeded stale citation did not take, so the assertion below proves nothing")
    caught = sorted({int(m.group(1) or m.group(2))
                     for m in re.finditer(r"\blayer[s]?\s+(\d+)\b|\brow[s]?\s+(\d+)\b",
                                          stale, re.I)} - set(nums))
    assert caught, (
        "a citation to layer 16 of a fifteen-row table is not reported dangling, so "
        "the numbering check above is not the thing keeping the ladder honest")


def _word_to_int(token: str) -> int:
    """`fourteen` -> 14, `14` -> 14. Spelled out because the doc spells it out."""
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
             "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
             "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
             "sixteen": 16}
    t = token.strip().lower().strip("-")
    if t.isdigit():
        return int(t)
    assert t in words, f"cannot read a row count out of {token!r}"
    return words[t]


# --------------------------------------------------------------------------- #
# #3560 — the capability ceiling as a row of the ladder.
#
# The doc's own thesis is that a guard living on one of two surfaces is not a
# guard, and the defect #3560 files is that thesis turned on the ladder itself:
# the `app/tool_bans.py` row is the table's only answer to "which tools may an
# unattended turn call at all", and it describes deny lists. That stopped being
# the deciding mechanism on 2026-10-06, when `app/harness/capabilities.py`
# (#2269) began compiling `allowed = pool − declared` per worker source and
# handing it to the pre-existing `RunOptions.allowed_tools` layer. A reviewer
# auditing a new unattended write route against this ladder found one
# tool-filtering mechanism and never learned that a second, stricter one refuses
# calls whose names appear in no deny list — and the doc's closing instruction
# sends that reviewer to "the N rows above", so a missing row is invisible
# exactly where the doc claims a missing row would be visible.
#
# Every node below extracts from the doc and compares it against the module, the
# file's standing rule, so what fails is drift and not a reworded sentence. The
# declaring-source set is read out of `SOURCE_CAPABILITIES` by AST rather than
# imported: importing the module drags in `app.harness.policy` and the tool
# roster, and a doc node that dies on an import reads the same as one that dies
# on the doc.
# --------------------------------------------------------------------------- #

_CEILING_MODULE = "app/harness/capabilities.py"
_BANS_MODULE = "app/tool_bans.py"
_SCHEDULED_CEILING_MODULE = "app/scheduled_ceiling.py"

#: The three names the row must carry, cited as symbols. A line number copied
#: into a new row is stale before the round lands — the rule
#: `test_authority_surfaces_cites_the_denied_paths_by_symbol_not_line` exists
#: for, and it is why the row is checked for `path:NNN` spans rather than trusted.
_CEILING_SYMBOLS = ("SOURCE_CAPABILITIES", "envelope_for", "loop._allow_list_hidden")

#: A `path:NNN` citation. Narrow on purpose: `#2269` and `P3` are issue ids, not
#: citations, and a pattern that fired on those would grade prose instead of
#: pointers.
_ROW_LINE_CITATION = re.compile(r"[\w./-]+\.(?:py|md|jsonl|json|ts|js|yaml):\d+")

_ROW_COUNT_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
                7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven",
                12: "twelve", 13: "thirteen", 14: "fourteen", 15: "fifteen",
                16: "sixteen"}


def _rows_naming(rows: list[tuple[int, str, str, str]], module: str) -> list:
    """Ladder rows whose MODULE cell names `module`.

    Module-cell only, for the reason `_substrate_rows` gives: a module named in
    the Question cell says nothing about what enforces it. It also means the
    ceiling row, which cites `app/tool_bans.py` in prose to point at its floor,
    cannot be mistaken for the bans row or the other way round.
    """
    return [r for r in rows if module in r[2]]


def _declared_sources() -> list[str]:
    """The keys of `SOURCE_CAPABILITIES`, off the module's own AST.

    `SOURCE_CAPABILITIES: dict[str, tuple[str, ...]] = {...}` is an
    `ast.AnnAssign`, not an `ast.Assign` — a walker that matches only the latter
    finds no node and a count taken from it is zero, which is how a check of this
    shape passes on a module it never read.
    """
    src = (ROOT / _CEILING_MODULE).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                and node.target.id == "SOURCE_CAPABILITIES"):
            assert isinstance(node.value, ast.Dict), (
                f"{_CEILING_MODULE}: SOURCE_CAPABILITIES is no longer a dict literal, "
                "so the declaring-source set has to be re-read before the row quotes it")
            return [k.value for k in node.value.keys]
    raise AssertionError(
        "SOURCE_CAPABILITIES has no module-level annotated assignment any more; the "
        "ceiling row's source count has no referent to be checked against")


def _sentences(text: str) -> list[str]:
    """Sentence spans of one table cell.

    The clauses of #3560 are each satisfied by ONE sentence in a specific row,
    so the assertions are per sentence: a row that says "floor" in one cell and
    "ceiling" in another, unconnected, has stated nothing.
    """
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def _states_the_floor_relation(sentence: str) -> bool:
    """Does this sentence say the deny tuples are the floor AND who narrows further?"""
    return bool(re.search(r"\bfloor\b", sentence, re.I)
                and re.search(r"ceiling", sentence, re.I)
                and re.search(r"narrow|stricter|further|more\s+than", sentence, re.I))


def _states_the_ceiling_relation(sentence: str) -> bool:
    """The reciprocal: a sentence naming the bans module and calling it the floor."""
    return bool(_BANS_MODULE in sentence and re.search(r"\bfloor\b", sentence, re.I))


def _asserts_enforcement(sentence: str) -> bool:
    """Does this sentence claim enforcement has happened, rather than naming the
    switch that would start it or negating it?

    `enforce` is legitimate in exactly two spellings on this row: as the value in
    `LLOYD_SCHEDULED_CEILING_MODE=enforce`, which is what an operator would set,
    and inside an explicit negation ("rather than enforced"). Anything else is the
    row claiming the flip already happened, which it has not (#2670 shipped shadow
    and owed entry 1 is the flip).
    """
    residue = re.sub(r"`?LLOYD_SCHEDULED_CEILING_MODE=enforce`?", "", sentence)
    residue = re.sub(r"(?i)\b(?:rather than|not|never)\s+enforce\w*", "", residue)
    return "enforc" in residue.lower()


def _qualifies_the_scheduled_posture(sentence: str) -> bool:
    """A sentence about the scheduled compile that says `shadow`, conditionally."""
    return bool(re.search(r"\bshadow\b", sentence)
                and re.search(r"\bunless\b", sentence, re.I)
                and not _asserts_enforcement(sentence))


def _bump_count_word(token: str) -> str:
    """`six` -> `seven`, `6` -> `7`. The seeded mutation the can-fail checks use."""
    n = _word_to_int(token)
    assert n + 1 in _ROW_COUNT_WORDS, f"no word for {n + 1}"
    return str(n + 1) if token.strip().isdigit() else _ROW_COUNT_WORDS[n + 1]


def _created_entry_count(normalised: str) -> int:
    """The surface count stated by the doc's own 2026-09-28 created entry."""
    m = re.search(r"All (\w+) surfaces read from this tree at", normalised)
    assert m, (
        "the 2026-09-28 created entry no longer states its surface count in its own "
        "words, so this node cannot tell a preserved record from a rewritten one")
    return _word_to_int(m.group(1))


def test_authority_ladder_has_a_row_for_the_capability_ceiling():
    """#3560 clause 1: the ceiling is a row, in the column that says what enforces
    it, and it cites the mechanism by symbol instead of by line.

    Row 5 of the doc's own thesis is that a reader of the ladder should be able
    to find the guard from the ladder. Before this the only tool-availability row
    named `app/tool_bans.py` and its two tuples, so a reviewer of a new unattended
    write route concluded the deny union was the whole filter. The symbols are
    re-checked against the modules on this tree so the row cannot cite a name that
    has moved, and the whole row is scanned for `path:NNN` because a fresh line
    number is born stale.
    """
    text = _text("authority-surfaces.md")
    rows = _ladder_rows(text)
    assert rows, "no ladder rows parsed — the table's shape changed"
    hit = _rows_naming(rows, _CEILING_MODULE)
    assert len(hit) == 1, (
        f"{_CEILING_MODULE} appears in {len(hit)} Module cells; the ceiling is one "
        "surface and a second row for it is a second definition of the same guard")
    n, surf, mod, ques = hit[0]
    row_text = " ".join((surf, mod, ques))

    for sym in _CEILING_SYMBOLS:
        assert sym in row_text, (
            f"the ceiling row never names {sym}, so it names an outcome instead of the "
            "mechanism a reviewer has to go read")
    assert not _ROW_LINE_CITATION.search(row_text), (
        f"the ceiling row carries a line citation "
        f"({_ROW_LINE_CITATION.findall(row_text)[0]!r}); this doc cites symbols, because "
        "a line number copied into a row is stale before the round lands")

    # The derivation belongs in the Question cell: that is the cell that answers
    # the question the row exists to answer, and a row that states it only in the
    # Surface cell has labelled itself without saying what it decides.
    assert "RESULT block" in ques, (
        "the Question cell does not say the reachable set is what the source's own "
        "RESULT block can consume, which is the derivation the item asked to record")
    assert re.search(r"census|measured|call count", ques, re.I), (
        "the Question cell states the derivation without saying it was MEASURED, so a "
        "reader cannot tell it from a hand-kept list")
    assert re.search(r"hand-kept|hand kept|not hand|instead of the list|rather than "
                     r"hand", ques, re.I), (
        "the Question cell never contrasts the derivation with hand-keeping, which is "
        "the distinction the row was filed for")

    caps = (ROOT / _CEILING_MODULE).read_text(encoding="utf-8")
    assert re.search(r"^SOURCE_CAPABILITIES\b", caps, re.MULTILINE), (
        "SOURCE_CAPABILITIES is no longer a module-level name in "
        f"{_CEILING_MODULE}, so the row cites a symbol that has moved")
    assert re.search(r"^def envelope_for\b", caps, re.MULTILINE), (
        f"envelope_for is no longer defined in {_CEILING_MODULE}, so the row's single "
        "compile point is a pointer into a module that no longer has it")
    loop = (ROOT / "app/harness/loop.py").read_text(encoding="utf-8")
    assert re.search(r"^def _allow_list_hidden\b", loop, re.MULTILINE), (
        "loop._allow_list_hidden is gone from app/harness/loop.py; the row says the "
        "envelope is what hides the catalog, and that claim needs re-deriving")

    # That the Module column is load-bearing is shown, not claimed.
    moved = text.replace(f"| `{_CEILING_MODULE}` |", f"| `{_BANS_MODULE}` |", 1)
    assert moved != text, (
        "the seeded move did not take, so the assertion below proves nothing")
    assert not _rows_naming(_ladder_rows(moved), _CEILING_MODULE), (
        "a row whose Module cell names a different module is still found as the "
        "ceiling row, so the column being graded is not the one the clause names")


def test_authority_ceiling_row_states_the_source_count_the_module_actually_has():
    """#3560 clause 2: the declaring-source count is the module's, not the item's.

    The item was written saying four sources declare a set; the module had six
    keys the same day. A count quoted into prose from a report is the shape of
    that error, so this node parses `SOURCE_CAPABILITIES` from the tree the round
    is graded on and refuses a row whose number or names disagree with it.
    """
    declared = _declared_sources()
    assert declared, "SOURCE_CAPABILITIES parsed to no keys, so the count is ungraded"
    rows = _ladder_rows(_text("authority-surfaces.md"))
    hit = _rows_naming(rows, _CEILING_MODULE)
    assert hit, f"no ladder row names {_CEILING_MODULE}, so there is nothing to grade"
    row_text = " ".join(hit[0][1:])

    m = re.search(r"\b(\d+|[a-z]+) sources declare\b", row_text, re.I)
    assert m, (
        "the ceiling row states no declaring-source count, so a reader cannot check it "
        "against the module — the item's own 'four' is what an unchecked count becomes")
    assert _word_to_int(m.group(1)) == len(declared), (
        f"the row says {m.group(1)!r} sources declare a set and {_CEILING_MODULE} has "
        f"{len(declared)} keys in SOURCE_CAPABILITIES: the sentence ships already-wrong")

    for name in declared:
        assert f"`{name}`" in row_text, (
            f"{name} declares a ceiling in the module but is not named by the row, so "
            "the count is right and the sentence it counts is still wrong")

    tok = m.group(1)
    wrong = row_text.replace(f"{tok} sources declare",
                             f"{_bump_count_word(tok)} sources declare", 1)
    assert wrong != row_text, (
        "the seeded off-by-one did not take, so the assertion below proves nothing")
    assert _word_to_int(re.search(r"\b(\d+|[a-z]+) sources declare\b", wrong,
                                  re.I).group(1)) != len(declared), (
        "a declaring-source count one off the module's own dict reads as fine, so the "
        "check above is not comparing the row to the tree")


def test_authority_bans_row_and_ceiling_row_state_floor_and_ceiling():
    """#3560 clause 3: the two rows say, in one sentence each, which is the floor.

    The distinction is not rhetorical: `envelope_for` subtracts `extra_disallowed`
    from the declared set precisely so the two layers cannot disagree about what a
    turn is told it may call, and a reader who thinks the deny union is the whole
    answer audits the wrong layer. Each half is graded as ONE sentence carrying
    both halves of the relation, because two unrelated sentences in one cell say
    nothing; the reciprocal pointer is to the bans module by name, so a future
    insertion cannot leave it pointing at a neighbour by number alone.
    """
    rows = _ladder_rows(_text("authority-surfaces.md"))
    bans = _rows_naming(rows, _BANS_MODULE)
    ceiling = _rows_naming(rows, _CEILING_MODULE)
    assert len(bans) == 1, (
        f"expected exactly one ladder row whose Module cell is {_BANS_MODULE}, got "
        f"{len(bans)} — the floor half of the relation has no single home")
    assert len(ceiling) == 1, (
        f"expected exactly one ladder row whose Module cell is {_CEILING_MODULE}, got "
        f"{len(ceiling)}")

    bans_text = " ".join(bans[0][1:])
    ceil_text = " ".join(ceiling[0][1:])

    assert [s for s in _sentences(bans_text) if _states_the_floor_relation(s)], (
        "the bans row never says in one sentence that its tuples are the FLOOR and "
        "that the ceiling row narrows an unattended turn further — the row's own text "
        "already mentioned `_standing_bans`, so naming the module is not the relation")

    assert [s for s in _sentences(ceil_text) if _states_the_ceiling_relation(s)], (
        f"the ceiling row carries no reciprocal pointer to {_BANS_MODULE} as the floor, "
        "so the pair reads as two unrelated filters instead of one compile")

    stripped = bans_text.replace("capability-ceiling row", "row below", 1)
    assert stripped != bans_text, (
        "the seeded pointer-removal did not take, so the assertion below proves nothing")
    assert not [s for s in _sentences(stripped) if _states_the_floor_relation(s)], (
        "a bans row that no longer points at the ceiling row still passes, so the word "
        "'floor' alone is doing all the work and the pointer is ungraded")


def test_authority_ceiling_row_keeps_the_scheduled_task_compile_recorded():
    """#3560 clause 4: two postures, and the row asserts nothing stronger.

    A direct worker turn is dispatched under the compiled envelope today. The
    scheduled-task compile is not: `app/scheduled_ceiling.py::mode` answers
    `shadow` unless an operator sets `LLOYD_SCHEDULED_CEILING_MODE=enforce`, and a
    shadow turn is dispatched with `allowed_tools=None`, byte-identical to the
    pre-ceiling compile, with the would-refused names written to a ledger instead.
    Every sentence in the row that mentions the scheduled path therefore has to
    carry the qualification, and this node also re-reads the module to prove the
    default is still shadow — a row that quietly says "enforced" is exactly the
    fresh false claim this doc's own review log keeps catching.
    """
    rows = _ladder_rows(_text("authority-surfaces.md"))
    hit = _rows_naming(rows, _CEILING_MODULE)
    assert hit, f"no ladder row names {_CEILING_MODULE}, so there is nothing to grade"
    row_text = " ".join(hit[0][1:])

    worker = [s for s in _sentences(row_text)
              if re.search(r"\bworker\b", s, re.I)
              and re.search(r"dispatch(ed)? under|runs under|is what the turn", s, re.I)]
    assert worker, (
        "the row does not say the compiled envelope is what a direct worker turn is "
        "dispatched under, which is the posture the ceiling actually has today")

    assert "LLOYD_SCHEDULED_CEILING_MODE" in row_text, (
        "the row never names the switch, so a reader cannot tell what would change "
        "the scheduled-task posture or where to look")

    # A sentence ABOUT THE SCHEDULED COMPILE must carry the qualification. A sentence
    # that merely lists `scheduled-task` among the declaring sources states no
    # posture and is not in scope — grading it would force the enumeration to carry
    # a shadow clause it has nothing to do with, which is how a check like this one
    # gets weakened out of existence later.
    sched = [s for s in _sentences(row_text)
             if re.search(r"scheduled", s, re.I)
             and re.search(r"mode\(\)|LLOYD_SCHEDULED_CEILING_MODE|compile|dispatch|"
                           r"allowed_tools|ledger", s)]
    assert sched, (
        "no sentence of the row states the scheduled-task compile's posture, so the "
        "two postures are not distinguished and the row cannot be graded on clause 4")
    for s in sched:
        assert _qualifies_the_scheduled_posture(s), (
            f"a sentence about the scheduled compile is not qualified as shadow-with-a-"
            f"named-flip: {s[:220]!r}")

    # "Asserts nothing stronger", graded over the WHOLE row rather than only the
    # scheduled sentences: the overstatement this clause forbids is one sentence
    # long and would as easily sit in the sentence about the compile point.
    overstates = [s for s in _sentences(row_text) if _asserts_enforcement(s)]
    assert not overstates, (
        f"the row asserts enforcement ({overstates[0][:220]!r}); the only legitimate "
        "uses of that word here are the env switch's value and an explicit negation")

    sc = (ROOT / _SCHEDULED_CEILING_MODULE).read_text(encoding="utf-8")
    assert re.search(r'^MODE_ENV = "LLOYD_SCHEDULED_CEILING_MODE"', sc, re.MULTILINE), (
        f"{_SCHEDULED_CEILING_MODULE} no longer publishes the env switch the row names")
    body = re.search(r"^def mode\(\).{0,400}?(?=^def |^LEDGER_ENV|\Z)", sc,
                     re.MULTILINE | re.DOTALL)
    assert body, "mode() is gone from the scheduled-ceiling module; re-read the posture"
    assert "MODE_ENFORCE if" in body.group(0) and "MODE_SHADOW" in body.group(0), (
        "mode() no longer defaults to shadow unless an operator says enforce, so the "
        "row's two-posture sentence has to be rewritten before it is repeated")

    merged = row_text.replace("is **shadow** rather than enforced", "is enforced", 1)
    assert merged != row_text, (
        "the seeded posture-flip did not take, so the assertions below prove nothing")
    assert [s for s in _sentences(merged) if _asserts_enforcement(s)], (
        "a ceiling row that states the scheduled-task compile as enforced is not "
        "caught, so the 'nothing stronger' check above is decoration")
    assert not [s for s in _sentences(merged)
                if re.search(r"scheduled", s, re.I)
                and re.search(r"mode\(\)|LLOYD_SCHEDULED_CEILING_MODE|compile|dispatch|"
                              r"allowed_tools|ledger", s)
                and _qualifies_the_scheduled_posture(s)], (
        "the flipped row still satisfies the qualification check, so the shadow clause "
        "is not what is making that check green")


def test_authority_row_count_prose_counts_the_ladder_the_ceiling_row_made():
    """#3560 clause 5: the live count sentence and the dated record are different
    sentences, and only one of them is allowed to move.

    `## What this doc does not cover` ends by sending a reviewer to "the N rows
    above", which is the number that makes a missing row visible — so the node
    derives N from the table rather than comparing it to another number, the way
    the #3564 node does. The 2026-09-28 created entry says "All thirteen surfaces"
    about the tree it read at `f7cf29f4`; the doc says of its own log entries that
    a superseded record is still a record, so that wording is pinned too, and the
    two numbers are asserted to DISAGREE — a log rewritten to today's count is the
    failure this clause forbids.
    """
    text = _text("authority-surfaces.md")
    body = _body(text)
    rows = _ladder_rows(text)
    assert rows, "no ladder rows parsed above the Review log"

    stated = re.search(r"\b(\d+|[a-z]+) rows above\b", body, re.I)
    assert stated, (
        "the completeness paragraph no longer states a row count, so the sentence that "
        "tells a reader to check every row has lost the number to verify")
    live = _word_to_int(stated.group(1))
    assert live == len(rows), (
        f"the prose says {stated.group(1)!r} rows and the table parses to {len(rows)}: "
        "a row was added and the instruction that makes a missing row visible did not "
        "move with it")

    log = text.split("## Review log", 1)[1]
    created = re.search(r"^- \*\*2026-09-28 — created \(#1699\)\.\*\*"
                        r".*?(?=^- \*\*|\Z)", log, re.MULTILINE | re.DOTALL)
    assert created, (
        "the 2026-09-28 created entry is gone or its heading changed, so this node "
        "cannot tell a kept record from a deleted one")
    created_norm = " ".join(created.group(0).split())
    dated = _created_entry_count(created_norm)
    assert dated == 13, (
        f"the dated created entry now reads {dated} surfaces; it recorded the tree at "
        "`f7cf29f4` and its wording is a record, not a live claim")
    assert live != dated, (
        f"the live instruction and the dated record both say {live}: one of them was "
        "rewritten to the other, which is how a doc loses the ability to say what its "
        "own numbers used to mean")

    tampered = created_norm.replace("All thirteen surfaces", "All fifteen surfaces", 1)
    assert tampered != created_norm, (
        "the seeded re-point did not take, so the assertion below proves nothing")
    assert _created_entry_count(tampered) != dated, (
        "rewriting the dated entry to today's row count is not detected, so the "
        "assertion above is not the thing keeping the record's wording intact")


# --------------------------------------------------------------------------- #
# context-window.md §What a rewrite costs — the within-session pairing and the
# re-arm ruling were measured and ruled on 2026-10-02 and are published here,
# not owed on a closed item (#3574, 2026-10-30)
# --------------------------------------------------------------------------- #

#: The sentences-in-shape this rail retires, in the spellings the page carried.
#: `cc45c4ae^`'s pair advertised the within-session pairing as OWED outright ("is owed on
#: #2027", "are owed on #2027"); the arch-review pass that filed this item's wording
#: rewrote them into a deferral to a live item ("no live item owns publishing it — that is
#: #3574", "the other half of #3574"), which is the same rotted ownership wearing a
#: name that had not been closed yet. Both spellings are pinned out: an item that is
#: `status: done` (backlog/2027-…md:2, closed 2026-10-02T00:07:20) cannot own work, and
#: a page that says a finished measurement is still owed is what makes the next pass
#: book an absence that already closed — the #2371 → #2379 → #2397 chain and #2933's
#: sweep prose are the same failure twice.
#:
#: #4150 adds the two that deferred the on-versus-off half: "the on-versus-off pair is
#: owed once the knob runs on real traffic (#3576)" pointed at an item that had already
#: closed, and "a different measurement this page does not hold" described a pair the page
#: could have published all along — it had simply not run the query since #3641 shipped the
#: knob on. Both sentences are gone and the pair is on the page, so both spellings join the
#: list. The knob ships on now; a page that says its on-versus-off half is outstanding
#: books an absence that closed the week the flip landed.
RETIRED_OWNERSHIP_CLAIMS = ("is owed on #2027",
                            "are owed on #2027",
                            "no live item owns publishing it",
                            "the other half of #3574",
                            "pair is owed",
                            "this page does not hold")

#: The section, bounded at the next `## ` exactly as
#: `test_the_rewrite_cost_verdict_names_its_break_sites_and_its_command` bounds it: a
#: deferral retired from the section but left standing in §Review log would be a record
#: of what the page used to claim, which is a different thing and is allowed to stay.
def _rewrite_cost_section() -> str:
    return _section(_text("context-window.md"),
                    "What a rewrite costs, priced per mechanism")


def _ownership_claim_gaps(text: str) -> list[str]:
    """Which retired ownership claims this text still makes.

    One function reads the live section and the fixture below, so the two cannot
    disagree about what the pattern is; the page is hand-wrapped, so a prose span never
    meets raw bytes (see `_flat`).
    """
    flat = _flat(text)
    return [phrase for phrase in RETIRED_OWNERSHIP_CLAIMS if phrase in flat]


def test_the_rewrite_cost_page_no_longer_owes_a_measurement_it_published():
    """Clause 1: neither retired claim survives in the section, and the pattern is
    proven to fire on the sentences it retires.

    The fixture is the four sentences as the page carried them — both the `owed on
    #2027` pair and the `#3574` deferral pair — through the same reader. That is the
    whole point of the node: an absence assertion whose pattern matches nothing anywhere
    is a green light permanently fixed on, and this item was filed BECAUSE a previous
    pass rewrote the two sentences without retiring the claim, so the spelling that
    retired them once is exactly the spelling that has to keep firing.
    """
    body = _rewrite_cost_section()
    assert not _ownership_claim_gaps(body), (
        f"§What a rewrite costs still defers a finished measurement to an item that "
        f"cannot own it: {_ownership_claim_gaps(body)}")

    stale = (
        "The within-session pairing that would settle it — a free turn's next turn "
        "against a noop turn's next turn in the same session — is owed on #2027 and no "
        "controlled ratio is quoted here. "
        "That ruling, and the paired size-controlled ratio, are owed on #2027; nothing "
        "here changes a threshold. "
        "The ratio it produced never reached this page and #2027 has since closed, so no "
        "live item owns publishing it — that is #3574 — and until it does no controlled "
        "ratio is quoted here. "
        "That ruling was made — `closed()` is `passes > 0 and used < rearm`, and `rearm` "
        "is threshold × 0.72 = 151,303 — on 2026-10-02, by #2027's owed-check pass, in "
        "the same pass as the paired ratio; both sit in that item's now-closed log "
        "rather than in a measurement anyone can re-run, which is the other half of "
        "#3574. "
        # #4150 clause 4: the two sentences that deferred the ON-versus-OFF half, quoted
        # as this page carried them. The knob has shipped on since 1f6bf5c7, so a page
        # still saying its on-versus-off pair is outstanding is booking an absence that
        # closed the week the flip landed — and an absence assertion with no sentence
        # behind it would have gone green either way.
        "The on-versus-off pair is owed once the knob runs on real traffic (#3576). "
        "That is a different measurement this page does not hold.")
    unfired = [p for p in RETIRED_OWNERSHIP_CLAIMS if p not in stale]
    assert not unfired, (
        f"{unfired} fired on nothing, so the absence asserted above is at least partly a "
        "pattern that could never have matched this page")
    assert _ownership_claim_gaps(stale) == list(RETIRED_OWNERSHIP_CLAIMS), (
        "the fixture sentences did not all fire through the same reader the page is read "
        "with, so the green above is not the evidence it looks like")


#: What the 2026-10-02 owed-check pass returned and the section now publishes, quoted
#: from `backlog/2027-price-compaction-s-prefix-break-per-mechanism-and-.md`'s
#: `owed_settled` block (its `activity_log` lines are truncated mid-sentence, its
#: front matter is not). Asserted as prose against the page and deliberately NOT
#: recomputed from `usage.db`: `tests/conftest.py:241` refuses the suite against the
#: production tree, a gate worktree's own data root is empty, and a rolling window moves
#: the figures — which is the same reason #2933 pins its three window rows as text (see
#: `MEASURED_PERSISTENCE_WINDOWS`). The re-run over a fresh window is owed-check work,
#: recorded on #3574, not a node.
SETTLED_PAIRING = {
    "paired sessions in the window": "54 paired sessions",
    "the window's own bounds, which the pairing is meaningless without":
        "2026-09-25T01:32:11",
    "sessions holding a free→next pair": "123 sessions hold a free→next pair",
    "sessions holding a noop→next pair": "81 a noop→next pair",
    "sessions holding both arms": "54 hold both",
    "next-turn mean after a freeing turn": "mean 261,400",
    "next-turn median after a freeing turn": "median 164,514",
    "observations after a freeing turn": "55 obs",
    "next-turn mean after a noop turn": "mean 188,094",
    "next-turn median after a noop turn": "median 114,092",
    "observations after a noop turn": "58 obs",
    "within-session delta mean": "mean +61,009",
    "within-session delta median — the number that decided the ruling":
        "median of exactly 0",
    "sign split of the deltas": "26 up / 21 down",
}


def test_the_rewrite_cost_page_publishes_the_measured_pairing_and_its_numbers():
    """Clause 2: every figure the pass returned is on the page, and the page says what
    the figures were measured over.

    The median-zero is the figure that matters and is asserted with its words, not just
    its digits: `median 0` alone would also be true of a section that reported the
    unpaired median, which is not the result. A dropped figure fails the loop; the
    control after it shows the loop reads the section rather than the constant.
    """
    flat = _flat(_rewrite_cost_section())
    for what, figure in SETTLED_PAIRING.items():
        assert _flat(figure) in flat, (
            f"the section no longer states {what} as {figure!r} — the pass returned it "
            "on 2026-10-02 and this page is the only live place it can be read")
    tampered = flat.replace("median of exactly 0", "median of exactly 41,000", 1)
    assert tampered != flat, (
        "the seeded tamper did not take, so the figure loop above is untested")
    still_present = [figure for figure in SETTLED_PAIRING.values()
                     if _flat(figure) in tampered]
    assert len(still_present) == len(SETTLED_PAIRING) - 1, (
        "rewriting the delta median in a copy of the section did not drop exactly one "
        f"figure from the loop above — {len(still_present)} of {len(SETTLED_PAIRING)} "
        "still matched it, so the loop is not reading the numbers off the page")


def test_the_rewrite_cost_page_says_the_pairing_did_not_control_for_size():
    """Clause 3: the negative result is stated in words, and the headline's caveat
    survives the edit that published it.

    This is the sentence the measurement itself returned ("the pairing does not separate
    the size effect from the edit cost: no controlled ratio is quotable"), and it is the
    reason this item's title is wrong: there is no ratio to publish, so what the page
    owed was the negative result. The pre-existing node above already refuses an
    affirmative "is size-controlled"; it is re-asserted here because the edit that
    removed the deferrals is the edit most likely to have removed the caveat with them.
    """
    sec = _rewrite_cost_section()
    flat = _flat(sec)
    NEGATED = "That 51.8× is not size-controlled, and is stated as such."
    assert NEGATED in flat, (
        "the headline's caveat was reworded or dropped while the paragraph around it "
        "was rewritten")
    for phrase in ("the pairing did not separate the size effect from the edit cost",
                   "no size-controlled ratio can be quoted"):
        assert phrase in flat, (
            f"the section stopped saying in words that the pairing came back "
            f"unseparated ({phrase!r}), which is the finding the numbers are there to "
            "carry")
    affirmative = re.compile(r"\bis\s+size-controlled")
    hit = affirmative.search(sec)
    assert hit is None, (
        "the section states a ratio as size-controlled, which the measurement refused: "
        f"…{sec[max(0, hit.start() - 80):hit.end() + 40]}…")
    assert affirmative.search(NEGATED.replace("not ", "")), (
        "the affirmative pattern matches even the doc's own caveat stripped of its "
        "'not', so it was never going to catch a re-write")


# --------------------------------------------------------------------------- #
# context-window.md §What a rewrite costs — the pairing read as two dated
# measurements rather than one design verdict (measured, not owed; #3631,
# 2026-11-02). Same shape as `MEASURED_PERSISTENCE_WINDOWS` above and as
# `SETTLED_PAIRING`: the figures are the artefact, they are quoted as prose,
# and no node opens `usage.db` to recompute them.
# --------------------------------------------------------------------------- #

#: The two sentences #3631 re-tenses. They generalised ONE window's median — the
#: 2026-09-25T01:32:11→2026-10-02T01:32:11 week, whose per-session deltas came back at
#: exactly 0 — into a verdict on the design, and a later re-measure of the identical
#: query over four consecutive 168 h windows and a 672 h one returned positive medians
#: on every one. A page that publishes "needs a different design" while the same design
#: is separating on every window measured since is a page steering readers away from a
#: working measurement, so the shape is pinned as a pattern over the section rather
#: than as these two sentences: the next window that disagrees with a generalised
#: verdict will carry different words.
STALE_VERDICT_GENERALISATION = re.compile(
    r"(?:needs a different design|is a re-measurement, not a missing"
    r"(?: one)?|the whole result of the pairing)")

#: The retired sentences verbatim (the section's `:379-385` before #3631), so the
#: absence below is proven to fire on the text it retires — a live section carrying no
#: generalisation is green today with or without a working pattern, and this item was
#: filed BY the measurement that refuted the verdict, so a green light fixed on a text
#: that can never violate it would be the exact failure mode #3574's
#: `test_the_rewrite_cost_page_no_longer_owes_a_measurement_it_published` was built for.
RETIRED_VERDICT_PROSE = (
    "That is the whole result of the pairing, and it is a negative one: the mean gap is "
    "carried by a few large sessions, so the pairing did not separate the size effect "
    "from the edit cost, and no size-controlled ratio can be quoted from it. Nothing is "
    "owed on it and no ratio is quoted; the 51.8× above stands as the un-controlled "
    "figure it is labelled as. Re-separating size from cost needs a different design "
    "than same-session pairing — refreshing these figures over a later window is a "
    "re-measurement, not a missing one.")


def _stale_verdict_gaps(text: str) -> list[str]:
    """Which un-scoped design verdicts this text generalises, in the order it says them.

    One function reads the live section and the fixture below, so the two cannot
    disagree about what the pattern is; the page is hand-wrapped, so a prose span never
    meets raw bytes (see `_flat`). The generalisation is scoped by SENTENCE, not by
    substring: the section still has to say what the 2026-10-02 run did — the median
    stayed at 0, the mean gap was carried by a few large sessions — so a ban on the
    words would ban the record. What is not allowed is a sentence that draws a
    conclusion about the design or about the completeness of the measurement rather
    than about a dated window: those are the halves that generalise, and each is
    matched here with its own verdict wording attached.
    """
    flat = _flat(text)
    hits = []
    for sentence in re.split(r"(?<=[.!?])\s+", flat):
        if STALE_VERDICT_GENERALISATION.search(sentence):
            hits.append(sentence)
    return hits


def test_the_rewrite_cost_page_scopes_the_negative_result_to_its_own_window():
    """Clauses 1 and 3: the 2026-10-02 figures are kept as a dated measurement, and the
    verdict that generalised them is gone.

    The fixture arm runs FIRST, for the reason `MEASURED_PERSISTENCE_WINDOWS` gives: the
    live section is already free of the generalisation the moment this lands, so the
    absence alone cannot tell a retired verdict from a pattern that never matched
    anything. Then the re-tense is pinned positively, because clause 3's real ask is that
    the page say WHY 2026-10-02 came back unseparated — and the honest answer, measured,
    is that the page does not know: the share of exactly-zero next-turn observations does
    not separate the windows (one later window measured a higher share and still returned
    a positive median), so the section has to refuse the causal story as well as drop the
    verdict. The zero-share figures the item proposed for that explanation
    ("vs 12-16% since") did not reproduce and are published nowhere on the page.

    Every pinned figure survives untouched by this: `SETTLED_PAIRING` is asserted by its
    own node above, and the three phrasings that node refuses — `NEGATED`, the two
    negative phrases — are re-checked here byte-identical, because the re-tense had to be
    written AROUND them, not inside them.
    """
    sec = _rewrite_cost_section()
    flat = _flat(sec)

    assert _stale_verdict_gaps(RETIRED_VERDICT_PROSE), (
        "the retired verdict prose did not fire the pattern, so the absence below is a "
        "green light permanently fixed on a text that can never violate it")
    assert not _stale_verdict_gaps(sec), (
        f"the section generalises a measurement into a design verdict again: "
        f"{_stale_verdict_gaps(sec)} — the same design separated on every window measured "
        "after 2026-10-02, so a general verdict here is now a false claim")

    for phrase in ("That is the result of one dated window, not of the design.",
                   "controls for session size by construction",
                   "re-run over two later windows, each named by its own absolute bounds",
                   "the page offers no explanation for it"):
        assert phrase in flat, (
            f"the section no longer says {phrase!r}, which is the sentence that keeps the "
            "2026-10-02 numbers from being read as the design's last word")

    assert NEGATED_HEADLINE in sec, (
        f"{NEGATED_HEADLINE!r} is no longer byte-identical on the page. It is the one "
        "place the 51.8× headline carries its own caveat, and clause 3 requires it "
        "unchanged — the re-tense goes around it")
    # The two findings the 2026-10-02 run returned stay on the page in the same words,
    # read the way the sibling node reads them (`_flat`, because the page hand-wraps).
    # What makes this more than a restatement of that node is the tamper below: it edits
    # one of the two phrases in a copy of the page and requires the copy to differ.
    for phrase in ("the pairing did not separate the size effect from the edit cost",
                   "no size-controlled ratio can be quoted"):
        assert _flat(phrase) in flat, (
            f"{phrase!r} is no longer on the page: it is what the 2026-10-02 run "
            "returned and stays true of that window however later windows read")
    tampered = " ".join(flat.replace(
        _flat("the pairing did not separate the size effect from the edit cost"),
        "the pairing measured the size effect against the edit cost").split())
    assert _flat("the pairing did not separate the size effect from the edit cost") \
        not in tampered and tampered != flat, (
        "the seeded rewrite of the 2026-10-02 finding did not take, so the two phrase "
        "assertions above are reading a constant rather than the page")

    assert "`2026-09-25T01:32:11`" in flat and "`2026-10-02T01:32:11`" in flat, (
        "the 2026-10-02 run lost its absolute bounds, which is what makes it a dated "
        "measurement rather than a verdict — `SETTLED_PAIRING` pins the figures and this "
        "pins that they are labelled with the window they belong to")


#: The one figure the tamper below edits: the 672 h sign split, the number the "~2:1"
#: reading rests on and the figure most likely to be re-stated from a later window.
REMEASURED_FIGURE_SEEDED = "73 up / 33 down / 6 unchanged"

#: The re-measurement #3631 publishes: the identical pairing query re-run over two
#: windows with their bounds named absolutely. `sqlite3` in read-only mode over
#: `~/lloyd-data/usage.db`, arm from `turn_start.tokens_freed` /
#: `relief_tokens_freed`, next turn by `lead()` over `(partition by session_id order by
#: id)`, one delta per session holding both arms, median over sessions, ISO-string window
#: bounds — the same query that reproduces the 2026-10-02 row to the digit, which is the
#: control that makes these numbers worth publishing.
REMEASURED_PAIRING = {
    "168 h window, lower bound": "`2026-10-24T09:47:08`",
    "168 h window, upper bound": "`2026-10-31T09:47:08`",
    "168 h pairs": "18 pairs",
    "168 h median delta": "+36,461",
    "168 h sign split": "11 up / 7 down",
    "the 18-pair window's own verdict on its power":
        "**below this page's own ~30-session bar**",
    "what the underpowered block is therefore good for": "directional and not powered",
    "672 h window, lower bound": "`2026-10-03T09:47:08`",
    "672 h pairs": "112 pairs",
    "672 h median delta": "+84,474",
    "672 h sign split": "73 up / 33 down / 6 unchanged",
    "the ratio the 672 h split is": "2:1",
    "first later 168 h median": "+164,725",
    "second later 168 h median": "+53,332",
    "fourth later 168 h median": "+36,461",
    "the later-window count the claim is about": "16 pairs",
    "knob-on rows over the 168 h block": "0 knob-on rows of 2,899",
    "knob-on rows over the 672 h block": "0 of 13,114",
    "the key the regime count reads": "`turn_start.microcompact_sidecar`",
    "the reader the regime count is taken through": "usage_store._sidecar_flags",
}


def test_the_rewrite_cost_page_publishes_the_re_measured_pairing_as_prose():
    """Clauses 2, 4 and 5: the later windows are on the page with their bounds, the
    regime they were measured under is stated, and no figure is left unpinned.

    The loop reads the page, and the seeded tamper after it is what proves that: change
    one figure in a copy and exactly one membership must drop, or the loop is reading the
    dict rather than the doc. That is also clause 2's real requirement — an edited figure
    has to go red, since a constant no page is checked against is a second opinion
    nobody consults. The 18-pair window is labelled below the section's own ~30-session
    bar beside it, so the weaker block cannot be quoted as the stronger one.

    Clause 4's shape: the new prose says the pairing controls for session size BY
    CONSTRUCTION (each pair is one session, so size is held by the design of the
    comparison rather than by a ratio), never that a quoted ratio IS size-controlled.
    That wording is not a hedge to satisfy a regex — it is the accurate statement, and it
    is what lets the two section-wide refusals stay whole. `SIZE_CONTROLLED_REFUSAL`
    below re-runs the pattern the two refusing nodes use and asserts it still appears
    exactly twice in this file, so narrowing either of them to one sentence would trip
    this node instead of quietly weakening both.
    """
    sec = _rewrite_cost_section()
    flat = _flat(sec)

    for what, figure in REMEASURED_PAIRING.items():
        assert _flat(figure) in flat, (
            f"the section no longer states {what} as {figure!r}. These are the numbers a "
            "reader acts on instead of re-running the pairing, so a silent edit is a "
            "silent misstatement")

    tampered = flat.replace(_flat(REMEASURED_FIGURE_SEEDED),
                            "73 up / 34 down / 5 unchanged", 1)
    assert tampered != flat, (
        "the seeded tamper did not take, so the figure loop above is untested — the "
        "string it edits is no longer on the page")
    dropped = sorted({figure for figure in REMEASURED_PAIRING.values()
                      if _flat(figure) in flat and _flat(figure) not in tampered})
    assert dropped == [_flat(REMEASURED_FIGURE_SEEDED)], (
        f"the seeded tamper dropped {dropped}, not exactly the one figure it edited "
        f"({REMEASURED_FIGURE_SEEDED!r}) — either the loop is not reading the page, or the "
        "tamper string is no longer the figure a reader would act on")

    assert _flat("Every consecutive 168 h window measured since the 2026-10-02 one has "
                 "come back with a positive median") in flat, (
        "the section no longer states the generalisation clause 3 asks for: that the same "
        "design separates on every window measured after the one it first ran on. The four "
        "medians above are the evidence; without this sentence a reader has to do the "
        "arithmetic and can conclude the opposite")
    # ── clause 5: the regime the two windows were measured in ────────────────
    assert _flat("Both windows above are single-regime knob-off") in flat, (
        "the section no longer states which sidecar regime its paired figures sit in, so a "
        "reader cannot tell them apart from a window straddling the flip")

    assert "by construction" in flat, (
        "the section no longer says what the pairing controls for by construction, which "
        "is the accurate wording that keeps the affirmative refusal whole")
    affirmative = SIZE_CONTROLLED_REFUSAL
    assert affirmative.search(sec) is None, (
        "the section states something AS size-controlled: the refusal is the whole point "
        "of the pairing's record, and both refusing nodes search the section as a whole")
    assert len(SIZE_CONTROLLED_REFUSAL_SITES) == 2, (
        f"the section-wide refusal appears {len(SIZE_CONTROLLED_REFUSAL_SITES)} time(s) "
        "in this file, not the two the #3631 clauses inherited — narrowing either regex "
        "to a single sentence is a weakening that has to be argued, not slipped in")


#: The section's own caveat on the headline figure, spelled the way the two nodes above
#: spell it locally. Module-level here so this round's node can demand it byte-identical
#: without restating the sentence a third time and letting the copies disagree.
NEGATED_HEADLINE = "That 51.8× is not size-controlled, and is stated as such."

#: The affirmative claim both refusing nodes ban, kept as one constant so this file has
#: one spelling of the refusal rather than two regex literals that can drift apart. It is
#: ALSO the pattern the two nodes use, and this literal is how the count below finds
#: them: a node that narrows its SEARCH to one sentence still holds this line, and a node
#: that narrows the PATTERN changes it and drops the count.
SIZE_CONTROLLED_REFUSAL = re.compile(r"\bis\s+size-controlled")
SIZE_CONTROLLED_REFUSAL_SRC = 're.compile(r"\\bis\\s+size-controlled")'

#: Every place in this file carrying that refusal, read from this module's own source.
SIZE_CONTROLLED_REFUSAL_SITES = [
    ln for ln in Path(__file__).read_text(encoding="utf-8").splitlines()
    if SIZE_CONTROLLED_REFUSAL_SRC in ln and "affirmative =" in ln]

#: What a node that RE-COMPUTED the pairing would have to write: a read-only open of the
#: store, the window function the arms are read from, and the driver call that opens
#: either. Built by concatenation because this module's own source is what the check
#: reads — a marker written literally would be the thing the node bans, and the node would
#: stay green until somebody edited the comment. The store's own name is deliberately NOT
#: a marker: this file legitimately names `usage.db` when it replays a committed extract
#: into a temporary database, and a ban on the word would be a ban on working.
PAIRING_RECOMPUTE_MARKERS = ("mode=" + "ro",
                             "lead(" + "reprefill_tokens",
                             "sqlite3." + "connect(")


def _pairing_recompute_fixture() -> str:
    """The planted re-computing node, assembled FROM the markers so it cannot self-match."""
    read_only, window_fn, connect = PAIRING_RECOMPUTE_MARKERS
    return (f'conn = {connect}"file:" + DB + "?{read_only}", uri=True)\n'
            f'sql = f"select {window_fn}) over (partition by sess order by id) as nxt"')


def test_no_node_recomputes_the_pairing_this_section_publishes():
    """Clause 2's other half: the figures above are prose, and nothing opens the store.

    `tests/conftest.py` refuses the suite against the production tree and a gate worktree's
    data root is empty, so a node that re-ran the pairing would fail in a round for a
    reason that is not this page's — or, worse, pass while measuring an empty directory and
    certify figures nobody checked. This is the `MEASURED_PERSISTENCE_WINDOWS` and
    `SETTLED_PAIRING` precedent applied to the section that cites it: the ban is on the
    pairing's own machinery (a `lead()` over `reprefill_tokens`, a read-only open of the
    store, a driver connection), not on the word `usage.db`, which this file legitimately
    names when it replays a committed extract into a temporary database.

    Scoped to this module and `test_research_doc_claims.py`, the two doc-claim files that
    quote figures from a runtime store as prose. A future node elsewhere could still query
    the store for its own reasons; it could not quietly make THESE figures recomputed,
    because the section says in prose that they are not.
    """
    for mod in (Path(__file__), Path(__file__).with_name("test_research_doc_claims.py")):
        source = mod.read_text(encoding="utf-8")
        hits = [m for m in PAIRING_RECOMPUTE_MARKERS if m in source]
        assert not hits, (
            f"{mod.name} now carries {hits}: the pairing figures this file quotes are a "
            "settled owed-check reading, and a re-computing node fails in a gate worktree "
            "for a reason that is not the doc's")

    planted = _pairing_recompute_fixture()
    assert [m for m in PAIRING_RECOMPUTE_MARKERS if m in planted] == list(
        PAIRING_RECOMPUTE_MARKERS), (
        "a planted pairing query tripped none of the markers, so the absences above assert "
        "nothing")


def test_the_rewrite_cost_page_records_the_rearm_ruling_as_ruled():
    """Clause 4: the ladder's re-arm level is recorded as ruled on 2026-10-02, and the
    number the ruling turned on is still the number `config.yaml` carries.

    The doc's claim is that the pass ruled and left `microcompact.trigger_fraction` at
    0.72, so half of this node reads the config the same worktree ships — the same
    `yaml.safe_load(ROOT / "config.yaml")` route the egress-policy node uses. The trap
    the ruling's own citation fell into is named there: `#2027`'s owed entry cites
    `config.yaml:442`, and while the relief fraction did not move, that line number now
    belongs to a different block, and `:481`'s 0.85 is `memory_flush`, not the relief
    ladder. Keyed access is why this node does not read a line number at all.
    """
    flat = _flat(_rewrite_cost_section())
    for what, mark in (("the latch whose release rule was ruled on",
                        "_ReliefLatch.closed()"),
                       ("the release rule itself", "passes > 0 and used < rearm"),
                       ("the level the latch compares against", "_relief_rearm_level"),
                       ("the config key the level is a fraction of",
                        "microcompact.trigger_fraction"),
                       ("the ruled fraction", "0.72"),
                       ("the re-arm level it produces", "151,303"),
                       ("the wall it sits under", "210,144"),
                       ("how far under the wall", "58,841"),
                       ("the date it was ruled", "2026-10-02")):
        assert _flat(mark) in flat, (
            f"the section no longer records {what} as {mark!r}")
    assert "remaining open question" not in flat, (
        "the re-arm paragraph is advertising its question as open again, which is the "
        "framing #3574 exists to retire")

    import yaml

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    fraction = cfg["compaction"]["microcompact"]["trigger_fraction"]
    assert fraction == 0.72, (
        f"config.yaml compaction.microcompact.trigger_fraction is {fraction!r}, not the "
        "0.72 the ruling left it at, so the re-arm level this section publishes "
        "(151,303 under a 210,144 wall) is stale prose about a changed system — either "
        "re-derive the ruling or update the section, but do not leave the two disagreeing")

# --------------------------------------------------------------------------- #
# The instruction the frozen pin used to force: that a stale citation "cannot be
# corrected without editing the test" (#3573 clause 5, 2026-10-30)
# --------------------------------------------------------------------------- #

#: What the page used to tell a reader who noticed the stale coordinate. The coordinate
#: itself is deliberately NOT reproduced here, and neither is the search string that proves
#: it gone: this item's acceptance is that grepping the corpus for the stale
#: citation-at-number returns nothing, so a fixture that re-spelled it to prove a pattern
#: retired would re-create the very hit the check is asserting away. The sentence is carried
#: with its citation elided, in the page's own hand-wrapped shape, so the pattern below still
#: has to fire on the text it retires.
RETIRED_CORRECTION_INSTRUCTIONS = ("corrected without editing the test",)


def _correction_claim_gaps(text: str) -> list[str]:
    """Which instruct-the-reader-to-edit-the-test claims this text still carries."""
    flat = _flat(text)
    return [phrase for phrase in RETIRED_CORRECTION_INSTRUCTIONS if phrase in flat]


def test_the_page_no_longer_tells_a_reader_to_edit_the_test_to_fix_a_citation():
    """Clause 5: the live page stops instructing a reader to edit the test, and the pattern
    is proven to fire on the sentence that did.

    That instruction was not editorial. While #3540's arch-review pass was correcting this
    page it hit `ANCHOR_CITATIONS`' literal-string leg, restored the stale number to get the
    suite green, and recorded the obstacle in §Review log — the failure mode #3573 is about,
    demonstrated on this corpus rather than predicted by it. Scoped to the live prose: the
    §Review log entry may still say the pin used to force it, because that entry is a dated
    record of what that pass believed, the same distinction
    `test_the_paired_ratio_ruling_is_not_represented_as_a_live_claim` draws for loop.md.
    """
    page = _text("context-window.md")
    body = page[:page.index("## Review log")]
    assert not _correction_claim_gaps(body), (
        f"the live page still tells a reader the citation is unfixable: "
        f"{_correction_claim_gaps(body)} — with the pins converted that sentence is false, "
        "and a false instruction is worse than no instruction")

    # A REAL newline plus the page's two-space continuation indent, exactly as the file
    # wraps it. A literal backslash-n here would flatten to text the page never carried,
    # and the control below would be grading its own typo instead of the retired sentence.
    stale = ("#3573 (a doc-claim node pins the summary site as prose, so the citation "
             "cannot be\n  corrected without editing the test), #3574 (the paired "
             "ratio and the re-arm ruling have no live owner now that #2027 is closed)")
    assert _flat(stale).startswith(
        "#3573 (a doc-claim node pins the summary site as prose, so the citation cannot "
        "be corrected without editing the test)"), (
        "the fixture does not flatten to the sentence the page carried, so the control "
        "below is not the text this check retires")
    assert _correction_claim_gaps(stale) == list(RETIRED_CORRECTION_INSTRUCTIONS), (
        "the retired instruction did not fire on the sentence it was taken out of, so the "
        "absence asserted above is a pattern that could never have matched this page")


# --------------------------------------------------------------------------- #
# measurement.md's floor-record arithmetic (#3586)
# --------------------------------------------------------------------------- #

def test_measurement_doc_states_which_floor_term_can_actually_bind():
    """Clause 4: the bullet that funds the a/b pair says what that pair decides.

    `architecture/measurement.md` §Which measurement stands between a round and
    landing tells a person to spend ~6 min of engine time refilling
    `eval/noise_floor_tool_choice.yaml`, and said nothing about the arithmetic
    that makes the refill unable to move a verdict: `compare_tool_choice` decides
    against `max(binomial 2σ, measured spread)`, and `binomial_sigma` clamps p
    into `[1/n, 1-1/n]`, so a spread binds only above `2σ·sqrt((1/n)(1-1/n)/n)` —
    0.097 at this corpus's 20 queries, while the record's largest spread is 0.071.

    The numbers are re-derived here from the record and the query file rather
    than trusted from the prose, and the inertness assertion is a branch, not a
    constant: the day a refill produces a spread that clears the threshold — or
    the corpus grows so the threshold falls under it — this node stops accepting
    the sentence, which is the acceptance's "stops being true the day a spread
    can bind" made mechanical.
    """
    import yaml

    from eval import compare_tool_choice as C

    text = _text("measurement.md")
    heading = "## Which measurement stands between a round and landing"
    assert heading in text, "the tool-choice rung section is gone from measurement.md"
    # Every positive assertion below is scoped to the section that owns the floor
    # record, not to the file. Prose that only has to appear `in body` can be
    # satisfied by a Review-log confession or by a sentence in an unrelated
    # section, and the reader this clause is for arrives at this heading.
    rung = text.split(heading, 1)[1].split("\n## ", 1)[0]
    assert rung.count("sqrt((1/n)(1-1/n)/n)") == 1, (
        "the binding condition belongs in one place — the floor-record bullet; "
        f"it appears {rung.count('sqrt((1/n)(1-1/n)/n)')} times in §{heading}")

    rec = C.load_floor_record(EVAL / "noise_floor_tool_choice.yaml")
    obs = C.observed_spreads(rec)
    assert obs, "the floor record is empty, so there is no spread to characterize"
    top = max(obs.values())
    queries = yaml.safe_load((EVAL / "tool_choice_queries.yaml").read_text())
    n_corpus = len(queries["queries"])
    # The narrowest floor any compared metric can reach is the one at the
    # widest denominator, and no metric's denominator exceeds the corpus.
    threshold = C.min_binomial_floor(n_corpus)

    assert f"{top:.3f}" in rung, (
        f"the floor-record bullet does not name the record's largest "
        f"observed_spread ({top:.3f} at n={n_corpus}); it is asserting about "
        "numbers it does not quote")
    assert f"{threshold:.3f}" in rung, (
        f"the floor-record bullet does not name the binding threshold "
        f"({threshold:.3f} at n={n_corpus})")
    if top < threshold:
        assert "cannot bind" in rung, (
            f"the measured spread cannot bind ({top:.3f} < {threshold:.3f}) and "
            "the bullet does not say so — `0 of 5` left to be read as a near-miss")
        assert "provenance-only" in rung, "the inert record is not labelled as such"
    else:
        assert "cannot bind" not in rung, (
            f"the bullet still claims the measured term cannot bind, but the "
            f"record's {top:.3f} now clears the {threshold:.3f} floor at "
            f"n={n_corpus} — the sentence has to be rewritten, not re-asserted")
    # The claim is about these values, never a general impossibility: a fresh
    # pair moving a metric by more than its own floor binds at today's corpus.
    assert "at this record's values" in rung, "the claim is not bound to its values"
    # Guarded over the WHOLE file, Review log included: an overstatement is a
    # false claim wherever it is written, and the log is the likeliest place for
    # a later pass to paraphrase the bullet into one.
    assert "can never bind" not in text and "never binds" not in text, (
        "measurement.md overstates the arithmetic into a general impossibility")


# ── Witness-bound line anchors ────────────────────────────────────────────────
# A `path:NNN` cite whose prose names no resolvable `def` is graded by
# containment: `_span_verdict` asks only whether the line falls inside SOME
# definition, so a drifted call-site cite that slid into an unrelated function
# still passes. 2026-10-31 measured eight of them stale on
# architecture/guard-coverage.md for a month with the file green — 259 passed
# with all ten of the review's replaced numbers seeded back in, and
# `anchor_span_report` returned [] both ways. `agent_mcp/session.py:299` was
# inside `_memory_read`, `app/harness/safety.py:526` inside `check_bash_command`,
# `agent_mcp/main.py:529` inside `call_tool`. Containment is the wrong question
# for "the line where X is called".
#
# The doc already publishes the stronger claim: its fenced blocks print the
# `git grep -n <pat> -- <files>` commands that produced each number. That
# command's live output is an independently checkable witness for the cite, so
# an anchor in a file one of those blocks names must be a line that command
# prints NOW. Not one of the ten stale numbers appears in any witness output,
# which is why this catches the shape containment cannot see while grading the
# live doc green with no prose rewritten. A pattern's output is memoised for the
# run, so a page costs a handful of greps rather than one per sentence.
#
# This is deliberately NOT a wider prose matcher. `_symbol_before` takes the last
# backticked token within `_SYMBOL_GAP` and `named_symbol` reads 90 chars back,
# and a markdown table row is one physical line: widening that window over the
# guard table yields `memory_replace` where the row means `_check_injection`, so
# call-site binding cannot come from a prefix window.

#: (doc, span, reason) — an anchor a covering witness block does NOT print,
#: admitted on the record. Same shape and same forced failure as
#: PATH_CITATION_EXEMPTIONS: an admission for a citation the doc no longer makes
#: is stale and fails, so a future re-anchor cannot leave its excuse behind.
WITNESS_EXEMPTIONS: set[tuple[str, str, str]] = {
    # Review-log history: the number the 2026-10-31 review REPLACED, quoted
    # because the entry records which anchor moved. It is the pre-move line, so
    # no command prints it and none should.
    ("architecture/guard-coverage.md", "app/harness/safety.py:526", "historical"),
    # A definition cite, not a call site: the sentence reads "admitted at
    # `agent_mcp/_rpc.py:219`" and that line is `def admit(...)` — the function
    # the RPC section names as the rung that refuses a nested `Bash`. A grep
    # witness prints the lines matching its pattern, never a definition's
    # address, so no block covering `agent_mcp/` can print it.
    ("architecture/guard-coverage.md", "agent_mcp/_rpc.py:219", "definition"),
}

#: The reasons an admission may carry. `historical` is a number the doc quotes as
#: history; `definition` is an anchor naming a `def`, which no grep prints;
#: `generated` / `other-tree` are the path rail's, carried for symmetry.
WITNESS_ADMISSION_KINDS = ("historical", "definition", "generated", "other-tree")

#: `git grep -n <pat> -- <files>`, the quoting the doc writes it in. Only a grep
#: WITH a path list qualifies: one with no paths greps the whole tree and cannot
#: say which anchors it speaks for.
_WITNESS_CMD = re.compile(
    r"git grep -n\s+(?:-[IEA]\s+)?(?P<q>[\"'])(?P<pat>.*?)(?P=q)\s+--\s+(?P<files>.*)$")
#: The same command written as one inline code span in prose: the whole span is
#: the command, so it is anchored at both ends — a sentence that merely mentions
#: a grep is not a witness, and a loose window would capture the prose after it.
_WITNESS_INLINE = re.compile(
    r"git grep -n\s+(?:-[IEA]\s+)?(?P<q>[\"'])(?P<pat>.*?)(?P=q)\s+--\s+(?P<files>\S.*)$")
#: One inline code span.
_BACKTICKED_CODE = re.compile(r"`([^`\n]+)`")
#: A backticked repo path, with its optional `:NNN`.
_PATH_FILE = re.compile(
    r"`(?P<p>[A-Za-z0-9_./-]+\.(?:py|md|sh|ts|tsx|js|json|sql|yaml|toml))(?::\d+)?`")
#: A bare `:NNN` anchor, the file named elsewhere.
_BARE_ANCHOR = re.compile(r"`:(?P<n>\d{1,6})`")
_WITNESS_HITS: dict[tuple[str, tuple[str, ...]], dict[str, set[int]]] = {}


def _unfold_commands(block_lines: list[str]) -> list[str]:
    """Commands from a fenced block, backslash continuations joined.

    The matrix command is long enough to fold, and the file list — not just the
    pattern — is what decides which anchors are graded, so a fold that dropped
    the tail would silently shrink coverage rather than fail.
    """
    out: list[str] = []
    buf = ""
    for line in block_lines:
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1]
            continue
        out.append((buf + stripped).strip())
        buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def _witness_commands(text: str) -> list[tuple[str, tuple[str, ...], str]]:
    """(pattern, files, command) for each witness the doc publishes.

    Two surfaces. Fenced blocks are the primary one, and the bulk of every
    witness set. The second is a whole command written as one inline code span
    in prose — ```git grep -n "build_turn_options" -- app/routers/voice.py``` —
    which this doc already writes four times and which says "prints"/"shows" about
    its live output. Inline spans are needed here rather than everywhere: this
    page's fenced blocks are frozen against `ed1cecfd` by
    `test_the_stamped_tree_s_fenced_blocks_are_the_page_s`, so a witness line
    that a drifted cite requires can only be written in prose.
    """
    found: list[tuple[str, tuple[str, ...], str]] = []
    in_block = False
    block: list[str] = []
    for line in text.splitlines():
        if line.strip().startswith("```"):
            if in_block:
                for cmd in _unfold_commands(block):
                    parts = _witness_parts(cmd)
                    if parts:
                        found.append(parts)
            in_block = not in_block
            block = []
            continue
        if in_block:
            block.append(line)
            continue
        for span in _BACKTICKED_CODE.findall(line):
            parts = _witness_parts(span, inline=True)
            if parts:
                found.append(parts)
    return found


def _witness_parts(cmd: str, *, inline: bool = False) -> tuple[str, tuple[str, ...], str] | None:
    """(pattern, files, command) when `cmd` is a grep that names its paths."""
    m = (inline and _WITNESS_INLINE or _WITNESS_CMD).match(cmd.strip())
    if not m:
        return None
    files = tuple(p for p in m["files"].split() if p)
    return (m["pat"], files, cmd.strip()) if files else None


def _witness_files(cmd: str, files: tuple[str, ...],
                   root: Path) -> dict[str, set[int]]:
    """The lines this witness prints, as {repo path: {line numbers}}.

    Run as a human runs it — the pattern as the doc wrote it, the path list as
    the doc wrote it — so a witness whose quoting broke prints nothing and reads
    as "covers no anchors" instead of quietly matching something else.
    """
    # Run the command AS THE DOC WROTE IT, through a shell, so whatever the doc's
    # quoting and flags say is what runs: `-E` selects ERE, `"\|a\|b"` is BRE
    # alternation and `"a|b"` a literal pipe. Rebuilding argv from the parsed
    # pattern alone would drop the flag and grade a different regex than the one
    # the reviewer ran, printing the wrong line set and reading as drift.
    key = (cmd, files)
    if key in _WITNESS_HITS:
        return _WITNESS_HITS[key]
    proc = subprocess.run(["sh", "-c", cmd], cwd=str(root),
                          capture_output=True, text=True)
    hits: dict[str, set[int]] = {}
    for out in proc.stdout.splitlines():
        head, _, rest = out.partition(":")
        num, _, _ = rest.partition(":")
        if num.isdigit():
            hits.setdefault(head, set()).add(int(num))
    _WITNESS_HITS[key] = hits
    return hits


def _rel_target(hit: Path, root: Path) -> str:
    try:
        return hit.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return hit.as_posix()


def _bare_anchor_citations(text: str) -> list[tuple[str, str]]:
    """(file, line number) for each bare `:NNN` cite bound to a named file.

    `py_anchor_citations` is line-scoped, so a cite wrapped across two markdown
    lines —
    ``The reviewer call is at `app/routers/turn_options.py:259`, inside the`` /
    ```kind == "stream" branch that opens at `:257```` —
    is extracted by no rule at all today, graded by nothing, and free to drift.
    A bare anchor belongs to the nearest file named BEFORE it: on its own line
    first, then the line above. Nothing after it can own it — a file named on
    the next line is a different citation.
    """
    out: list[tuple[str, str]] = []
    prev: list[str] = []
    for line in text.splitlines():
        cands = [(m.start(), m["p"]) for m in _PATH_FILE.finditer(line)]
        for m in _BARE_ANCHOR.finditer(line):
            before = [p for start, p in cands if start < m.start()]
            owner = before[-1] if before else (prev[-1] if prev else None)
            if owner:
                out.append((owner, m["n"]))
        prev = [p for _start, p in cands]
    return out


def _covered_by(files: tuple[str, ...], target: str) -> bool:
    """Whether a witness block's path list includes `target`.

    A block names a file (`app/harness/safety.py`) or a directory (`agent_mcp/`);
    an anchor under a directory it names is covered by it.
    """
    for entry in files:
        if entry.endswith("/"):
            if target.startswith(entry):
                return True
        elif target == entry or target.startswith(entry + "/"):
            return True
    return False


def witness_anchor_report(text: str, *, doc: str,
                          root: Path | None = None) -> list[str]:
    """Anchors in `text` that a covering witness block does not print at HEAD.

    An anchor no covering witness prints is not thereby wrong — it may be a
    definition line, or history — so it needs an entry in WITNESS_EXEMPTIONS
    naming doc, span and reason, which the corpus node also refuses when stale.
    """
    root = root or ROOT
    commands = _witness_commands(text)
    spans: set[tuple[str, str]] = set()
    for span, hit, _line in py_anchor_citations(text):
        spans.add((_rel_target(hit, root), span))
    for owner, num in _bare_anchor_citations(text):
        spans.add((owner, f"{owner}:{num}"))
    findings: list[str] = []
    for target, span in sorted(spans):
        # The strong rail already owns an anchor whose own prose names a symbol
        # the file defines, when the anchor falls inside THAT symbol: it cannot
        # land in an unrelated function, which is the only gap this pass grades.
        # So the witness rule takes the anchors containment decided alone, and
        # adds no rule to a citation `named_symbol` already bound.
        hit = root / target
        defn = definition_spans(hit) if hit.is_file() else None
        if defn is not None:
            named = named_symbol(text, span)
            num0 = int(span.rsplit(":", 1)[1])
            if named and any(lo <= num0 <= hi for lo, hi, n in defn if n == named):
                continue
        printed: set[int] = set()
        covered = False
        for _pat, files, cmd in commands:
            if _covered_by(files, target):
                covered = True
                printed |= _witness_files(cmd, files, root).get(target, set())
        if not covered:
            continue
        num = int(span.rsplit(":", 1)[1])
        if num in printed:
            continue
        for d, s, r in WITNESS_EXEMPTIONS:
            if d != doc or s != span or r not in WITNESS_ADMISSION_KINDS:
                continue
            if r != "historical":
                break
            # `historical` means the doc quotes this number AS history. Then it
            # must appear nowhere else: an admission wide enough to cover the
            # live citation too would admit the drift it exists to catch.
            log = text.find("\n## Review log")
            at = [m.start() for m in re.finditer(re.escape(f"`{span}`"), text)]
            if log >= 0 and at and all(i > log for i in at):
                break
        else:
            findings.append(
                f"{span}: the witness block(s) covering {target} print "
                f"{sorted(printed) if printed else 'nothing'} — this line is not one "
                "of them")
            continue
    return findings


def test_a_line_anchor_a_witness_command_covers_must_be_a_line_it_prints():
    """The acceptance rule, over every architecture doc that publishes a witness.

    An anchor in a file some `git grep -n <pat> -- <files>` block names must be a
    line that command prints at HEAD. The 2026-10-31 review replaced eight such
    numbers after a month of green; the corpus as written must report none.

    The count assertion is the anti-vacuous half: an extractor that matched
    nothing would report nothing and pass. `graded` counts anchors this pass
    actually put a witness against, per doc, and guard-coverage.md alone puts 15
    (10 distinct `path:NNN` cites from 11 occurrences, plus 4 bare continuations).
    """
    findings: list[str] = []
    graded: dict[str, int] = {}
    for path in sorted(ARCH.glob("*.md")):
        doc = f"architecture/{path.name}"
        text = path.read_text()
        commands = _witness_commands(text)
        if not commands:
            continue
        targets = {(_rel_target(hit, ROOT), _span)
                   for _span, hit, _l in py_anchor_citations(text)} | {
            (own, f"{own}:{n}") for own, n in _bare_anchor_citations(text)}
        graded[doc] = sum(1 for t, _s in targets
                          if any(_covered_by(f, t) for _p, f, _c in commands))
        findings += witness_anchor_report(text, doc=doc)
    for path in sorted(ARCH.glob("*.md")):
        doc = f"architecture/{path.name}"
        text = path.read_text()
        for d, span, reason in WITNESS_EXEMPTIONS:
            if d != doc:
                continue
            if reason not in WITNESS_ADMISSION_KINDS:
                findings.append(f"{span}: admitted as {reason!r}, which is not an "
                                "admission this rule makes")
            if span not in text:
                findings.append(
                    f"{doc}: WITNESS_EXEMPTIONS admits {span} ({reason}) but the "
                    "doc no longer makes that citation — the admission is stale")
    assert not findings, (
        "line anchors a published `git grep -n` witness covers, but that witness "
        "does not print — a call-site cite has drifted into an unrelated "
        "definition, which containment cannot see:\n"
        + "\n".join(sorted(set(findings))))
    assert graded.get("architecture/guard-coverage.md", 0) >= 12, (
        f"guard-coverage.md: the witness pass graded "
        f"{graded.get('architecture/guard-coverage.md', 0)} anchors, expected at "
        "least 12 — the rule must not be an extractor that matches nothing")
    # No corpus-wide floor beside it: guard-coverage.md's count is a term of that
    # sum, so a total assert could never fire when the per-doc one already passed.



def test_the_witness_pass_reports_every_seeded_anchor_the_2026_10_31_review_replaced():
    """The crispness proof: the ten replaced numbers, seeded back, each reported.

    Each seed is the old number in the same position, with the doc's own prose
    (`armed (inside `install_default_safety_hook`)`, the `kind == "stream"` branch
    that opens at `:247`) — the shapes that made containment grade them. Before
    this pass all ten graded green: `agent_mcp/session.py:299` → `_memory_read`,
    `app/harness/safety.py:526` → `check_bash_command`,
    `agent_mcp/main.py:529` → `call_tool`, `app/routers/turn_options.py:249` →
    `options_row`. `app/routers/turn_options.py:247` is the wrapped bare cite,
    graded only by the continuation rule; `agent_mcp/main.py:529` is the §RPC
    cite whose witness line this round added beside it.
    """
    text = (ARCH / "guard-coverage.md").read_text()
    stale = {
        # Same rule as the `safety.py` keys below: #4121 put `memory_write_warning`
        # beside the ceiling call in both writers, which pushed the two
        # `_check_injection` sites from `:411`/`:463` to `:412`/`:481` and the doc with
        # them. The seeded VALUES stay historical — `:299` is `_memory_read`, `:351` is
        # `_topic_names`, neither a line the witness block prints — so the finding this
        # test exists to prove still fires.
        "`agent_mcp/session.py:412`": "`agent_mcp/session.py:299`",
        "`:481`": "`:351`",
        "`agent_mcp/http_tools.py:108`": "`agent_mcp/http_tools.py:119`",
        "`:435`": "`:413`",
        "`:549`": "`:523`",
        "`agent_mcp/browser.py:723`": "`agent_mcp/browser.py:694`",
        # The KEY is the line the doc cites today, so it moves with `safety.py`: #3707
        # added twelve lines to `check_bash_command`'s docstring and its empty-expansion
        # comment, which pushed the outbound arm from `:643` to `:655` and the doc with
        # it. The seeded VALUE stays `:526` — the historical number, still not a line any
        # witness block prints, so the finding this test exists to prove still fires.
        "`app/harness/safety.py:655`": "`app/harness/safety.py:526`",
        "`app/routers/turn_options.py:259`": "`app/routers/turn_options.py:249`",
        "`:257`": "`:247`",
        "`agent_mcp/main.py:532`": "`agent_mcp/main.py:529`",
    }
    seeded = text
    for now, was in stale.items():
        assert now in seeded, f"the doc no longer cites {now} — the seed is stale"
        seeded = seeded.replace(now, was)
    clean = witness_anchor_report(text, doc="architecture/guard-coverage.md")
    assert clean == [], f"the live doc already reports findings: {clean}"
    findings = witness_anchor_report(seeded, doc="architecture/guard-coverage.md")
    bare_owner = {"`:351`": "agent_mcp/session.py", "`:413`": "agent_mcp/http_tools.py",
                  "`:523`": "agent_mcp/http_tools.py", "`:247`": "app/routers/turn_options.py"}
    for was in stale.values():
        if was in bare_owner:
            target, num = bare_owner[was], was.strip("`")[1:]
        else:
            target, _colon, num = was.strip("`").rpartition(":")
        assert any(f.startswith(f"{target}:{num}:") for f in findings), (
            f"seeding {was.strip('`')} back produced no finding for "
            f"{target}:{num}. Reported: {sorted(findings)}")
    assert len(findings) == 10, (
        f"expected exactly the ten seeded anchors to be reported, got "
        f"{len(findings)}: {sorted(findings)}")


# --------------------------------------------------------------------------- #
# guard-coverage.md — the capability ceiling is an availability surface, and the
# page now says so (#3611, 2026-11-02). Its table is keyed on what a guard SEES;
# `envelope_for` sees nothing, so its silence read as "nothing stands here".
# --------------------------------------------------------------------------- #

#: The two symbols the note must name, and the doc that owns the mechanism.
CEILING_MODULE = "app/harness/capabilities.py"
CEILING_FUNCTION = "envelope_for"
CEILING_OWNER_DOC = "authority-surfaces.md"

#: The guard table and its row count as of #3611. Counting the rows is what makes
#: the wrong shape of fix — a new table row for the ceiling — a red rather than a
#: silently wider table: the table's axis is what a guard sees.
GUARD_TABLE_HEADING = "## The guards, and where each one is wired"
GUARD_TABLE_ROWS = 7

#: The page's fenced command blocks as of #3611. Clause 4 is "collateral-free", and
#: the #2391 stamp node pairs these blocks byte-for-byte against the stamped tree,
#: so a command block written to justify this one sentence would have cost a
#: re-stamp to add a line of prose. An inline backticked command costs nothing.
GUARD_COVERAGE_BLOCKS = 20

#: What the note has to say, each with what its absence would mean. These are the
#: observables, not adjectives: a sentence saying only that the ceiling is "different"
#: would satisfy a word like "different" and still leave a reader unable to tell
#: whether §1–§8's content-axis exclusions reach it.
_CEILING_NOTE_FACTS: tuple[tuple[str, str], ...] = (
    ("catalog",
     "stopped saying what it removes names from, so it reads as a runtime refusal "
     "rather than a catalog that never offered the call"),
    ("before dispatch",
     "stopped saying when it acts, which is the half that puts it outside the hook "
     "layer this table's rows are wired in"),
    ("reads no content",
     "stopped saying the reason it has no row: a table keyed on what a guard sees "
     "has no cell for a surface that sees nothing"),
    ("rather than missing",
     "stopped separating an axis exclusion from a gap, which is the exact misreading "
     "the sentence exists to kill"),
    ("§1–§8",
     "stopped saying the content-axis exclusions do not apply to it, so a reader "
     "carries them onto a surface they do not describe"),
    ("capability-ceiling",
     "stopped pointing at the owning row by its subject, which is the only spelling "
     "that survives the next row being inserted above it"),
    (CEILING_OWNER_DOC,
     "stopped sending the reader to the doc that owns the mechanism"),
    # #3828: the two halves of the qualifier. "removes every tool name they have not
    # declared" is only true of a source that declared something, and the page said it
    # of every source; the six that declare nothing are not narrowed by this surface at
    # all, they are left to the floor — which is the fact the sentence's whole
    # "availability surface, not a guard" framing turns on.
    ("sources that declare a capability set",
     "stopped saying which sources the ceiling narrows at all, so 'every tool name they "
     "have not declared' reads as a rule over every turn when six sources never enter it"),
    ("left to the deny floor below",
     "stopped saying what a source that declares no set is left with, which is the only "
     "answer to 'what stops that turn calling X' — the floor, and nothing above it"),
)

#: The three docs that triage settled need no note of their own: `harness.md` carries
#: the ceiling in its module map and `autonomy-jobs.md` cites the module for the
#: scheduled-task base set, while `workers.md`'s four "ceiling" hits are the
#: output-token ceiling, another mechanism its own text says so about. None of the
#: three names the envelope function, and pinning THAT is the checkable form of
#: "no other architecture file was edited": it reds if a later round spreads this
#: line sideways instead of leaving each page's own axis alone.
CEILING_SILENT_DOCS = ("harness.md", "autonomy-jobs.md", "workers.md")


def _prose_sentences(text: str) -> list[str]:
    """The page's sentences, split on sentence-final punctuation.

    Every `.` inside a code span is masked before the split and restored after,
    because `app/harness/capabilities.py` is a filename and not the end of a
    sentence. Without the mask this splitter reads one citation of one module as
    three sentences, and "exactly one sentence names both symbols" would then be
    grading backticks instead of prose.
    """
    masked = _CODE_SPAN.sub(lambda m: m.group(0).replace(".", "\x00"), text)
    return [s.replace("\x00", ".")
            for s in re.split(r"(?<=[.!?])\s+", masked) if s.strip()]


def _guard_table_rows(text: str) -> list[str]:
    """The guard table's DATA rows: `|` lines under that heading, header and
    separator out. Asserted non-empty because a table that stopped parsing would
    otherwise pass every "no row was added" check on an empty set."""
    i = text.index(GUARD_TABLE_HEADING)
    nxt = text.find("\n## ", i + len(GUARD_TABLE_HEADING))
    body = text[i:] if nxt < 0 else text[i:nxt]
    kept = [ln for ln in body.splitlines()
            if ln.startswith("|") and not re.fullmatch(r"\|[\s|:-]+\|", ln)]
    header = [n for n, ln in enumerate(kept) if ln.startswith("| Guard |")]
    assert header, f"{GUARD_TABLE_HEADING}: no `| Guard |` header line — the extractor " \
                   "found a table it could not anchor, not a table with no rows"
    rows = kept[header[0] + 1:]
    assert rows, f"{GUARD_TABLE_HEADING}: header found, zero rows under it"
    return rows


def _authority_ceiling_row() -> str:
    """The capability-ceiling row of `authority-surfaces.md`, located by its own cells.

    Located by subject and module cell rather than by a row number on purpose: #3560's
    own log records that inserting this row moved every number below it, so a test that
    pinned "row 7" would be the next thing the next row breaks — the same reason #3292
    retired the spelling from the docs. The MODULE cell, not a substring of the line:
    row 6 (`app/tool_bans.py`, the deny floor) cites this same module inside its own
    prose, and a substring match would grade the floor's row as the ceiling's.
    """
    want = f"`{CEILING_MODULE}`"
    rows = [ln for ln in _text(CEILING_OWNER_DOC).splitlines()
            if ln.startswith("| ") and want in
            [cell.strip() for cell in ln.split("|")]]
    assert len(rows) == 1, (
        f"{CEILING_MODULE} is the module cell of {len(rows)} rows of "
        f"{CEILING_OWNER_DOC}, so the note's pointer has no single target to be graded "
        "against")
    return rows[0]


def _note_words(s: str) -> list[str]:
    """Lowercase word list with code spans dropped and hyphens broken.

    Code spans go because the shared-run rule is about copied PROSE; the module path
    has to appear in both texts for the note to name it at all, and counting it as a
    copied run would fail the sentence for naming the symbol clause 1 requires.
    """
    s = _CODE_SPAN.sub(" ", s).lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s).replace("-", " ").split()


def _shared_word_run(a: str, b: str, max_n: int = 8) -> tuple[int, str]:
    """(length, text) of the longest word run both texts contain."""
    aw, bw = _note_words(a), _note_words(b)
    grams = {" ".join(bw[i:i + n])
             for n in range(1, min(max_n, len(bw)) + 1)
             for i in range(len(bw) - n + 1)}
    for n in range(min(max_n, len(aw)), 0, -1):
        for i in range(len(aw) - n + 1):
            g = " ".join(aw[i:i + n])
            if g in grams:
                return n, g
    return 0, ""


def _ceiling_note(text: str) -> list[str]:
    """Every sentence naming both the module and the function."""
    return [s for s in _prose_sentences(text)
            if CEILING_MODULE in s and CEILING_FUNCTION in s]


def _ceiling_note_gaps(text: str) -> list[str]:
    """What is wrong with THIS text as the home of the availability note."""
    gaps: list[str] = []
    table_rows = _guard_table_rows(text)
    ceiling_rows = [r for r in table_rows
                    if CEILING_FUNCTION in r or CEILING_MODULE in r]
    if ceiling_rows:
        gaps.append(
            "the guard table gained a row for the ceiling "
            f"({ceiling_rows[0][:70]!r}) — the note is prose: the table's axis is "
            "what a guard sees, and a surface that sees nothing has no cell there")
    notes = _ceiling_note(text)
    if not notes:
        gaps.append(
            f"nothing on the page names both {CEILING_MODULE} and {CEILING_FUNCTION}, "
            "so a reader asking what stops an unattended turn calling X meets seven "
            "rows keyed on content and concludes nothing else stands there")
        return gaps
    if len(notes) > 1:
        gaps.append(f"{len(notes)} sentences name both symbols; the page asks for one")
    s = notes[0]
    # The page wraps at ~80 columns, so a required phrase can straddle a newline.
    # Comparing against the raw sentence would report "reads no content" as missing
    # from a sentence that says it on two lines, and the next person to re-wrap the
    # paragraph would watch a fact they did not change go red.
    flat = " ".join(s.split())
    for phrase, why in _CEILING_NOTE_FACTS:
        if phrase not in flat:
            gaps.append(f"the note {why} — {phrase!r} missing")
    if re.search(r":\d", s):
        gaps.append("the note cites a line number, which is the spelling no rail reads "
                    "and nothing here needs: the claim is about a module, not a place "
                    "in it")
    if re.search(r"\b(?:row|layer)\s+\d+\b", s):
        gaps.append("the note points at the owning row by NUMBER: a number is a "
                    "position, and #3560 inserting a row moved every number below it")
    n, run = _shared_word_run(s, _authority_ceiling_row())
    if n >= 6:
        gaps.append(f"the note shares a {n}-word run with the row it points at "
                    f"({run!r}) — it is meant to send the reader there, not to keep a "
                    "second copy of the mechanism to rot")
    return gaps


def test_guard_coverage_says_the_ceiling_is_out_of_the_guard_table_by_axis():
    """source: architecture/guard-coverage.md, the prose block under the guard table.
    claim: one sentence names `app/harness/capabilities.py` and `envelope_for`, says
           the ceiling removes names from the turn's catalog before dispatch and reads
           no content, is out of the table **by axis** rather than missing, keeps §1–§8
           off it, and sends the reader to the capability-ceiling row of
           `architecture/authority-surfaces.md` — in prose, with no line number.
    verdict: #3611. The page answers "what stops an unattended turn calling X" and
             carried nothing on either availability filter (measured 2026-10-31: zero
             hits for `capabilit`, `envelope_for`, `ceiling`, `availability`,
             `catalog`, against `policy.py` at 7), while its own table already has a
             row keyed on tool name + tier + grant scope rather than on content.

    The symbols are pinned against the tree, not just the page: a note that outlives
    a rename of `envelope_for` is the exact drift this file exists to catch.
    """
    text = _text("guard-coverage.md")
    assert _ceiling_note_gaps(text) == [], _ceiling_note_gaps(text)

    assert len(_ceiling_note(text)) == 1, (
        "the live page stopped carrying exactly one sentence naming both symbols")
    assert (ROOT / CEILING_MODULE).read_text(encoding="utf-8").count(
        f"def {CEILING_FUNCTION}(") == 1, (
        f"{CEILING_MODULE} no longer defines {CEILING_FUNCTION} exactly once, so the "
        "note names a function the tree does not have")
    assert "The capability ceiling" in _authority_ceiling_row(), (
        "the row the note points at is no longer the capability ceiling's — the "
        "pointer was verified against a row that has since changed subject")

    # Location: the note belongs where a reader meets the table, or in §8, which is
    # already about the content axis. Nowhere else: a note buried under §5's
    # exclusions would be graded and would answer nobody.
    note = _ceiling_note(text)[0]
    pos = text.index(note[:60])
    table_at = text.index(GUARD_TABLE_HEADING)
    sec1 = text.index("\n## 1. ")
    sec8 = text.index("\n## 8. ")
    sec8_end = text.index("\n## ", sec8 + 5)
    assert table_at < pos < sec1 or sec8 < pos < sec8_end, (
        "the availability note is neither in the prose block under the guard table "
        "nor in §8, so it is no longer where the question it answers is asked")

    # The splitter must be able to find a sentence at all, or every gap above is the
    # silence of an extractor that matched nothing.
    assert len(_prose_sentences(text)) > 60, (
        "the sentence splitter found almost nothing on a page of this length")
    assert len(_guard_table_rows(text)) == GUARD_TABLE_ROWS, (
        f"the guard table carries {len(_guard_table_rows(text))} rows, not "
        f"{GUARD_TABLE_ROWS}: this node's row-count control is measuring a "
        "different table than the one #3611 left")


def test_the_ceiling_note_control_fails_when_it_is_deleted_rowed_or_hedged():
    """Controls for the node above: every failure this note could fall into is
    seeded in text this file writes, so a green live run cannot be an extractor that
    found nothing to complain about (#3611 clauses 1–3 and 5).

    The row-shaped control is the one the clause names: adding the ceiling as an
    eighth table row is the fix a reader of that table would naturally make, and it
    is wrong — it would put a surface that sees nothing on an axis of what is seen,
    and quietly move the table's meaning.
    """
    text = _text("guard-coverage.md")
    notes = _ceiling_note(text)
    assert len(notes) == 1, "no live note to mutate, so no control below is real"
    note = notes[0]
    assert _ceiling_note_gaps(text) == [], "the live page already reports findings"

    # Clause 5, half one: the sentence deleted.
    deleted = text.replace(note + "\n", "", 1)
    assert deleted != text, "the seed did not remove the note"
    gaps = _ceiling_note_gaps(deleted)
    assert any("nothing on the page names both" in g for g in gaps), gaps

    # Clause 5, half two: the ceiling expressed as a table row instead of prose.
    sep = "|---|---|---|---|"
    row = ("| `app/harness/capabilities.py` | which tools the turn was ever offered "
           "| nothing; the envelope is cut before dispatch | `envelope_for` |\n")
    rowed = deleted.replace(sep + "\n", sep + "\n" + row, 1)
    assert rowed != deleted, "the seed did not add the row"
    gaps = _ceiling_note_gaps(rowed)
    assert any("the guard table gained a row" in g for g in gaps), gaps
    assert len(_guard_table_rows(rowed)) == GUARD_TABLE_ROWS + 1, (
        "the seeded row did not parse as a table row, so the row-form control above "
        "would have passed on a malformed line rather than on a real eighth row")

    # Clause 2: each observable fact, dropped one at a time. The phrase is matched
    # across whitespace because the page wraps at ~80 columns and several of these
    # phrases straddle a line break; a plain str.replace would silently seed nothing
    # for those and the control would pass on an untouched page.
    for phrase, _why in _CEILING_NOTE_FACTS:
        pattern = re.compile(r"\s+".join(map(re.escape, phrase.split())))
        cut, n = pattern.subn("", note, count=1)
        assert n == 1, f"the phrase {phrase!r} is not in the live note to drop"
        hedged = text.replace(note, cut, 1)
        assert hedged != text, f"the seed could not drop {phrase!r} from the note"
        gaps = _ceiling_note_gaps(hedged)
        assert any(phrase in g for g in gaps), (
            f"dropping {phrase!r} reds nothing: {gaps}")

    # Clause 1: a line citation on the sentence.
    numbered = text.replace(
        note, note.replace("not a content guard —",
                           "not a content guard (`app/harness/capabilities.py:524`) —"), 1)
    assert numbered != text, "the line-citation seed did not apply"
    assert any("line number" in g for g in _ceiling_note_gaps(numbered)), (
        "a line citation in the note reds nothing")

    # Clause 3: pointing at the owning row by number, and copying its mechanism.
    numbered_row = text.replace(
        note, note.replace("capability-ceiling row", "row 7"), 1)
    assert any("by NUMBER" in g for g in _ceiling_note_gaps(numbered_row)), (
        "citing the owning row by number reds nothing")
    copied = text.replace(
        note, note.rstrip(". ") + ", and a source listed in is dispatched under, so a "
        "name is unreachable because no one declared it rather than because someone "
        "listed it.", 1)
    gaps = _ceiling_note_gaps(copied)
    assert any("shares a" in g for g in gaps), (
        f"copying the owning row's mechanism into the note reds nothing: {gaps}")
    assert _shared_word_run(note, _authority_ceiling_row())[0] < 6, (
        "the live note already shares a long run with the row it points at — the "
        "control above would be grading a copy that already exists")


def test_the_ceiling_note_cost_no_other_page_and_no_new_command_block():
    """source: the page as a whole, and the three docs #3611 ruled need no note.
    claim: the note is collateral-free — the guard table still parses to
           `GUARD_TABLE_ROWS` rows, the page still carries `GUARD_COVERAGE_BLOCKS`
           fenced command blocks, and `harness.md`, `autonomy-jobs.md` and
           `workers.md` still never name the envelope function.
    verdict: #3611 clause 4. The two counts are the ones the page's own rails read:
             the #2391 node pairs this page's blocks byte-identically against the
             stamped tree, so justifying one sentence with a new command block would
             have cost a re-stamp — the sentence carries an inline command instead,
             and an inline span is not a block and is not executed by those nodes.

    The three-doc half is the checkable reading of "no other architecture file was
    edited": `harness.md` carries the ceiling in its module map and
    `autonomy-jobs.md` cites the module for the scheduled-task base set, so neither
    needed this line, and `workers.md`'s four "ceiling" hits are the output-token
    ceiling — a different mechanism that page says so about. If a later round spreads
    the envelope wording into any of them, this reds and the axis question gets asked
    again rather than answered by copy-paste. (`architecture/workers-jobs.md` is
    excluded on fact, not by favouritism: it already discusses `envelope_for` and owns
    the envelope from the worker side.)
    """
    text = _text("guard-coverage.md")
    assert len(_guard_table_rows(text)) == GUARD_TABLE_ROWS, (
        "the guard table is no longer the table the note explains an absence from")
    blocks = _fenced_blocks(text)
    assert len(blocks) == GUARD_COVERAGE_BLOCKS, (
        f"the page carries {len(blocks)} fenced blocks, not "
        f"{GUARD_COVERAGE_BLOCKS} — the stamp-pairing node compares this page against "
        "a stamped tree, so a new block is a re-stamp, not an addition")
    for slug in CEILING_SILENT_DOCS:
        assert CEILING_FUNCTION not in _text(slug), (
            f"{slug} now names {CEILING_FUNCTION}: #3611 ruled that page needs no "
            "availability note, so either that ruling changed and this list changed "
            "with it, or the line spread by copy instead of by decision")


# --------------------------------------------------------------------------- #
# guard-coverage.md — the other availability surface: the deny floor (#3828,
# 2026-11-06). #3611 put the ceiling on the page and left the floor off it, so the
# page answered "what stops an unattended turn calling X" with one filter of two.
# Measured before this node existed: `git grep -c tool_bans --
# architecture/guard-coverage.md` printed nothing, against five pages of
# `architecture/` that do name the module.
# --------------------------------------------------------------------------- #

#: The floor's module, and the subject of the row that owns it. Subject, not number, for
#: the reason `_authority_ceiling_row` spells out: #3560's row insert moved every number
#: below it, and this item's own text calls the owner "row 6" while the file at this HEAD
#: carries it as the sixth data row of a ladder that has grown since.
BANS_MODULE = "app/tool_bans.py"
BANS_ROW_SUBJECT = "Unattended tool bans"

#: What the sentence has to say, in the same observables-not-adjectives form as
#: `_CEILING_NOTE_FACTS`. Each is dropped one at a time by the control node below, so a
#: phrase that is nowhere in the live sentence fails loudly there rather than passing here
#: as a check that never had anything to check.
_BANS_NOTE_FACTS: tuple[tuple[str, str], ...] = (
    (BANS_MODULE,
     "stopped naming the module the standing bans are compiled from, leaving a reader "
     "pointed at a mechanism they cannot open"),
    (BANS_ROW_SUBJECT,
     "stopped pointing at the owning entry by its subject, the only spelling that "
     "survives the next entry being inserted above it"),
    ("no content",
     "stopped saying why the floor is out of this table for the same reason the ceiling "
     "is: a table keyed on what a guard sees has no cell for a surface that sees none"),
    ("same axis",
     "stopped tying the floor's exclusion to the ceiling's, which is the difference "
     "between one rule excluding two surfaces and two unrelated hedges"),
)


def _bans_note(text: str) -> list[str]:
    """Every sentence naming the deny-floor module."""
    return [s for s in _prose_sentences(text) if BANS_MODULE in s]


def _authority_bans_row() -> str:
    """The `Unattended tool bans` row of `authority-surfaces.md`, located by module cell.

    The same discipline as `_authority_ceiling_row`, mirrored: the ceiling row names
    `app/tool_bans.py` inside its own prose ("Row 6 (`app/tool_bans.py`) is its **floor**"),
    so a substring match would grade the ceiling's row as the floor's and then compare the
    note against the wrong text for the copy rule.
    """
    want = f"`{BANS_MODULE}`"
    rows = [ln for ln in _text(CEILING_OWNER_DOC).splitlines()
            if ln.startswith("| ") and want in
            [cell.strip() for cell in ln.split("|")]]
    assert len(rows) == 1, (
        f"{BANS_MODULE} is the module cell of {len(rows)} rows of "
        f"{CEILING_OWNER_DOC}, so the sentence's pointer has no single target")
    return rows[0]


def _bans_note_gaps(text: str) -> list[str]:
    """What is wrong with THIS text as the home of the deny-floor sentence."""
    gaps: list[str] = []
    bans_rows = [r for r in _guard_table_rows(text) if BANS_MODULE in r]
    if bans_rows:
        gaps.append(
            "the guard table gained a row for the deny floor "
            f"({bans_rows[0][:70]!r}) — it is prose for the reason the ceiling is: the "
            "table's axis is what a guard sees and the floor sees no content")
    notes = _bans_note(text)
    if not notes:
        gaps.append(
            f"nothing on the page names {BANS_MODULE}, so the page answers 'what stops an "
            "unattended turn calling X' with the ceiling alone — and a source that "
            "declares no capability set is not under the ceiling at all")
        return gaps
    if len(notes) > 1:
        gaps.append(f"{len(notes)} sentences name {BANS_MODULE}; the page asks for one")
    s = notes[0]
    flat = " ".join(s.split())
    for phrase, why in _BANS_NOTE_FACTS:
        if phrase not in flat:
            gaps.append(f"the sentence {why} — {phrase!r} missing")
    if CEILING_FUNCTION in s:
        gaps.append(
            f"the deny-floor sentence also names {CEILING_FUNCTION}, which makes it a "
            "second sentence naming both ceiling symbols: #3611 asks the page for exactly "
            "one, so the qualification has to ride the ceiling's own sentence")
    if re.search(r":\d", s):
        gaps.append("the sentence cites a line number, which is the spelling no rail "
                    "reads and nothing here needs: the claim is about a module")
    if re.search(r"\b(?:row|layer|entry)\s+\d+\b", s):
        gaps.append("the sentence points at the owning entry by NUMBER: a number is a "
                    "position, and #3560 inserting a row moved every number below it")
    n, run = _shared_word_run(s, _authority_bans_row())
    if n >= 6:
        gaps.append(f"the sentence shares a {n}-word run with the row it points at "
                    f"({run!r}) — it is meant to send the reader there, not to keep a "
                    "second copy of the mechanism to rot")
    return gaps


def test_guard_coverage_names_the_deny_floor_beside_the_ceiling():
    """source: architecture/guard-coverage.md, the prose block under the guard table.
    claim: one sentence names `app/tool_bans.py` as the page's other availability surface,
           says it reads no content and leaves the table by the same axis as the ceiling,
           and reaches the `Unattended tool bans` entry of
           `architecture/authority-surfaces.md` by that subject — with no row number, no
           line citation, and no more sentence naming `envelope_for` than #3611 left; and
           the ceiling's one sentence now limits itself to sources that declare a
           capability set, leaving the others to that floor and nothing more.
    verdict: #3828, from #3611's owed entry. Both halves were measured missing at HEAD
             e5604c44: the page carried zero hits for `tool_bans` (its only ban sentence
             is the `grant_create` one in §7, about a different surface), and the ceiling
             sentence said it removes "every tool name the source has not declared",
             which says nothing about a source that declared no set — the six that
             declare nothing are left to `app/tool_bans.py` and nothing else, which is the
             answer to the very question the note was written to answer.

    The floor sentence is pinned separately from the ceiling note rather than folded into
    `_ceiling_note_gaps` because the two must fail apart: a page that lost the floor has
    to red here and stay green there, or a reader cannot tell which availability surface
    the doc drifted on. `envelope_for` is banned from THIS sentence for that reason — the
    item's own text proposes writing the qualifier as a new clause naming
    `envelope_for`, and a second sentence naming both symbols would red #3611's
    `len(_ceiling_note(text)) == 1`; the control below seeds exactly that.
    """
    text = _text("guard-coverage.md")
    assert _bans_note_gaps(text) == [], _bans_note_gaps(text)
    assert len(_bans_note(text)) == 1, (
        "the live page stopped carrying exactly one sentence naming the floor")
    assert BANS_ROW_SUBJECT in _authority_bans_row(), (
        "the entry the sentence points at is no longer the unattended tool bans one, so "
        "the pointer was verified against a row that has since changed subject")
    assert (ROOT / BANS_MODULE).read_text(encoding="utf-8").count("WORKER_AUTOMOD_BAN") >= 1, (
        f"{BANS_MODULE} no longer spells the automod tuple, so the sentence's 'two "
        "tuples' is a claim about a file the tree does not have")

    # Location: with the ceiling note, where a reader meets the table — nowhere else.
    note = _bans_note(text)[0]
    pos = text.index(note[:60])
    assert text.index(GUARD_TABLE_HEADING) < pos < text.index("\n## 1. "), (
        "the deny-floor sentence is no longer in the prose block under the guard table, "
        "so it is not where the question it answers is asked")

    # The two sentences stay one each, and neither became the other.
    assert len(_ceiling_note(text)) == 1, (
        "the page now carries more than one sentence naming both ceiling symbols")
    assert BANS_MODULE not in _ceiling_note(text)[0], (
        "the floor was folded into the ceiling's sentence: two surfaces, one sentence, "
        "and the falsifier for each goes quiet when the other is edited")
    assert _ceiling_note_gaps(text) == [], _ceiling_note_gaps(text)
    assert len(_guard_table_rows(text)) == GUARD_TABLE_ROWS, (
        "the guard table grew, and neither availability surface has a cell on its axis")


def test_the_deny_floor_note_control_fails_when_it_is_deleted_rowed_or_merged():
    """Controls for the node above (#3828 clauses 1, 4 and 5): every way this sentence can
    stop doing its job is seeded in text this file writes, so a green live run cannot be an
    extractor that found nothing to complain about.

    The merge seed is the one this item's own text would have walked into: writing the
    qualifier as a fresh clause naming `envelope_for` reads as a better sentence and reds
    #3611's one-sentence node, so the page pays for a good edit with someone else's green.
    """
    text = _text("guard-coverage.md")
    notes = _bans_note(text)
    assert len(notes) == 1, "no live sentence to mutate, so no control below is real"
    note = notes[0]
    assert _bans_note_gaps(text) == [], "the live page already reports findings"
    assert _shared_word_run(note, _authority_bans_row())[0] < 6, (
        "the live sentence already shares a long run with the row it points at — the "
        "copy control below would be grading a copy that already exists")

    # Half one: the sentence deleted. Must red the floor and leave the ceiling alone.
    deleted = text.replace(note + "\n", "", 1)
    assert deleted != text, "the seed did not remove the sentence"
    gaps = _bans_note_gaps(deleted)
    assert any("nothing on the page names" in g for g in gaps), gaps
    assert _ceiling_note_gaps(deleted) == [], (
        "deleting the floor reds the ceiling node too, so the two sentences cannot be "
        "told apart and a reader gets one finding for two possible edits")

    # The wrong shape of fix: an eighth table row for a surface that sees no content.
    sep = "|---|---|---|---|"
    row = ("| `app/tool_bans.py` | may this turn call this tool at all | the tool name "
           "| both tuples, folded into every scope |\n")
    rowed = deleted.replace(sep + "\n", sep + "\n" + row, 1)
    assert rowed != deleted, "the seed did not add the row"
    assert any("gained a row for the deny floor" in g for g in _bans_note_gaps(rowed)), (
        "a table row for the floor reds nothing")
    assert len(_guard_table_rows(rowed)) == GUARD_TABLE_ROWS + 1, (
        "the seeded row did not parse as a table row, so the control above passed on a "
        "malformed line rather than on a real eighth row")

    # Each observable, dropped one at a time — the same whitespace-flexible cut the
    # ceiling's drop-one control uses, because the page wraps at ~80 columns.
    for phrase, _why in _BANS_NOTE_FACTS:
        pattern = re.compile(r"\s+".join(map(re.escape, phrase.split())))
        cut, n = pattern.subn("", note, count=1)
        assert n == 1, f"the phrase {phrase!r} is not in the live sentence to drop"
        hedged = text.replace(note, cut, 1)
        assert hedged != text, f"the seed could not drop {phrase!r} from the sentence"
        gaps = _bans_note_gaps(hedged)
        assert any(phrase in g for g in gaps), f"dropping {phrase!r} reds nothing: {gaps}"

    # A line citation, and the owning entry cited by position. Both needles are matched
    # across whitespace for the reason the drop-one loop above gives: the page wraps at
    # ~80 columns, and a `str.replace` aimed at "by the same axis" would silently seed
    # nothing on the line-wrapped spelling.
    def reseed(needle: str, replacement: str) -> str:
        pattern = re.compile(r"\s+".join(map(re.escape, needle.split())))
        cut, n = pattern.subn(replacement, text, count=1)
        assert n == 1, f"the seed needle {needle!r} is not on the page to replace"
        return cut

    numbered = reseed("by the same axis", "by the same axis (`app/tool_bans.py:23`)")
    assert any("line number" in g for g in _bans_note_gaps(numbered)), (
        "a line citation on the floor sentence reds nothing")
    numbered_row = reseed(f"**{BANS_ROW_SUBJECT}** row", "row 6")
    assert any("by NUMBER" in g for g in _bans_note_gaps(numbered_row)), (
        "citing the owning entry by number reds nothing")

    # Copying the owning row's mechanism onto the union page.
    copied = text.replace(
        note, note.rstrip(". ") + " — which is its floor and not the whole answer, and "
        "the capability ceiling narrows the reachable set further.", 1)
    assert copied != text, "the copy seed did not apply"
    assert any("shares a" in g for g in _bans_note_gaps(copied)), (
        f"copying the owning row's mechanism into the sentence reds nothing: "
        f"{_bans_note_gaps(copied)}")

    # The trap this item's own parenthetical sets: a second sentence naming both ceiling
    # symbols, which spends #3611's green to buy #3828's prose.
    merged = reseed("That floor is the page",
                    "That floor, under `app/harness/capabilities.py`'s `envelope_for`, "
                    "is the page")
    assert any(f"names {CEILING_FUNCTION}" in g for g in _bans_note_gaps(merged)), (
        f"a floor sentence that also names {CEILING_FUNCTION} reds nothing here")
    assert len(_ceiling_note(merged)) == 2, (
        "the seeded sentence did not become a second ceiling note, so the gap above is "
        "grading a shape that cannot occur — and #3611's node is the one that would have "
        "gone red instead")


# --------------------------------------------------------------------------- #
# The ambient cross-silencing scan: measured, not owed (#3622, 2026-11-02)
# --------------------------------------------------------------------------- #

#: The pointer #3622 retires. `architecture/ambient-context-injection.md` closed its
#: 2026-10-12 `#2599 landed` entry with "the scan that would settle it is recorded as owed
#: on #2599", but #2599 is `status: done` and that item's own owed-check pass had already
#: settled the question on 2026-10-16 — the page deferred a finished measurement to an item
#: that cannot perform it. A closed item is not an owner, and a page saying a closed
#: measurement is still owed is what makes the next pass book an absence that already
#: shut: the #2371 → #2379 → #2397 chain, #2933's sweep prose, and #3574's `#2027` pair are
#: that failure three times, in three different pages. So the pattern is pinned as a shape
#: rather than as this one sentence — the rot is the pointer, and the next page to rot will
#: carry a different number.
OWED_POINTER = re.compile(r"owed on #\d+")

#: The retired sentence exactly as the page carried it (its `:593`-`:595`, before this
#: round broke it across those lines). Fixture for the node below: a live page can satisfy
#: an absence check with a pattern that has never matched anything, and this item exists
#: because a previous pass rewrote two sentences elsewhere without retiring the claim — so
#: the reader is put to the text it is supposed to catch, the way
#: `test_the_rewrite_cost_page_no_longer_owes_a_measurement_it_published` does.
RETIRED_SCAN_POINTER = (
    "Ambient traffic here is thin enough that no crossed silencing had left a "
    "fingerprint, which is a coverage gap, not a clean bill; the scan that would settle "
    "it is recorded as owed on #2599.")


def _owed_pointer_gaps(text: str) -> list[str]:
    """Which closed-item ownership pointers this text makes, in the order it makes them.

    One function reads the live page and the fixture above, so the two cannot disagree
    about what the pattern is. `_flat` because the page is hand-wrapped: the retired
    sentence broke between "clean bill;" and "the scan that would settle it", so a
    raw-bytes match would miss the exact sentence it exists to catch.
    """
    return [m.group(0) for m in OWED_POINTER.finditer(_flat(text))]


def test_the_ambient_page_no_longer_owes_the_scan_it_already_records():
    """Clauses 1 and 2: the pointer is gone, and the pattern is proven to fire on the
    sentence it was taken out of.

    The scope is the whole page, and that is the whole point of the node. Every sibling
    node in this file bounds its scan at `## Review log`, because a dated entry is a record
    of what a past pass saw and is entitled to keep its wording — and that is exactly why a
    section-scoped absence check would have been GREEN HERE BEFORE ANY EDIT: the retired
    pointer lived inside the 2026-10-12 entry, the page's only `owed on` hit anywhere. The
    fix followed the `historical:` doctrine in `PATH_CITATION_EXEMPTIONS` and rewrote the
    sentence into the settled reading rather than deleting the entry, so the only assertion
    that can fail is one that reads the page end to end — which is also the shape of the
    acceptance check, `git grep 'owed on #'` returning zero hits on both pages.
    """
    page = _text("ambient-context-injection.md")
    assert _owed_pointer_gaps(RETIRED_SCAN_POINTER) == ["owed on #2599"], (
        "the retired sentence did not fire the pattern, so the absence below is a green "
        "light permanently fixed on a text that can never violate it")
    assert not _owed_pointer_gaps(page), (
        f"the page defers work to an item number again: {_owed_pointer_gaps(page)} — a "
        "closed item cannot own it, and the measurement behind this one is published below")


#: What the 2026-10-16 owed-check pass returned and the entry now records, quoted from
#: `~/obsidian/backlog/2599-ambient-decisions-is-keyed-by-session-not-turn-the.md`,
#: `owed_settled[0]` (`outcome: settled`, at `2026-10-16T04:32:56.624277`). Asserted as
#: prose against the page and deliberately NOT recomputed — see
#: `test_neither_doc_claims_module_recomputes_a_scan_it_is_only_meant_to_quote`, which is
#: the pin that keeps it that way. Re-running the scan over a fresh window is owed-check
#: work; the pre/post split is quoted with its own arms (PRE 19/6/18, POST 6/3) rather than
#: only the totals, because the arms are what make the reading decisive: the pre-fix arm is
#: identical to the 2026-10-12 fingerprint, so every surviving pre-fix ambient turn was
#: already in the count and no later traffic can answer the question.
SETTLED_SILENCING_SCAN = {
    "files the scan walked": "11,801 files",
    "the uncompressed half of that walk": "10,106",
    "the compressed half of that walk": "1,695",
    "files that would not parse": "0 unparseable",
    "`ambient_decide` tool_call rows in the corpus":
        "25 `ambient_decide` tool_call rows",
    "silent ambient breadcrumbs in the corpus": "9 silent ambient breadcrumbs",
    "files touching the tier": "22 files touching the tier",
    "the fingerprint the ruling turns on": "0 files where breadcrumbs outnumber calls",
    "ambient turn segments, the direct test the aggregate cannot be":
        "43 ambient turn segments",
    "the land stamp the pre/post split is taken at": "2026-10-12T08:50:47Z",
    "the pre-fix arm": "PRE-fix 19 calls / 6 crumbs / 18 files",
    "the post-fix arm": "POST-fix 6 / 3",
}


def test_the_ambient_page_records_the_settled_scan_with_the_numbers_that_settled_it():
    """Clause 1's positive half: the retired pointer is replaced by the reading, with the
    figures, the date, and the verdict the pass itself returned.

    Every figure is compared against the page and none against the corpus, and the tamper
    after the loop is what proves that: if these numbers were recomputed, or merely
    restated from this constant, rewriting one of them on the page would change nothing and
    `still_present` would come back the full length.
    """
    flat = _flat(_text("ambient-context-injection.md"))
    assert "2026-10-16" in flat, (
        "the reading lost the date it was measured on, so a reader cannot tell it is "
        "four days after the entry it sits in rather than the entry's own first look")
    assert _flat('"decisive against recheck"') in flat, (
        "the page does not carry the verdict the pass returned, which is the sentence that "
        "tells a reader not to book the scan again")
    for what, figure in SETTLED_SILENCING_SCAN.items():
        assert _flat(figure) in flat, (
            f"the page no longer states {what} as {figure!r} — the pass returned it on "
            "2026-10-16 and this page is the only live place it can be read")

    tampered = flat.replace("0 files where breadcrumbs outnumber calls",
                            "3 files where breadcrumbs outnumber calls", 1)
    assert tampered != flat, (
        "the seeded tamper did not take, so the figure loop above is untested")
    still_present = [figure for figure in SETTLED_SILENCING_SCAN.values()
                     if _flat(figure) in tampered]
    assert len(still_present) == len(SETTLED_SILENCING_SCAN) - 1, (
        f"rewriting the fingerprint in a copy of the page dropped "
        f"{len(SETTLED_SILENCING_SCAN) - len(still_present)} figures, not exactly one — so "
        "that loop is not reading the numbers off the page")


#: What re-walking the corpus would take. The session corpus lives under the runtime data
#: root and a fifth of it is compressed, so a node that recomputed the scan would have to
#: name the corpus root or the compressed suffix. Spelled by concatenation because this
#: module's own source is what the check reads: a marker written literally would be the
#: thing the node bans, and the node would stay green until someone edited the comment.
RESCAN_MARKERS = ("lloyd-data" "/sessions", ".json" ".gz")

#: The corpus root is banned from both modules; the compressed suffix only from this one,
#: because `test_research_doc_claims.py` has nodes reading compressed fixtures of its own.
#: Naming the corpus is what clause 3 forbids wherever either page is quoted; the suffix is
#: the tell that a walk here would be of THIS scan, whose figures live in this file.
RESCAN_SCOPE = ((Path(__file__), RESCAN_MARKERS),
                (Path(__file__).with_name("test_research_doc_claims.py"),
                 RESCAN_MARKERS[:1]))


def test_neither_doc_claims_module_recomputes_a_scan_it_is_only_meant_to_quote():
    """Clause 3: the settled figures stay prose in both doc-claims modules.

    Not a stylistic preference. `tests/conftest.py:241` refuses the suite against the
    production tree, and a gate worktree's own data root is empty, so a node that walked
    the corpus would either fail in a round for a reason that is not the doc's — the trap
    #2933's block documents and #3574's `SETTLED_PAIRING` repeats — or, worse, pass while
    measuring an empty directory and certify a page nobody checked. Retention only deletes,
    so a later walk is not even the same corpus. Re-running over a fresh window is owed-check
    work, recorded on this item.

    The fixture at the end is the same control as the pointer node's: markers that have
    never fired on either module are worth nothing until they fire on something, and it is
    assembled FROM the markers rather than written out, because writing it out would put
    every marker back into the source this check reads.
    """
    for mod, markers in RESCAN_SCOPE:
        hits = [m for m in markers if m in mod.read_text(encoding="utf-8")]
        assert not hits, (
            f"{mod.name} now names the runtime session corpus ({hits}), which means a node "
            "in it is recomputing a scan whose figures are quoted prose from a settled "
            "owed-check pass — see SETTLED_SILENCING_SCAN")

    root, suffix = RESCAN_MARKERS
    planted = (f'for p in sorted(HOME / "{root}"):\n'
               f'    with read_compressed(p if p.endswith("{suffix}") else p) as fh:\n'
               '        pass\n')
    assert [m for m in RESCAN_MARKERS if m in planted] == list(RESCAN_MARKERS), (
        "a planted corpus walk tripped none of the markers, so the absences above "
        "assert nothing")


# --- #3748 clause 5: which 27/60 is citable, stated on both surfaces -------------------

def test_the_two_denominators_are_labelled_on_both_surfaces_that_publish_them():
    """#3748 clause 5: 27/60 is the fire's own citable figure; 30/66 and 35/72 are pooled.

    #3419's owed entry #4 (2026-11-03) ruled that the #2194/#3200 owed entries cite
    27/60 — the 2026-10-26 fire's OWN 10-control denominator — while 30/66 is that same
    window POOLED against the committed corpus (rendered inside the 2026-11-02 fire's
    report); 2026-11-02's pair is its own 34/60 versus the probe's pooled 35/72. A
    ruling nobody can read is not a ruling, so the labelling on both surfaces that
    print the figures is pinned here: the architecture page's `Read the denominators
    before the numerators` section and the probe's module docstring must each call
    27/60 the own-denominator figure and associate 30/66 with pooling; the probe's must
    carry 34/60 and 35/72 the same way.
    """
    page = (ROOT / "architecture" / "context-window.md").read_text(encoding="utf-8")
    i = page.index("Read the denominators before the numerators")
    sec = page[i:i + 2400]
    assert "27/60" in sec and "30/66" in sec, "the section lost one of the two figures"
    seg_own = sec[sec.index("27/60"):sec.index("27/60") + 400]
    assert "own denominator" in seg_own and "cite" in seg_own, (
        f"27/60 is not labelled the citable own-denominator figure: {seg_own!r}")
    seg_pool = sec[sec.index("30/66"):sec.index("30/66") + 400]
    assert "pool" in seg_pool, f"30/66 is not labelled as the pooled read: {seg_pool!r}"
    seg_1102 = sec[sec.index("34/60"):sec.index("34/60") + 400]
    assert "35/72" in seg_1102 and "pool" in seg_1102, (
        f"the 2026-11-02 own/pooled pair is not stated: {seg_1102!r}")

    sys.path.insert(0, str(ROOT / "eval"))
    import summary_length_attribution_probe as _probe
    doc = _probe.__doc__ or ""
    anchor = "Label the two figures beside these dates"
    assert anchor in doc, "the probe docstring lost its labelling paragraph"
    # Scoped to the labelling paragraph: the docstring's own per-window TABLE also
    # carries 30/66 and 35/72 as raw digits, and a first-index search would land on
    # the table — a label read beside an unlabelled table row is a false pass.
    lab = doc[doc.index(anchor):doc.index(anchor) + 1400]
    for fig in ("27/60", "30/66", "34/60", "35/72"):
        assert fig in lab, f"the labelling paragraph lost {fig}"
    seg = lab[lab.index("27/60"):lab.index("27/60") + 300]
    assert "OWN denominator" in seg and "cite" in seg, (
        f"27/60 is not labelled the citable own-denominator figure: {seg!r}")
    seg = lab[lab.index("30/66"):lab.index("30/66") + 300]
    assert "pool" in seg, f"30/66 is not labelled as pooled: {seg!r}"
    seg = lab[lab.index("34/60"):lab.index("34/60") + 300]
    assert "35/72" in seg and "pool" in seg, (
        f"the labelling paragraph lost the 11-02 own/pooled pair: {seg!r}")


# ── #3747 — the repetition measurement beside the two broken control rows ─
#
# The page's persistence table carries `16/60` and `27/60 — **control bound broken**` and
# used to carry no attribution beside either: the nearest prose (#3419's keep ruling) says
# only that the ruling rests on the three healthy windows. #3747 put a measurement there —
# the dated output of `eval/summary_length_repetition_run.py`, folded 24 times over one
# committed fixture at shipped decoding with the sidecar off. The node below does not
# retype that run's numbers; it reads the committed artifact and requires the page to
# match it, so a re-run that moved the paragraph without moving the artifact, or the other
# way round, is a red test rather than two documents that disagree.

def _repetition_block_and_artifact():
    """(the page's measurement paragraph, the artifact it must match)."""
    sys.path.insert(0, str(EVAL))
    import summary_length_repetition_run as REP

    art = REP.read_artifact()
    page = (ARCH / "context-window.md").read_text(encoding="utf-8")
    flag_row = page.index("16/60 — **control bound broken**")
    # Bounded on BOTH sides: from the broken-control row down to the paragraph that
    # follows the table. Searching the whole page would let a number cited 400 lines
    # away satisfy the check, and "the measurement sits beside the rows it explains" is
    # half of what this clause asks for.
    after = page[flag_row:flag_row + 6000]
    block = after[:after.index("\nRead the denominators")]
    return block, art


def test_the_broken_control_rows_now_carry_the_dated_measurement():
    """n, min/median/max and the verdict label, on the page, equal to the artifact's."""
    import re

    block, art = _repetition_block_and_artifact()
    d = art["distribution"]
    assert art["measured_at"][:10] in block, "the page's measurement carries no date"
    assert "2026-11-04" in block and art["measured_at"][:10] == "2026-11-04"
    m = re.search(r"n=(\d+), min (\d+) / median (\d+) / max (\d+)", block)
    assert m, f"the page has no n/min/median/max quadruple: {block[:400]!r}"
    assert [int(g) for g in m.groups()] == [d["n"], d["min"], d["median"], d["max"]], (
        f"the page quotes {m.groups()} but the committed artifact measured "
        f"{(d['n'], d['min'], d['median'], d['max'])}: re-run the runner or fix the page, "
        "but do not leave the two disagreeing")
    assert art["verdict"] in block, "the page does not name which label the run returned"
    assert d["below_bound"] == int(re.search(
        r"(\d+) of \d+ draws under", block).group(1)), (
        "the page's count of draws under the bound is not the artifact's")
    assert str(d["at_or_above_lowest_healthy_mean"]) == re.search(
        r"(\d+) of \d+\n?at/above", block).group(1), (
        "the page's count of draws reaching the healthy band is not the artifact's")
    for fig, live in ((2997, art["corpus_bands"]["healthy_means"]),
                      (2669, art["corpus_bands"]["flagged_means"])):
        assert fig in live, f"{fig} is no longer a band mean; the page's comparison is stale"


def test_the_page_keeps_the_two_rulings_that_bound_that_measurement():
    """Non-poolability of 2026-11-02, and 2700 as a window-mean predictor only.

    Both are rulings the run had to inherit rather than re-derive (#3419's owed entry at
    2026-11-03T23:47:40Z, and the probe's own control rows at 2762 and 3027 chars). They are
    the sentences that stop a later reader pooling a knob-ON fire with this knob-OFF
    distribution, or treating 2700 as a per-row tripwire, so the node demands each by the
    evidence it names — not by the phrase.
    """
    block, _ = _repetition_block_and_artifact()
    assert "not poolable with the five" in block, (
        "the page lost the 2026-11-03 ruling that the knob-ON window is not poolable")
    assert "2026-11-03T23:47:40Z" in block, "the ruling is not dated to its owed entry"
    assert "1f6bf5c7" in block and "microcompact_reduction_sidecar" in block, (
        "the ruling names no flip commit, so it cannot be re-checked")
    assert "knob-**on**" in block and "knob-**off**" in block, (
        "the two regimes are not both named, which is what makes the numbers comparable")
    assert "window-mean predictor and never a per-row tripwire" in block
    assert "3027" in block and "2762" in block, (
        "the two at/above-the-bound counterexamples are not cited, so the caveat is bare")
    # And the limit the run itself states: reachability, not cause.
    assert "no cause" in block.lower() and "assigns no cause" in block.lower(), (
        "the page does not say what the measurement cannot decide")
    assert "eval/summary_length_repetition_run.py" in block, (
        "the page names no command to re-measure by — the whole point of #3200's guard")


def test_both_arch_review_keeper_dirs_state_their_bound_where_they_state_the_keeping():
    """#4058: an unbounded keeper stays invisible exactly as long as a rationale says it is bounded.

    Each keeper saves a WHOLE copy of the doc — `keep_conflict` one file per unit
    per HEAD move, `keep_rejected` one per unit per day — under the automod state
    root, which is outside the data root the groundskeeper retention rules cover, so
    nothing else ever removes them. The live box still carries `arch-review-conflicts/
    group-workers-jobs-Intake-1790569732.md`, 54,303 bytes, written 2026-09-27 and never
    read. What let that read as accounted for was this module's own exemption for the
    dir, which said the keepers were "swept with the round" — wrong about the writer (the
    gate writes none of them; `keep_conflict` does, keyed by unit, not by round id) and
    wrong about the collector (nothing swept them then, and the 45-day-old file is the
    proof).

    So the bound is graded as prose here: the number in the SAME sentence as the dir, for
    both keeper dirs, and the number is the one the writers enforce. And the reason names
    the writer that prunes, with no wording left standing that a round or a gate takes the
    files back — a rationale that does that is what let the store grow.
    """
    from workers.sources import arch_review as AR

    assert AR.MAX_KEPT_PER_UNIT == 3, (
        "both keeper sentences on the page are written for the number 3, so the constant "
        "moved without the prose — the drift this node exists to catch")
    bound = f"at most {AR.MAX_KEPT_PER_UNIT} files"
    flat_text = _flat(_text("arch-review.md"))
    sentences = _sentences(flat_text)
    # The two keepers are cited in the two spellings the page already admits: the
    # conflicts dir by its path-shaped citation, which carries the exemption this
    # round corrected, and the rejected dir by its backticked name — the page names
    # the store without adding a path row that resolves under none of the four roots.
    # Both are matched by their opening backtick, so re-spelling one of them is a
    # retraction this node sees.
    for dirname in ("arch-review-conflicts", "arch-review-rejected"):
        marker = f"`{dirname}"
        naming = [s for s in sentences if marker in s]
        assert naming, f"architecture/arch-review.md no longer names {marker} at all"
        unbounded = [s for s in naming if bound not in s]
        assert not unbounded, (
            f"{len(unbounded)} of the {len(naming)} sentences naming {marker} state no "
            "bound: the keeping and its limit have to be one sentence, or a reader who "
            "stops at 'kept for a human to read' has been told the content is kept forever")
    assert "REJECTED_DIRNAME" in flat_text, (
        "the rejected keeper is named only by its store spelling, so the page must also "
        "give the constant a reader can find in workers/sources/arch_review.py")

    reason = _flat(PATH_CITATION_EXEMPTIONS["arch-review.md"]["arch-review-conflicts/"])
    for word in ("swept", "sweep"):
        assert word not in reason.lower(), (
            "the exemption again explains the store away by saying something sweeps it "
            f"away — nothing does, the writer prunes: {reason}")
    assert "keep_conflict" in reason and "prune" in reason.lower(), (
        "the exemption must name the writer that owns the dir and the pruning that bounds "
        f"it, not a round that never touched it: {reason}")


# ---------------------------------------------------------------------------
# #4047: B8's authority cell carries both halves of the egress seam #3846 split.
#
# `agent_mcp/egress.py:882` reads `enforced = enforce_on()` and every DENY branch
# is gated on it — `:896` (`enforced and not host`), `:899` (the private-host
# floor), `:904`, with `_decide` reached only from the `enforced or attended_here`
# branch at `:906`. So with `harness.egress_policy.enforce: false` (still live at
# `config.yaml:806`) the destination axis records and never refuses, which is what
# T-19's zero-deny week measured and what B8's cell said. What it did not say is
# the other half: the credential swap at `:997` —
# `credential_store.substitute_headers(headers, destination)` — consults nothing,
# and `app/harness/credential_store.py:380-386` spells the split out: "with
# `enforce` off this module only decides which bytes go on the wire." A row that
# flattens the seam to "records rather than refuses" reads as nothing happening on
# this boundary, which is exactly backwards for the one control that fills in a
# real secret for a bound destination.
# ---------------------------------------------------------------------------

#: B8's cells, by the boundary table's column order: flow, artefacts, who
#: authorizes, controls. The cell this node grades is the third of those.
_B8_AUTHORIZES = -2


def _threat_model_boundary_rows():
    """The Boundaries table of `architecture/threat-model.md`, through the extractor
    that already grades it in `tests/test_threat_model_doc.py`.

    Loaded from the file rather than imported as `tests.…`: the two files are
    siblings that pytest loads independently, and a re-implemented splitter here
    would be a second parser of a table whose whole value is that one reader sees
    it the way another does. Same reason this suite loads the hyphenated scripts by
    path instead of importing them.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_threat_model_doc_extractors", str(ROOT / "tests/test_threat_model_doc.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # `_rows(_section(...), "B")`, not the sibling's `boundaries()`: that one
    # returns the SET of ids, which is enough to grade coverage and cannot show
    # what a cell says.
    return mod._rows(mod._section(mod._text(), mod.BOUNDARIES), "B")


def test_b8_carries_the_disarmed_refusal_and_the_armed_credential_swap():
    """Clause 4: B8's "Who authorizes" cell states both halves of the current
    state, because the sentence that was true of the whole seam is now true of one
    half of it.

    The failure this pins is a flattening, not a typo: "a destination table that
    records rather than refuses on this box" was correct while it described the
    only decider on the row, and after #3846 (`a092f430`, 2026-11-06) it describes
    the refusal half while the content half of the same `guard` call runs
    unconditionally. A reader weighing whether a credential can reach an unbound
    host on this box reads the flattened version and concludes the row is inert.

    Asserted on words a reader can act on rather than on a citation, because the
    cell already cited `agent_mcp/egress.py` before the fix — a citation-only
    check would have passed the old sentence. The paired halves: the flag, the
    refusal it disarms, the swap, and the fact that the swap does not consult it.
    """
    cells = dict(_threat_model_boundary_rows())["B8"]
    who = cells[_B8_AUTHORIZES]
    assert "records rather than refuses" in who, (
        "the cell lost the wording the refusal half genuinely still carries on this "
        "box — `enforce` is false, so nothing refuses")
    assert "enforce" in who and "`false`" in who, (
        "the cell no longer names the flag that disarms the destination axis")
    assert "#3846" in who, (
        "the cell does not say the seam was split, so its single verdict still "
        "reads as covering the whole row")
    assert "armed" in who and ("guard" in who or "swap" in who), (
        "the cell still flattens the seam: the destination-keyed credential swap "
        f"inside `guard` is armed whatever `enforce` says: {who[:200]}")
    assert "credential_store.py::substitute_headers" in who and "placeholder" in who, (
        "the armed half is named without the function and the mechanism, so a "
        "reader cannot go and read the decider")
    assert "outbound_content.py:526" not in cells[-1], (
        "B8's controls column cites `redact` — the findings-excerpt text redactor — "
        "as this boundary's outbound-content control again")


# ---------------------------------------------------------------------------
# #4148: §3's retirement route is a deletion, and its recovery command is a
# template because the sha is not knowable at filing time.
# ---------------------------------------------------------------------------

def test_the_superseded_paragraph_files_a_deletion_with_a_placeholder_sha():
    """#4148 clause 3. §3 used to tell a reader the review turn files "retire
    `architecture/<slug>.md` → `.archive/`" — a destination this checkout does not
    have, kept out of git by `.gitignore` and therefore outside every ref and inside
    `git clean -fdx`. The paragraph now names a deletion and the one way back: the
    deletion commit's parent, which is how this page's own opening paragraph and
    `architecture/index.md`'s `## Retired (in git history alone)` section already
    reach every retired doc.

    The recovery command it offers carries a literal `<sha>` and no hex, on purpose:
    the commit that deletes a doc does not exist when its item is filed, and
    `test_every_archive_recovery_command_the_docs_name_resolves` runs every hex-sha'd
    command this corpus backticks through `git cat-file -e` — so inventing a sha here
    is a red gate over a true sentence. The two real commands the page already carries
    (`f80c9d00`, `b94be171`) are what keep that node's `>= 3` floor a count of commands
    that resolve rather than a count of templates.
    """
    text = _text("arch-review.md")
    anchor = "`superseded` and `aspirational`"
    assert anchor in text, "§3's retirement paragraph no longer opens with its anchor"
    start = text.index(anchor)
    para = " ".join(text[start:text.index("\n\n", start)].split())
    assert "deletion" in para and "git history" in para, (
        f"the paragraph stopped naming what a retirement is: {para[:240]}")
    assert "`git show <sha>^:architecture/<slug>.md`" in para, (
        "the paragraph no longer offers the recovery command, or offers it spelled "
        "with something other than the <sha> placeholder")
    assert RECOVERY_CMD.findall(para) == [], (
        f"the paragraph invented a runnable-looking sha, which the resolver node "
        f"named above will rightly refuse: {RECOVERY_CMD.findall(para)}")
    assert "→ .archive/" not in para and "retire architecture/" not in para, (
        f"the old 'retire … → .archive/' title is back where a human reads it: "
        f"{para[:200]}")
    # The exemption a tidy rewrite must not orphan. `PATH_CITATION_EXEMPTIONS` keeps an
    # 'arch-review.md' → '.archive/' entry, and the node policing that list refuses an
    # entry the doc no longer cites — so emptying this page of `.archive/` spans to
    # make §3 clean would go red two nodes away, on a stale excuse. The §1 sentence
    # ("never `.archive/` or a subdirectory") is what earns it, and it still stands.
    cited = {span for span, _p, _l in cited_citations(text)}
    assert ".archive/" in cited, (
        "arch-review.md stopped citing `.archive/` anywhere, which turns its "
        "PATH_CITATION_EXEMPTIONS entry into the stale excuse the anti-growth node "
        "refuses — restore the sentence, do not delete the entry")
    shas = {sha for sha, _path in RECOVERY_CMD.findall(text)}
    assert {"f80c9d00", "b94be171"} <= shas, (
        f"the page lost one of its two real recovery commands; it now carries "
        f"{sorted(shas)}")
    corpus = {m for slug in RECOVERY_DOCS for m in RECOVERY_CMD.findall(_text(slug))}
    assert len(corpus) >= 3, (
        f"only {len(corpus)} recovery commands across {list(RECOVERY_DOCS)}: the "
        "resolver node's floor is about commands that RESOLVE, so a thin harvest "
        "means the pointers went away rather than getting fixed")


# --------------------------------------------------------------------------- #
# editing-safeguards.md's tolerated-pyflakes counts (#4131)
# --------------------------------------------------------------------------- #

#: The retired figure, assembled from two literals so this file cannot hold the
#: string the sweep in `tests/test_lint_findings.py` forbids under `tests/`.
_STALE_FIGURE = "~" + "69"

#: Present-tense forms of "the code says it", which are the claims #4131 falsifies.
#: The page may quote the figure, may refute it, and a dated entry may report what
#: an earlier pass believed about it; what it may not do is tell a reader today
#: that the code is carrying it. Past tense ("was still carried", "used to quote")
#: is what the page says instead and stays legal.
_PRESENT_TENSE_CARRIER_CLAIMS = ("is still carried", "are still carried",
                                 "still says so", "still carries",
                                 "still quotes")

#: The command that produced the pair, which the page has to keep publishing.
_MEASURE_CMD = "python -m pyflakes $(git ls-files '*.py') | wc -l"


def _sentences_quoting(text: str, needle: str) -> list[str]:
    """Every sentence of `text` that quotes `needle`, whitespace flattened.

    Sentence-scoped rather than page-scoped because the page is *meant* to name the
    figure — refuting it is the whole point of two of its bullets — and only the
    sentence claiming the code is carrying it today is the false one. Split on
    sentence punctuation after flattening: the doc is hand-wrapped at ~78 columns,
    so a carrier sentence straddles two lines, and splitting on a period that is
    followed by whitespace keeps a `stdout).` or `e.g.` boundary from throwing the
    window around the figure into a different sentence than a reader would call it.
    """
    flat = _flat(text)
    return [s for s in re.split(r"(?<=[.!?])\s+", flat) if needle in s]


def test_editing_safeguards_reports_the_retired_pyflakes_figure_only_in_the_past_tense():
    """#4131 clause 3. This page is the one surface that knows the figure names no
    scope, and until now it asserted the code was still saying it: both live
    carrier sentences and the 2026-11-15 review-log entry named
    `agent_mcp/_edit_diagnostics.py`, `app/lint_findings.py`, `config.yaml` and two
    test headers as still carrying it. #4131 removed the figure from all five on
    2026-11-15, which made each of those sentences false in the same commit that
    fixed the code — and a doc that outlives its own carriers sends the next reader
    hunting for a comment that is no longer there.

    Three halves, because a doc-vs-tree node that only asserts an absence grades the
    prose and never the tree:

      * no live sentence, and no review-log entry citing #4131, claims the figure is
        carried in the present tense;
      * every path those figure-quoting sentences still name is read back and proven
        free of the figure — the page's claim about the code, checked against the code;
      * the measured pair, its date and its command are still the ones the 2026-11-14
        measurement produced, unmoved by the prose edit that was made around them.
    """
    doc = _text("editing-safeguards.md")
    body = doc[:doc.index("## Review log")]

    live = _sentences_quoting(body, _STALE_FIGURE)
    assert live, (
        "the live prose stopped quoting the retired figure altogether, so this node "
        "is reading nothing: the refutation was deleted or the figure renamed")
    offending = [s for s in live if any(c in s for c in _PRESENT_TENSE_CARRIER_CLAIMS)]
    assert offending == [], (
        f"the live page still tells a reader the code carries the figure: {offending} "
        "— the five carriers were emptied on 2026-11-15, and a carrier sentence that "
        "outlives its carriers is a false instruction, not a stale one")

    named = sorted({p for s in live for p in re.findall(r"`([\w./-]+\.(?:py|ya?ml))`", s)})
    assert named, (
        "the sentences quoting the figure name no file, so the tree half of this "
        "check would be passing on an empty harvest")
    for rel in named:
        path = ROOT / rel
        assert path.is_file(), (
            f"the carrier sentence names {rel}, which is not in this tree — the path "
            "citation node reports absent citations, but this node may not read a "
            "missing file as a figure-free one")
        assert _STALE_FIGURE not in path.read_text(encoding="utf-8", errors="replace"), (
            f"the page says {rel} no longer quotes the figure, and it still does")

    log = doc[doc.index("## Review log"):]
    cited = [b for b in log.split("\n- ") if "#4131" in b]
    assert cited, (
        "no review-log entry cites #4131 any more, so whatever that entry claimed "
        "about the five carriers has left the graded surface")
    for entry in cited:
        bad = [s for s in _sentences_quoting(entry, _STALE_FIGURE)
               if any(c in s for c in _PRESENT_TENSE_CARRIER_CLAIMS)]
        assert bad == [], (
            f"a review-log entry citing #4131 asserts the figure is in the code "
            f"today: {bad} — a dated record may keep its finding in the past tense")

    flat_body = _flat(body)
    app_counts = (set(re.findall(r"`app/` alone is (\d+)", flat_body))
                  | set(re.findall(r"(\d+) in `app/`", flat_body)))
    tree_counts = (set(re.findall(r"every tracked `\.py` is (\d+)", flat_body))
                   | set(re.findall(r"(\d+) across every tracked `\.py`", flat_body)))
    assert app_counts == {"30"} and tree_counts == {"261"}, (
        f"the page no longer publishes the 2026-11-14 pair it re-measured: "
        f"`app/`={app_counts}, every tracked `.py`={tree_counts}")
    assert _MEASURE_CMD in flat_body, (
        "the command that produced the pair left the page along with the prose edit, "
        "which turns the figures back into an assertion nobody can re-run")
    assert "measured 2026-11-14" in flat_body, (
        "the date the pair was measured on left the page, and a count with no date "
        "is the exact defect #4131 is about")

    # Shown able to fail, on the three sentences this commit retired — the two
    # live carrier sentences and the review-log claim, in the wording they had
    # before the edit. A pattern that does not fire on the text it was written
    # against has graded nothing.
    retired = [
        'and `config.yaml`\'s "' + _STALE_FIGURE + '" is neither scope and still '
        'says so (#4131).',
        'the "' + _STALE_FIGURE + '" CLAUDE.md used to quote names neither scope and '
        'is still carried by `agent_mcp/_edit_diagnostics.py`, '
        '`app/lint_findings.py`, `config.yaml` and two test headers — #4131).',
        'because the "' + _STALE_FIGURE + '" this doc refutes is still carried by '
        'two modules, `config.yaml` and two test headers (#4131);',
    ]
    fired = [s for s in retired
             if any(c in _flat(s) for c in _PRESENT_TENSE_CARRIER_CLAIMS)]
    assert len(fired) == len(retired) == 3, (
        f"the carrier-claim pattern fired on only {len(fired)} of the 3 retired "
        "sentences, so the absence asserted above may be a pattern that could never "
        "have matched this page")


# ---------------------------------------------------------------------------
# The citations inside the mover ruling's own comments (#4158 clause 5)
# ---------------------------------------------------------------------------
#
# Every anchor rail in this file parses the ARCHITECTURE DOCS — `py_anchor_citations`
# walks `ARCH`, the span rule walks `slug`s, the gap rail at `_line_citation_gaps` walks
# doc text. None of them has ever read a citation inside a code COMMENT, and that is why
# four of them had silently drifted by the time #4158 measured them: the guard cited
# `scripts/automod/backlog.py:1397` for `WITNESS_ARTIFACT_DIR`, which sits at :1426;
# `scripts/automod/vault_round.py:1735` for the vault-relative path rule, where the
# refusal is raised at :1934; its own `:264` for the cite-by-line-number header, which is
# at :300; and `backlog/3686-…md:139` for the `vault_write`-content criticism, which is at
# :169. A comment citation is load-bearing in exactly the way a doc citation is — the
# mover sentences carry the carrier for a RULED policy, and a reader who follows a dead
# line number checks nothing — so the smallest rail that says so is this one. Scoped to
# the mover region of the two files that hold the ruling, because the rest of those files'
# citations are other rails' claims; the node states the regions it read rather than
# implying it swept the tree.
_MOVER_RULING_REGIONS: dict[str, str] = {
    #: From the fourth policy's header to end of file — the shapes comment, the denial
    #: docstring and the #3737 witness header all live below it.
    "app/harness/protected_paths.py": "# The vault tree as a Bash-only write root (#3701)",
    #: From the #3737 test header to end of file: the block that advises the mover lane,
    #: the staging-lane node, and #4158's wording pins.
    "tests/test_bash_write_guard.py": "# ── #3737: the refusal for a witness-extract",
}

#: What each citation in those regions is cited FOR, and the text its target line has to
#: carry. A line-number-only check could be satisfied by any in-range number; this is the
#: half that makes the check mean something.
_MOVER_RULING_CITATIONS: tuple[tuple[str, int, str, re.Pattern[str]], ...] = (
    ("app/harness/protected_paths.py", 300, "the header that states the tail-placement rule "
     "for documents citing this file by line number",
     re.compile(r"cite this file by line number")),
    ("scripts/automod/backlog.py", 1426, "the witness-artifact directory constant",
     re.compile(r"^WITNESS_ARTIFACT_DIR\s*=")),
    ("scripts/automod/vault_round.py", 1934, "the refusal of a path that is not "
     "vault-relative", re.compile(r"not a safe vault-relative path")),
    ("backlog/3686-commit-the-gate-to-land-lag-witness-bytes-for-3541.md", 169,
     "the criticism of bytes that travelled through vault_write's content argument",
     re.compile(r"travelled through \S*vault_write\S* content argument")),
)

#: `path.py:123` / `note.md:123`, and the bare `` `:123` `` a file uses to cite itself.
_MOVER_CITED_LINE = re.compile(r"(?P<path>[\w./$~#-]+\.(?:py|md)):(?P<line>\d+)")
_MOVER_SELF_LINE = re.compile(r"`:(?P<line>\d+)`")


def _mover_citation_key(spelling: str) -> str:
    """A cited path as the table keys it, with the vault root made relative.

    The comments cite the note as `~/obsidian/backlog/…md` because that is how a reader
    opens it; the table keys it vault-relative because that is how every other rail in
    this file names a vault document. One normalisation, applied to both sides of the
    comparison, so the two spellings cannot drift apart.
    """
    prefix = "~/obsidian/"
    return spelling[len(prefix):] if spelling.startswith(prefix) else spelling


def _mover_citation_target(rel: str) -> Path | None:
    """Where a cited path actually is: the checkout first, then the vault."""
    for base in (ROOT, VAULT_ROOT):
        p = base / rel
        if p.is_file():
            return p
    return None


def _mover_comment_citations() -> dict[tuple[str, int], set[str]]:
    """Every line citation in the mover regions, keyed by (target, line).

    The value is the set of files that make it — the guard cites the #3686 note and this
    file does too, and one drifted spelling in one of them is enough to turn the node red,
    so the failure has to name every place to fix.
    """
    found: dict[tuple[str, int], set[str]] = {}
    for citing, marker in _MOVER_RULING_REGIONS.items():
        text = (ROOT / citing).read_text(encoding="utf-8")
        start = text.index(marker)
        region = text[start:]
        for m in _MOVER_CITED_LINE.finditer(region):
            key = (_mover_citation_key(m.group("path")), int(m.group("line")))
            found.setdefault(key, set()).add(citing)
        for m in _MOVER_SELF_LINE.finditer(region):
            found.setdefault((citing, int(m.group("line"))), set()).add(citing)
    return found


def _mover_table(rows=_MOVER_RULING_CITATIONS) -> dict:
    """The claim rows as a lookup, so a control can hand in a re-lined copy."""
    return {(rel, line): (what, claim) for rel, line, what, claim in rows}


def _mover_citation_problems(found: dict[tuple[str, int], set[str]],
                             table=None) -> list[str]:
    """Every reason the citations in `found` do not land on the claims `table` names.

    Four kinds, because each is a different mistake a later round makes: an ungraded
    citation (a new one, no claim row), a dead table row (a re-point that updated the
    comment and not the table), a line that no longer holds the claim (the drift this rail
    exists for), and a target that is not a file at all.
    """
    problems: list[str] = []
    table = _mover_table() if table is None else table
    for (rel, line), citers in sorted(found.items()):
        row = table.get((rel, line))
        if row is None:
            problems.append(f"{', '.join(sorted(citers))} cites {rel}:{line}, which has no "
                            "claim row here, so this rail does not grade it")
            continue
        what, claim = row
        target = _mover_citation_target(rel)
        if target is None:
            problems.append(f"{rel}:{line} ({what}) is cited but is not a file under the "
                            "checkout or the vault")
            continue
        lines = target.read_text(encoding="utf-8").splitlines()
        if line > len(lines):
            problems.append(f"{rel}:{line} ({what}) is past the target's {len(lines)} lines")
        elif not claim.search(lines[line - 1]):
            problems.append(
                f"{rel}:{line} does not hold {what} — it reads "
                f"{lines[line - 1].strip()[:120]!r}")
    for (rel, line), (what, _claim) in table.items():
        if (rel, line) not in found:
            problems.append(f"the table still names {rel}:{line} ({what}) but no comment in "
                            "the mover regions cites it")
    return problems


def test_the_citations_in_the_mover_ruling_comments_land_on_the_claims_they_name():
    """#4158 clause 5: the four citations the mover blocks make resolve where they say.

    The measured drift this replaces: `protected_paths.py` cited `backlog.py:1397` for a
    constant at :1426, `vault_round.py:1735` for a refusal at :1934, its own `:264` for a
    header at :300, and `backlog/3686-…md:139` for a criticism at :169 — four dead
    pointers, all of them inside the sentences that carry a settled ruling, and none of
    them graded, because every anchor rail above reads `architecture/*.md`. Read here:
    both files' mover regions, every citation they make, each against the text its line
    has to carry, plus a claim row for anything new and a live row for anything re-pointed
    away. Asserted as a report rather than four hand-written `assert`s so an added
    citation cannot join the ungraded set quietly.
    """
    found = _mover_comment_citations()
    assert len(found) >= 4, (
        f"the mover regions yielded {len(found)} line citations "
        f"({sorted(found)}), fewer than the four #4158 measured, so an extractor that "
        "found nothing would let every claim assertion below pass vacuously")
    problems = _mover_citation_problems(found)
    assert not problems, "the mover ruling's comments carry dead citations:\n  " + \
        "\n  ".join(problems)


#: The four citations as they shipped at #4158's base, each landing somewhere other than
#: the claim it names. Data for the control below, never a live claim.
_DRIFTED_MOVER_CITATIONS: tuple[tuple[str, int, str], ...] = (
    ("app/harness/protected_paths.py", 264, "the cite-by-line-number header, at :300"),
    ("scripts/automod/backlog.py", 1397, "WITNESS_ARTIFACT_DIR, at :1426"),
    ("scripts/automod/vault_round.py", 1735, "the vault-relative refusal, at :1934"),
    ("backlog/3686-commit-the-gate-to-land-lag-witness-bytes-for-3541.md", 139,
     "the vault_write-content criticism, at :169"),
)


def test_the_mover_citation_rail_is_shown_reading_the_drift_it_bans():
    """The control clause 5 owes: seed the base's four drifted citations, and reddens.

    A report function that returned [] for everything would satisfy the live node forever.
    So each shipped spelling is fed back in as though the table still pinned it there, and
    the DRIFT arm has to fire — the target's line, the claim it missed, named in the
    problem. That is the exact state the four citations were in: on disk, in range,
    plausible, and pointing at the wrong sentence. Then the other two arms: a citation with
    no claim row, and a target that is not a file. Seeded from what #4158 measured rather
    than invented, so the rail is graded against the failure it was written for.
    """
    by_rel = {rel: (what, claim) for rel, _line, what, claim in _MOVER_RULING_CITATIONS}
    assert len(by_rel) == len(_MOVER_RULING_CITATIONS), \
        "two claim rows name the same target file, so the control below would seed one at random"
    for rel, line, where in _DRIFTED_MOVER_CITATIONS:
        what, claim = by_rel[rel]
        seeded = {(rel, line): {"app/harness/protected_paths.py"}}
        problems = _mover_citation_problems(seeded, table={(rel, line): (what, claim)})
        drift = [p for p in problems if "does not hold" in p]
        assert len(drift) == 1, (
            f"seeding the shipped citation {rel}:{line} ({where}) produced {problems}, "
            "so the drift arm would not have caught what #4158 measured")
    ungraded = _mover_comment_citations()
    ungraded[("tests/test_architecture_coverage_doc_claims.py", 999999)] = {"x"}
    assert any("no claim row" in p for p in _mover_citation_problems(ungraded)), \
        "a citation with no claim row slipped through ungraded"
    ghost = ("scripts/automod/no_such_rail.py", 12)
    missing = {ghost: {"x"}}
    assert any("not a file" in p for p in
               _mover_citation_problems(missing,
                                        table={ghost: ("a file this round deleted",
                                                       re.compile("."))})), \
        "a citation to a file that does not exist was reported as resolved"


# --------------------------------------------------------------------------- #
# The knob, measured on against off (#4150)
# --------------------------------------------------------------------------- #

#: How the page titles the block that carries the on-versus-off pair, and the two closed
#: windows it publishes there. Each figure below is the answer of
#: `usage_store.reprefill_attribution(since=…, until=…)` over the bounds named beside it;
#: `tests/test_remeasured_pairing_extract.py` re-derives every one of them from the vault
#: projection the block cites. The literals live here because this file grades the PAGE:
#: a page whose figures are checked only against a live store cannot be graded where no
#: store exists, and a page that states a figure no test holds is the shape #3576 was
#: filed on.
KNOB_BLOCK_HEADING = "The knob, measured on against off"
FLIP_WINDOW = ("2026-10-31T14:44:26", "2026-11-07T14:44:26")
FLIP_CONTROL_WINDOW = ("2026-10-24T14:44:26", "2026-10-31T14:44:26")

#: What the block publishes, keyed by the thing each figure is. A value that is a tuple
#: names two bounds rather than one number.
KNOB_BLOCK_PUBLISHED: dict[str, "tuple[str, ...] | str"] = {
    "the flip window's bounds, in naive UTC": (f"`{FLIP_WINDOW[0]}`",
                                               f"`{FLIP_WINDOW[1]}`"),
    "the flip window's rows": "2,788 rows",
    "the flip window's named total": "named total 120,092,175",
    "the knob_on regime count": "knob_on 2,271",
    "the applied-regime count": "knob_on_and_applied 217",
    "the knob_off regime count": "knob_off 517",
    "the knob-on microcompact bucket": "n=7 Σ=0 — a **0.0%**",
    "the control's bounds, in naive UTC": (f"`{FLIP_CONTROL_WINDOW[0]}`",
                                           f"`{FLIP_CONTROL_WINDOW[1]}`"),
    "the control's rows": "2,876 rows",
    "the control's microcompact bucket": "n=118 Σ=43,496,493 — a **55.3%**",
    "the flip window's other bucket": "`turn_start:other` n=211 Σ=64,825,999 (54.0%)",
    "the re-derive command": "reprefill_attribution(since=…, until=…)",
}

#: The two vault artifacts the block cites, and the module that replays them. Spelled as
#: code spans carrying the vault prefix, which is the only spelling that resolves the same
#: way on every machine.
FLIP_EXTRACT_CITATION = ("`~/obsidian/backlog/data/2026-11-07.4150-lloyd-data-usage"
                         ".jsonl`")
FLIP_MARKER_CITATION = ("`~/obsidian/backlog/data/2026-11-07.4150-lloyd-data-usage"
                        "-witness.md`")


def _knob_block() -> str:
    """The `### The knob, measured on against off` block, bounded at the next heading.

    Cut from the same slice `_section` gives every other node here, so a block moved out
    of §What a rewrite costs fails these nodes rather than being read somewhere else.
    """
    sec = _section(_text("context-window.md"), REWRITE_COST_HEADING)
    m = re.search(rf"^### {re.escape(KNOB_BLOCK_HEADING)}.*?$(.*?)(?=^### |^## |\Z)",
                  sec, re.MULTILINE | re.DOTALL)
    assert m, (f"§{REWRITE_COST_HEADING} has no '### {KNOB_BLOCK_HEADING}' block, so the "
                "on-versus-off pair this page publishes has moved or gone, and the "
                "figures pinned below are read by nobody")
    return m.group(1)


def test_the_knob_block_publishes_the_measured_pair_with_its_own_bounds():
    """Clause 1: the flip window and its control are on the page, each with both bounds
    quoted in naive-UTC spelling, and the block names the call that re-derives them.

    The loop reads the literals off the page and a seeded tamper after it proves the loop
    is reading rather than reciting: moving one digit of the flip window's row count has
    to drop exactly one figure from the set, the failure #4150 was filed on was a page
    labelling a flagship figure with a regime that no longer shipped, and a page can only
    be trusted with a window it states.
    """
    flat = _flat(_knob_block())
    for what, figures in KNOB_BLOCK_PUBLISHED.items():
        wanted = (figures,) if isinstance(figures, str) else figures
        for figure in wanted:
            assert _flat(figure) in flat, (
                f"the block no longer states {what} as {figure!r}; a published figure "
                "without its window is the shape #3576 retired, and one without its "
                "bounds cannot be re-derived at all")
    # Every occurrence, not the first: the block states the row count twice (its
    # bullet, and the sentence showing the six buckets sum to it), and tampering one
    # of two identical mentions would leave the figure present and the loop vacuous.
    tampered = flat.replace("2,788 rows", "2,799 rows")
    assert tampered != flat, "the seeded row-count tamper did not take"
    missing = [what for what, figures in KNOB_BLOCK_PUBLISHED.items()
               for figure in ((figures,) if isinstance(figures, str) else figures)
               if _flat(figure) not in tampered]
    assert missing == ["the flip window's rows"], (
        f"tampering one figure moved {missing} — the loop above is not comparing the "
        "page's digits to these constants")
    # The two windows are equal-length and adjacent, which is what makes the pair a pair;
    # a reader must be able to see that from the bounds alone.
    from datetime import datetime
    fmt = "%Y-%m-%dT%H:%M:%S"
    assert datetime.strptime(FLIP_WINDOW[0], fmt) - datetime.strptime(
        FLIP_CONTROL_WINDOW[0], fmt) == datetime.strptime(FLIP_WINDOW[1], fmt) - \
        datetime.strptime(FLIP_CONTROL_WINDOW[1], fmt), (
        "the two windows named here are no longer the same length, so the 55.3% is not "
        "the control of the 0.0% and the pair is two unrelated weeks")
    assert FLIP_CONTROL_WINDOW[1] == FLIP_WINDOW[0], (
        "the control no longer ends where the flip window starts; a gap or an overlap "
        "between the two halves of the pair is a different comparison")


def test_the_knob_block_states_the_bucket_rule_as_measured_and_not_as_a_saving():
    """Clause 2: the caveat is a measurement, and the block never claims a saving.

    The pair's headline is a fall from 55.3% to 0.0%, and the honest reading is narrower:
    `attribution_bucket` credits a sidecar-applied row outside `turn_start:microcompact`,
    so the applied rows' tokens were counted in `turn_start:other` all along. That is not
    a warning to hedge with — it is a measured equality the block has to carry:
    `turn_start:other`'s Σ over the flip window is the `knob_on_and_applied` regime's Σ.
    And because it holds, no sentence here may read as proving the break cheaper; every
    occurrence of the word is checked to sit inside a denial.

    The equality is in Σ and NOT in the row counts — 211 rows against 217 — and the block
    has to carry the split that reconciles them, because `tests/test_remeasured_pairing_extract.py`
    measures it out of the committed projection: 211 of the applied rows sit in
    `turn_start:other` (every row that bucket holds), the other 6 in `turn_start:microcompact`
    with zero re-prefill tokens between them. A block that wrote the two sets as identical
    would print 211 = 217, and a reader who checked the arithmetic would be right to stop
    trusting the 60.6% beside it.
    """
    flat = _flat(_knob_block())
    for phrase in ("n=211 with Σ=64,825,999",
                   "a 54.0% share",
                   "is equal to the `knob_on_and_applied` regime's Σ",
                   "credits a sidecar-applied row outside `turn_start:microcompact`",
                   "lower bound"):
        assert _flat(phrase) in flat, (
            f"the block no longer states {phrase!r}. Without it the fall from 55.3% to "
            "0.0% reads as the sidecar's saving, and it is not one: the applied rows left "
            "the bucket, which is a lower bound, not a measurement")
    for phrase in ("The counts are not equal",
                   "of the 217 rows",
                   "211 are every row `turn_start:other` holds",
                   "the other 6 sit in `turn_start:microcompact`"):
        assert _flat(phrase) in flat, (
            f"the block no longer states {phrase!r}, which leaves 211 rows against the 217 "
            "applied rows as a contradiction a reader cannot resolve from the page")
    for overclaim in ("are exactly the rows", "exactly the rows this bucket rule put"):
        assert _flat(overclaim) not in flat, (
            f"the block is back to writing the applied rows and the `turn_start:other` rows "
            f"as one set ({overclaim!r}). They are not one set: 6 of the 217 sit in "
            "`turn_start:microcompact`, and their zero tokens are exactly why the two Σ's "
            "agree")
    cheaper = [s for s in re.split(r"(?<=[.!?])\s+", flat) if "cheaper" in s]
    assert cheaper, (
        "the block stopped mentioning the cheaper-reading at all, so the denial below is "
        "grading an absence no sentence ever asserted")
    for sentence in cheaper:
        assert "not" in sentence, (
            f"the block asserts a saving: {sentence!r}. The bucket rule cannot support "
            "one, and this node exists because 0.0% against 55.3% is exactly the pair a "
            "reader would otherwise read as proof")


def test_the_regime_label_blames_its_window_and_not_the_shipped_default():
    """Clause 3: the false present-tense cause is gone, and the count the label carries
    is still there for the node that re-derives it.

    `RunOptions.microcompact_reduction_sidecar` defaults True, so "the knob's shipped
    default is off" is false in the present tense while the sentence sat there in the
    present tense — #3641's own review rung booked that defect and nobody fixed it. The
    true cause is the witness window's own close. The fixture below is the sentence as the
    page carried it, read by the same reader, because an absence assertion whose pattern
    could never have matched the page is a green light permanently fixed on.
    """
    sec = _flat(_section(_text("context-window.md"), REWRITE_COST_HEADING))

    def stale_cause(text: str) -> bool:
        return "the knob's shipped default is off" in text

    assert not stale_cause(sec), (
        "the section is back to attributing its zero knob-on rows to a default that "
        "ships on. The default is True; the cause is the window.")
    stale_sentence = ("over its 3,868 rows the number of knob-on rows is 0, because the "
                      "knob's shipped default is off.")
    assert stale_cause(stale_sentence), (
        "the reader cannot detect the sentence it was written to detect, so the absence "
        "above is vacuous")

    m = re.search(r"number of knob-on rows is (\d+)", sec)
    assert m, (
        "the count left the section, and `sidecar_regime`'s re-derivation of it — the "
        "node that replays the 2026-10-01 witness extract and compares — has nothing "
        "left to grade")
    sentence = next(s for s in re.split(r"(?<=[.!?])\s+", sec)
                    if "number of knob-on rows is" in s)
    assert "REPREFILL_WITNESS_UNTIL" in sentence and "2026-10-31" in sentence, (
        f"the sentence no longer names the window close as the cause: {sentence!r}")
    assert int(m.group(1)) == 0, (
        "the section's own count moved off zero, which means the window it prices is no "
        "longer the pre-flip one and every regime label beside it is about another week")


def test_the_knob_block_defers_to_no_item_and_points_at_the_bytes_it_re_derives_from():
    """Clause 4's other half: the published pair owns itself.

    A block that publishes a measurement must not also name an item as the thing still
    owing it — #3576 and #3641 are both closed, and "owed on #<closed>" is the rot
    `RETIRED_OWNERSHIP_CLAIMS` was written for. The retired spellings cover the two
    sentences #4150 deleted; this node covers the new block, where a fresh deferral would
    otherwise land beside figures that need none. What the block may do is name the
    projection its figures re-derive from and the module that replays it.
    """
    body = _flat(_knob_block())
    gaps = _ownership_claim_gaps(body)
    assert not gaps, f"the block defers its own publication: {gaps}"
    assert not re.search(r"#\d{3,4}", body), (
        f"the block cites an item as part of its claim: {re.findall(r'#\\d{3,4}', body)}. "
        "An item that closes takes the citation with it and leaves the block reading as "
        "though something is still owed")
    assert "owed" not in body, (
        "the block says something is owed about a measurement it has just published")
    for citation in (FLIP_EXTRACT_CITATION, FLIP_MARKER_CITATION,
                     "`tests/test_remeasured_pairing_extract.py`",
                     "`usage_store.replay_usage_extract`",
                     "`usage_store.sidecar_regime`"):
        assert _flat(citation) in body, (
            f"the block no longer names {citation}, so its figures have no route from the "
            "page to the bytes they came off")
    assert "live store" in body, (
        "the block no longer says where its figures are NOT checked from; a gate worktree "
        "has no usage database, and a reader who reaches for one gets an empty answer "
        "rather than a refutation")


# ── #4436: the two Bash screens, and what §1 and §4 are allowed to claim ──────

#: #4129 (`f83a8791`, 2026-11-15) armed `install_default_safety_hook` on the two
#: dispatch paths that had built a `HookRegistry` missing it, and that round
#: updated `architecture/guard-coverage.md` and added
#: `tests/test_safety_lane_parity.py` — but never touched this page, whose §1
#: bullet justified the aggregator's copy of the destructive-command check by
#: exactly those two paths lacking a hook. The retired premise has therefore
#: survived three later edits of the page. Every spelling below is one this page
#: or the item has actually published, hedged or not: a past-tense hedge is still
#: the sentence a skimming reader takes as today's state, which is the difference
#: between this bullet and `vault-protection.md`'s correctly-dated incident line.
RETIRED_FLOOR_CLAIMS = (
    "never installed the harness safety hook",  # the sentence #4436 was filed on
    "having no harness safety hook",            # this page's own 2026-11 hedge
    "no harness safety hook at all",
    "installs no safety hook",
    "no safety hook at all",
)

#: What the bullet says instead. The aggregator's copy was never justified by two
#: paths lacking a hook: a caller's registry is the caller's, and `call_tool`
#: answers for a script that built none at all.
FLOOR_HOLDER_PHRASE = "the one that holds whatever the caller's registry looks like"

#: The two paths #4129 armed, and the installer they gained. The bullet names them
#: and each is re-checked against the tree: a path the page credits with the floor
#: that has stopped calling the installer is the same drift, in the other
#: direction, and is exactly as wrong.
FLOOR_PATHS_ARMED_BY_4129 = ("app/autonomy.py", "workers/sources/_common.py")
FLOOR_INSTALLER = "install_default_safety_hook"

#: Who owns the guard-arm matrix. `tests/test_harness_doc_claims.py`'s
#: `_POINTER_ROWS` routes `guard_arm_matrix` to `guard-coverage.md`, so this page
#: may point at the derivation and must not run a second copy of it: a matrix
#: restated here is a matrix that goes stale on the next installer edit with
#: nothing in the tree left to re-derive it from.
GUARD_MATRIX_DOC = "architecture/guard-coverage.md"
GUARD_MATRIX_MODULE = "app/harness/guard_arm_matrix.py"
MATRIX_TABLE_HEADER = "| dispatch path |"

#: §4's harness step 3, and the guards that arrived beside the floor.
#: `install_turn_guards` is a harness hook with its own kill switch; the page
#: described the Inner Voice piece only as "the Inner Voice observer's pre-tool
#: hook when the session is observed", which is the shape from before the
#: deterministic senses moved out of the observer's `install_observer` closure.
TURN_GUARD_INSTALLER = "install_turn_guards"
TURN_GUARD_MODULE = "app/harness/turn_guards.py"
TURN_GUARD_KILL_SWITCH = "inner_voice.turn_guards.enabled"
TURN_GUARD_TEST = "tests/test_turn_guards.py"

#: Which `platform=` each dispatch path hands the installer, read off the call and
#: required of the page: that argument is what an operator greps for when a guard
#: intervenes on a scheduled turn and nobody can say whose turn it was.
TURN_GUARD_PLATFORMS = {"app/autonomy.py": "autonomy",
                        "workers/sources/_common.py": "worker"}

#: §4's aggregator step 2, and the one real difference between the two Bash
#: screens. `check_bash_command(..., at_dispatch=True)` skips every label in
#: `_HOOK_ONLY_LABELS`, so those labels have exactly one enforcement lane. The
#: page said only that the `sudo` rule "is skipped", which reads as a
#: false-positive workaround and hides the coverage difference underneath it.
HOOK_ONLY_SET = "_HOOK_ONLY_LABELS"
HOOK_LANE_PHRASE = "hook lane"
LANE_PARITY_TEST = "tests/test_safety_lane_parity.py"

#: Directories that hold a dispatch path. `app/harness/` is the installers' own
#: package and is excluded from every call-site scan below: its `def` lines, and
#: `install_default_safety_hook`'s own body arming the content gate, are
#: definitions rather than paths that arm anything.
_DISPATCH_SOURCE_DIRS = ("app", "agent_mcp", "workers")


def _plain(text: str) -> str:
    """`_flat`, with markdown emphasis removed. The page bolds half of what it
    says, and a needle that has to guess where each `**` falls fails on a
    re-emphasis rather than on a changed claim."""
    return _flat(text).replace("**", "")


@functools.lru_cache(maxsize=8)
def _installer_call_sites(installer: str) -> frozenset[str]:
    """Every dispatch source that *calls* `installer`, repo-relative.

    A call, not a mention: `from app.harness.safety import
    install_default_safety_hook` names the installer and arms nothing, so the
    pattern needs the open paren — and the lookbehind drops the installer's own
    `def` line wherever it is read. Cached because a node reaches it three times
    and the scan is the whole cost of the node.
    """
    call = re.compile(rf"(?<!def ){re.escape(installer)}\(")
    found: set[str] = set()
    for d in _DISPATCH_SOURCE_DIRS:
        for p in (ROOT / d).rglob("*.py"):
            rel = p.relative_to(ROOT).as_posix()
            if rel.startswith("app/harness/"):
                continue
            if call.search(p.read_text(encoding="utf-8", errors="replace")):
                found.add(rel)
    return frozenset(found)


def _split_gates_bullet() -> str:
    """§1's first bullet — the one that argues for splitting the gates."""
    text = _text("tools.md")
    start = text.find("- **The gates are split")
    assert start > 0, "§1 no longer carries the bullet that argues for the split"
    end = text.find("\n- ", start + 10)
    assert end > start, "§1's split-gates bullet runs to the next `##`, so the" \
                        " bullet boundary the reader follows is gone"
    return _plain(text[start:end])


def _step_between(start: str, end: str) -> str:
    """One numbered step of §4, sliced by its own opening markers, flattened."""
    text = _text("tools.md")
    i = text.find(start)
    assert i > 0, f"§4 no longer has a step opening {start!r}"
    j = text.find(end, i)
    assert j > i, f"the step opening {start!r} no longer runs to {end!r}"
    return _plain(text[i:j])


def _hook_step() -> str:
    """§4's harness step 3 — the PreToolUse hook list."""
    return _step_between("3. **PreToolUse hooks.**", "4. **Invoke.**")


def _dispatch_check_step() -> str:
    """§4's aggregator step 2 — the destructive-command check."""
    return _step_between("2. **The destructive-command check",
                         "3. **A state-changing call")


def _hook_only_labels() -> set[str]:
    """The labels the dispatch pass declines, read off the assignment itself."""
    src = (ROOT / "app/harness/safety.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == HOOK_ONLY_SET
                        for t in node.targets)):
            value = node.value
            if isinstance(value, ast.Call):
                value = value.args[0]
            return {e.value for e in value.elts}
    raise AssertionError(
        f"app/harness/safety.py no longer assigns {HOOK_ONLY_SET}, so the page's"
        " sentence about the skipped labels has no source to be true about")


def _turn_guard_platforms(rel: str) -> set[str]:
    """The `platform=` values `rel` hands `install_turn_guards`, from its calls."""
    src = (ROOT / rel).read_text(encoding="utf-8")
    return set(re.findall(
        r'install_turn_guards\([^)]*?platform="([a-z_]+)"', src, re.DOTALL))


def _matrix_guard_columns() -> set[str]:
    """The guards the derived matrix has a column for, from its own table."""
    src = (ROOT / GUARD_MATRIX_MODULE).read_text(encoding="utf-8")
    m = re.search(r"GUARD_INSTALLERS[^\n]*=\s*\{(.*?)\n\}", src, re.DOTALL)
    assert m, (f"{GUARD_MATRIX_MODULE} no longer declares GUARD_INSTALLERS as a"
               " literal, so nothing here can say which guards it covers")
    return set(re.findall(r'"([a-z_]+)":', m.group(1)))


def _split_gates_gaps(bullet: str, page: str) -> list[str]:
    """Every way §1's split-gates bullet can fail the claim it now makes.

    A predicate over text rather than asserts in the node, so the control below
    can drive it on the sentence that was wrong and not only accept the one that
    is right.
    """
    gaps = [f"states the retired premise: {claim!r}"
            for claim in RETIRED_FLOOR_CLAIMS if _plain(claim) in bullet]
    if _plain(FLOOR_HOLDER_PHRASE) not in bullet:
        gaps.append("no longer says what the aggregator's copy is — the screen "
                    f"{_plain(FLOOR_HOLDER_PHRASE)}")
    armed = _installer_call_sites(FLOOR_INSTALLER)
    for rel in FLOOR_PATHS_ARMED_BY_4129:
        if rel not in bullet:
            gaps.append(f"does not name {rel}, the path #4129 armed with the floor")
        elif rel not in armed:
            gaps.append(f"names {rel} as arming the floor, and that file no longer"
                        f" calls {FLOOR_INSTALLER}")
    if FLOOR_INSTALLER not in bullet:
        gaps.append(f"never names {FLOOR_INSTALLER}, so a reader has nothing to"
                    " grep for and has to take the claim on faith")
    if _plain(GUARD_MATRIX_DOC) not in bullet:
        gaps.append(f"does not point at {GUARD_MATRIX_DOC} for which path arms"
                    " which guard")
    if MATRIX_TABLE_HEADER in page:
        gaps.append(f"runs a guard-arm matrix of its own, which {GUARD_MATRIX_DOC}"
                    " derives and owns")
    gate_armers = (_installer_call_sites("install_outbound_content_gate")
                   | _installer_call_sites("install_policy_hook"))
    unbacked = sorted(gate_armers - armed)
    if unbacked:
        gaps.append(f"{unbacked} arm the payload or grant gate without the floor —"
                    " the state #4129 ended, which the bullet no longer allows")
    return gaps


def test_the_shape_section_stops_justifying_the_aggregator_floor_by_a_missing_hook():
    """source: architecture/tools.md §1, the first "two properties" bullet.
    claim: no current dispatch path is said to lack the harness safety hook; the
           aggregator's copy is the screen that holds whatever the caller's
           registry looks like; `app/autonomy.py` and
           `workers/sources/_common.py` are named as the paths #4129 armed; and
           the who-arms-what derivation is pointed at, not copied.
    verdict: #4129 retired the premise the bullet was built on, and the round
             that retired it edited the guard-coverage page and added the lane
             parity test without touching this one — so for three later edits the
             page's argument for its own backstop has been resting on a false
             statement about the tree.

    The tree half is what makes this more than a wording pin. `armed` is derived
    from the call sites, so a page that still credits a path which stopped
    calling the installer reddens here, and so does a path that arms the payload
    or grant gate while the floor goes unarmed — the invariant #4129 created,
    graded against the claim this bullet makes for it.
    """
    page = _text("tools.md")
    bullet = _split_gates_bullet()
    gaps = _split_gates_gaps(bullet, page)
    assert not gaps, gaps

    # Can this node fail? The bullet exactly as it read at this round's base —
    # the arch-review hedge that replaced the original sentence without retiring
    # its premise — through the same reader.
    stale = _plain(
        "- **The gates are split across two processes, on purpose.** What depends "
        "on the *turn* runs in the harness. What must hold *whoever calls* runs in "
        "`call_tool`, the one function every call passes through. This used to be "
        "justified by `autonomy.run_task` and `run_prompt_on_primary` having no "
        "harness safety hook at all; since #4129 every path installs it "
        "(`app/autonomy.py`, `workers/sources/_common.py`, and a `Task` child all "
        "call `install_default_safety_hook`). The aggregator's copy is therefore "
        "not the only floor on those paths — it is the one that holds **whatever** "
        "the caller's registry looks like.")
    assert _split_gates_gaps(stale, page) == [
        "states the retired premise: 'having no harness safety hook'",
        "states the retired premise: 'no harness safety hook at all'",
        f"does not point at {GUARD_MATRIX_DOC} for which path arms which guard"], (
        _split_gates_gaps(stale, page))


def _turn_guard_gaps(step: str) -> list[str]:
    """Every way §4's hook list can fail to account for the turn guards."""
    gaps = []
    if TURN_GUARD_INSTALLER not in step:
        gaps.append(f"never names {TURN_GUARD_INSTALLER}: the Inner Voice piece is "
                    "still described only as the observer's pre-tool hook, which is "
                    "the shape from before the deterministic senses moved out of it")
    if _plain(TURN_GUARD_MODULE) not in step:
        gaps.append(f"does not cite {TURN_GUARD_MODULE}, where the installer is")
    if TURN_GUARD_KILL_SWITCH not in step:
        gaps.append(f"does not name the kill switch {TURN_GUARD_KILL_SWITCH}, the "
                    "one thing an operator can pull when a guard misfires")
    for rel, platform in sorted(TURN_GUARD_PLATFORMS.items()):
        if rel not in step:
            gaps.append(f"does not say the guards are armed on {rel}")
        elif f'platform="{platform}"' not in step:
            gaps.append(f"arms the guards on {rel} without naming "
                        f'platform="{platform}", which is what that call passes')
        elif platform not in _turn_guard_platforms(rel):
            gaps.append(f"{rel} no longer hands install_turn_guards "
                        f'platform="{platform}"')
    if _plain(TURN_GUARD_TEST) not in step:
        gaps.append(f"does not name {TURN_GUARD_TEST} as what pins the guards")
    if "guard_arm_matrix" in step and "turn_guards" not in _matrix_guard_columns():
        gaps.append("cites the guard-arm matrix beside the turn guards, and the "
                    f"matrix has no such column — it covers "
                    f"{sorted(_matrix_guard_columns())}")
    return gaps


def test_the_harness_hook_list_names_the_turn_guards_alongside_the_floor():
    """source: architecture/tools.md §4, the harness's step 3.
    claim: the PreToolUse list names `install_turn_guards`
           (`app/harness/turn_guards.py`, kill switch
           `inner_voice.turn_guards.enabled`) as armed on the autonomy and worker
           paths with the platform each call passes, beside the grant gate and
           the observer sentences, and names `tests/test_turn_guards.py`.
    verdict: the guards are harness hooks now and run on every unattended turn;
             the page still documents only the observer, so an operator reading
             §4 to find why a scheduled turn was steered finds no hook that could
             have done it — and no switch to turn it off.

    The matrix clause is here because the obvious citation is the wrong one: the
    derived guard-arm matrix answers "which guards can this path arm" for four
    guards and `turn_guards` is not among them, so pointing at it for the fifth
    would read as coverage while checking nothing. The check is conditional on
    the matrix's own column list, which is why it can be satisfied by *adding* a
    column rather than only by deleting the citation.
    """
    step = _hook_step()
    gaps = _turn_guard_gaps(step)
    assert not gaps, gaps

    # The step's Inner Voice sentence exactly as published at this round's base.
    stale = _plain(
        "3. **PreToolUse hooks.** The chat path installs "
        "`install_default_safety_hook`, which carries four Bash checks. It "
        "installs the #534 grant gate for background platforms, the Inner Voice "
        "observer's pre-tool hook when the session is observed, and skill "
        "dispatch. A denial becomes a tool result the model reads.")
    assert _turn_guard_gaps(stale) == [
        f"never names {TURN_GUARD_INSTALLER}: the Inner Voice piece is still "
        "described only as the observer's pre-tool hook, which is the shape from "
        "before the deterministic senses moved out of it",
        f"does not cite {TURN_GUARD_MODULE}, where the installer is",
        f"does not name the kill switch {TURN_GUARD_KILL_SWITCH}, the one thing an "
        "operator can pull when a guard misfires",
        "does not say the guards are armed on app/autonomy.py",
        "does not say the guards are armed on workers/sources/_common.py",
        f"does not name {TURN_GUARD_TEST} as what pins the guards"], (
        _turn_guard_gaps(stale))

    # And the wrong instrument, through the same reader: a citation that sends a
    # reader to a table with no turn_guards column is a gap, not a citation.
    assert _turn_guard_gaps(
        _plain("see `app/harness/guard_arm_matrix.py` for which path arms it")) == [
        f"never names {TURN_GUARD_INSTALLER}: the Inner Voice piece is still "
        "described only as the observer's pre-tool hook, which is the shape from "
        "before the deterministic senses moved out of it",
        f"does not cite {TURN_GUARD_MODULE}, where the installer is",
        f"does not name the kill switch {TURN_GUARD_KILL_SWITCH}, the one thing an "
        "operator can pull when a guard misfires",
        "does not say the guards are armed on app/autonomy.py",
        "does not say the guards are armed on workers/sources/_common.py",
        f"does not name {TURN_GUARD_TEST} as what pins the guards",
        "cites the guard-arm matrix beside the turn guards, and the matrix has no "
        f"such column — it covers {sorted(_matrix_guard_columns())}"], (
        _turn_guard_gaps(_plain(
            "see `app/harness/guard_arm_matrix.py` for which path arms it")))


def _lane_gaps(step: str) -> list[str]:
    """Every way §4's aggregator step 2 can fail to state the lanes' difference."""
    gaps = []
    if HOOK_ONLY_SET not in step:
        gaps.append(f"does not name {HOOK_ONLY_SET}: the two screens are presented "
                    "as the same check run twice, which is false of the labels")
    if _plain(HOOK_LANE_PHRASE) not in step:
        gaps.append("does not say which lane is left refusing those labels")
    labels = _hook_only_labels()
    assert labels, f"{HOOK_ONLY_SET} is empty, so the sentence has nothing to grade"
    gaps.extend(f"does not name {label!r}, which only the hook lane refuses"
                for label in sorted(labels - _labels_named_by(step)))
    if _plain(LANE_PARITY_TEST) not in step:
        gaps.append(f"does not name {LANE_PARITY_TEST} as the parity pin, so the "
                    "reader has no way to check the lanes still agree")
    return gaps


def _labels_named_by(step: str) -> set[str]:
    """Which hard-deny labels the step text names, as backticked words."""
    return {m.group(1) for m in re.finditer(r"`([a-z0-9_ -]+)`", step)}


def test_the_dispatch_check_step_states_which_labels_only_the_hook_lane_refuses():
    """source: architecture/tools.md §4, the aggregator's step 2.
    claim: the dispatch pass and the hook pass are the same function over
           different label sets — `check_bash_command(..., at_dispatch=True)`
           skips every label in `_HOOK_ONLY_LABELS`, so only the hook lane
           refuses those — and `tests/test_safety_lane_parity.py` is what keeps
           the shapes' enforced labels equal.
    verdict: the page reduced the difference to "the `sudo` rule is skipped,
             because it matches the word inside grep text", which explains a
             false positive and hides the coverage hole under it: while a dispatch
             path carried no hook, that label was refused on a chat turn and ran
             on a scheduled one. An operator deciding whether an unattended turn
             can run such a command reads this paragraph for the answer.

    The label list comes out of `app/harness/safety.py`'s own assignment, so the
    page has to name every label the dispatch pass declines; adding one to the
    frozenset reddens this node until the paragraph says it too, which is the
    same trap #4129 closed, moved from the code to the doc.
    """
    step = _dispatch_check_step()
    gaps = _lane_gaps(step)
    assert not gaps, gaps

    # Step 2 exactly as published at this round's base, through the same reader.
    stale = _plain(
        "2. **The destructive-command check, for every session.** The same "
        "`check_bash_command` the harness hook runs, with `at_dispatch=True`: this "
        "is where the command actually executes. At dispatch the regex table's "
        "`sudo` rule is skipped, because it matches the word inside grep text.")
    assert _lane_gaps(stale) == [
        f"does not name {HOOK_ONLY_SET}: the two screens are presented as the same "
        "check run twice, which is false of the labels",
        "does not say which lane is left refusing those labels",
        f"does not name {LANE_PARITY_TEST} as the parity pin, so the reader has no "
        "way to check the lanes still agree"], _lane_gaps(stale)

    # And the label half can fail on its own: drop the only label the set holds
    # and the paragraph stops telling an operator what the dispatch pass lets by.
    assert "does not name 'sudo', which only the hook lane refuses" in _lane_gaps(
        _plain("2. **The destructive-command check.** The dispatch pass skips "
               "`_HOOK_ONLY_LABELS`, so only the hook lane refuses them. See "
               "`tests/test_safety_lane_parity.py`.")), _lane_gaps(
        _plain("2. **The destructive-command check.** The dispatch pass skips "
               "`_HOOK_ONLY_LABELS`, so only the hook lane refuses them. See "
               "`tests/test_safety_lane_parity.py`."))


# ── #4332: the guard's line-cited anchors survive a comment-only re-word ────────────
#
# `app/harness/protected_paths.py` is cited by line number from documents a code round
# cannot edit, and #4332 strips a stale tally of those citers out of three of its comments.
# Stripping prose is only safe if it is net-zero, and "net-zero" is only worth asserting
# where a citer actually reads. Two anchors are graded by something other than this node:
# the claim row in `_MOVER_RULING_CITATIONS` reads physical line 300, and a vault review
# note reads line 222, where `PROTECTED_SHELL_RO_ROOTS` is defined. Both are read here at
# their absolute line, which is the same measurement their citers make — so the re-word
# cannot pass by moving the sentence it kept and leaving the citation pointing elsewhere.

#: The three placement blocks #4332 re-worded, sliced by the marker sentences it kept. The
#: twin of `PLACEMENT_BLOCKS` in `tests/test_bash_write_guard.py`, duplicated rather than
#: imported because these two rails stay independent files on purpose: one reads the
#: guard's wording, this one reads its lines. A re-section of the guard reddens both, which
#: is the point of pinning the same boundaries twice.
_PLACEMENT_REGIONS: tuple[tuple[str, str, str], ...] = (
    ("the read deny-set's header",
     "# alone. Its header sits below line 264",
     "# The write deny-set above answers"),
    ("the #3701 fourth-policy header",
     "# This is the module's FOURTH policy",
     "# Why the vault tree cannot simply"),
    ("the #3737 witness header",
     "# Appended after `bash_vault_write_denial`",
     "# What follows is one sentence"),
)


def test_the_guard_s_line_cited_anchors_survive_the_count_being_stripped():
    """Clauses 3 and 4: the two cited lines hold their text, and the edit touched no code.

    Physical line 300 still carries the phrase the claim row matches, and physical line 222
    still defines `PROTECTED_SHELL_RO_ROOTS` — the two places anything outside this repo
    points at, one graded by the mover rail above and one read only by a vault note, which
    is why the second needs a node. Then the two halves of the re-word's own claim. The
    `:300` self-citation is re-scanned with the extractor the mover rail uses, so a
    re-word that quietly dropped it fails here rather than in the dead-row arm two lines
    away. And comment-only: every line inside the three re-worded blocks is a comment line,
    so no statement moved and no line count changed in the regions that were edited. The
    guard's enforced behaviour is `tests/test_bash_write_guard.py`'s to pin, not this node's.
    """
    src = (ROOT / "app/harness/protected_paths.py").read_text(encoding="utf-8")
    lines = src.splitlines()
    assert len(lines) > 1500, "the guard read truncated, so the anchors below are meaningless"
    assert lines[221].startswith("PROTECTED_SHELL_RO_ROOTS"), (
        f"line 222 now reads {lines[221][:60]!r}: a vault review note cites "
        "`protected_paths.py:222` for this definition, and #4332's re-word must not shift it")
    assert "cite this file by line number" in lines[299], (
        f"line 300 no longer carries the claim the mover rail's row reads "
        f"({lines[299][:70]!r}) — the re-word may drop a tally, not the sentence cited")
    cited = _mover_comment_citations()
    assert ("app/harness/protected_paths.py", 300) in cited, (
        "the #3701-header-to-EOF region no longer cites `:300`, so the rail's own claim row "
        "for that line has gone ungraded and dead")
    for label, start, end in _PLACEMENT_REGIONS:
        try:
            lo, hi = src.index(start), src.index(end)
        except ValueError as exc:
            raise AssertionError(
                f"{label}: the marker pair #4332 kept is gone ({start!r} .. {end!r})"
            ) from exc
        block = lines[src[:lo].count("\n"):src[:hi].count("\n")]
        code = [ln for ln in block if ln.strip() and not ln.lstrip().startswith("#")]
        assert not code, (
            f"{label} is no longer comment-only after the re-word: {code[:2]} — a round that "
            "re-words placement prose must not move a line of the guard's code")
        assert block, f"{label} sliced empty, so the assertion above was vacuous"


# ── #4394: the follow-up A/B sentence must not claim a flag the config got wrong ──

#: The block of `subliminal.md` that decides `prefetch.followup.focus_legs`, anchored on
#: the line that states the switch's shipped value. One block carries it, and the
#: uniqueness assert below is what keeps this node grading one decision rather than
#: whichever sentence happens to mention the arm.
_FOCUS_LEGS_ANCHOR = "followup.focus_legs: false"

#: What the page used to assert about the deciding command: that `config.yaml` names the
#: plural and the runner takes the singular. Both halves were true when written — #4394
#: fixed the two prose cites, `7ec93dd1` wrote this sentence — and both are false now, so
#: the page would be reporting a mismatch that no longer exists and pointing a reader at a
#: config line they cannot break. Listed as the two fragments that carry the claim, because
#: the sentence is long and one of its halves could survive a rewrite on its own.
_FOCUS_LEGS_FLAG_MISSTATEMENTS = (
    "is not the flag the runner takes",
    "names for it (`--arms`)",
)


def _focus_legs_ab_claim(text: str) -> str:
    """The one blank-line block of a doc stating what decides the follow-up arm.

    A block, not a `## ` section: the passage sits inside the Worker 2 bullet list, and
    grading the section would grade the bullets this node never chose. Exactly one block
    may carry the anchor — two would mean the extractor is grading a claim nobody decided
    to grade, which is #2606's reason for wanting one `Re-measured` paragraph.
    """
    units = [re.sub(r"\s+", " ", u).strip() for u in re.split(r"\n\s*\n", text)]
    hits = [u for u in units if _FOCUS_LEGS_ANCHOR in u]
    assert len(hits) == 1, (
        f"{len(hits)} blocks carry {_FOCUS_LEGS_ANCHOR!r}; the node below grades one, and "
        "an arm whose shipped value is stated twice in one page is a page whose reader "
        "cannot tell which one is current")
    return hits[0]


def _stale_flag_claims(claim: str) -> list[str]:
    """Which retired claims about the flag a block carries. Kept out of the node so the
    control in it can show the check fires on text, not on nothing — the same reason
    `_stale_read_claims` exists beside the prefetch read rule.
    """
    return [s for s in _FOCUS_LEGS_FLAG_MISSTATEMENTS if s in claim]


def test_the_subliminal_page_names_the_command_that_decides_the_followup_arm():
    """#4394 clause 5: the page's `focus_legs` bullet states the deciding command and
    stops reporting a mismatch that has been fixed.

    `7ec93dd1` landed this bullet saying the command `config.yaml` names for the A/B
    (`--arms`) is not the flag the runner takes (`--arm`). That was the true state of the
    tree when it was written and is the state #4394 removed: `config.yaml`'s
    `followup.focus_legs` block and `app/prefetch.py`'s OFF-ships comment now both print
    `--arm`, so the sentence had to go or the page would be documenting a broken command
    line nobody can now find. What stays is the part that is still a decision rather than
    a bug report: the command that decides, and #4296 as the item that owns the ruling.

    Graded the way this file's header asks. The extracted block is unique and non-empty;
    it still names the command, so the fix cannot be done by deleting the passage; the
    retired claims are checked by the same helper the control below feeds the OLD sentence
    to, so the ban and its witness are one code path.
    """
    claim = _focus_legs_ab_claim(_text("subliminal.md"))

    assert "eval/run_prefetch_followup_eval.py --arm raw,focus" in claim, (
        "the page no longer states the command that decides the follow-up arm, so the "
        "arm has no recorded way to be measured: " + claim[:220] + "…")
    assert "#4296" in claim, (
        "the bullet no longer points at the item that owns the A/B ruling, so a reader "
        "who runs the numbers has nowhere to put them")
    assert _stale_flag_claims(claim) == [], (
        f"the page re-published a retired claim about this flag: "
        f"{_stale_flag_claims(claim)}")

    old_sentence = (
        "It is off in config.yaml (followup.focus_legs: false) and its A/B is unrecorded "
        "as of 2026-11-20 — the decision sits with #4296, and the command the "
        "followup.focus_legs comment block in config.yaml names for it (`--arms`) is not "
        "the flag the runner takes (`--arm`, #4394)")
    assert _stale_flag_claims(old_sentence) == list(_FOCUS_LEGS_FLAG_MISSTATEMENTS), (
        "the banned fragments no longer match the sentence they were written to catch, so "
        "this node would pass over the very wording it exists to retire")


# ── #4259: the #3009 header cites its pins by node name, never by line ───────
#
# The comment above `_RETIRED_PARITY_CLAIMS` pointed at `tests/test_eval_scorer.py`
# by a line some 620 lines from the node that pins the parity field, and stated the
# flag's direction backwards. No rail here reads a `tests/*.py` comment, so the
# node below reads this file's own text: the block may carry no line number into
# either pinning file, every test node it names must be a `def test_` in the file
# named beside it, and the refuted direction may not come back.

_PARITY_PIN_FILES = ("test_eval_scorer.py", "test_eval_corpus_guard.py")
#: The wording the #3009 header used to carry; both pins assert the opposite.
_REFUTED_PARITY_DIRECTION = "flag reads True for the graph-expanded arm"


def _comment_block_3009(src: str) -> str:
    """The `#3009` header comment, `# ` prefixes stripped and whitespace flattened."""
    start = src.index("# ── #3009:")
    end = src.index("_RETIRED_PARITY_CLAIMS =", start)
    lines = [ln.strip() for ln in src[start:end].splitlines()]
    text = " ".join(ln[1:].strip() for ln in lines if ln.startswith("#"))
    return " ".join(text.split())


def _parity_pin_comment_problems(block: str) -> list[str]:
    """Everything wrong with the header comment's pointers, as readable findings."""
    problems: list[str] = []
    for name in _PARITY_PIN_FILES:
        if re.search(re.escape(name) + r":[0-9]", block):
            problems.append(f"a line-number pointer into {name}")
    pairs = re.findall(r"`(test_\w+)` in `(tests/\w+\.py)`", block)
    cited = set(re.findall(r"`(test_\w+)`", block))
    unpaired = cited - {node for node, _ in pairs}
    if unpaired:
        problems.append(f"node(s) cited without the file they live in: {sorted(unpaired)}")
    for node, rel in pairs:
        path = ROOT / rel
        defs = ({n.name for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                if path.is_file() else set())
        if node not in defs:
            problems.append(f"`{node}` is not a def in {rel}")
    named = {rel.rsplit("/", 1)[1] for _, rel in pairs}
    for name in _PARITY_PIN_FILES:
        if name not in named:
            problems.append(f"no pinning node named in {name}")
    if _REFUTED_PARITY_DIRECTION in block:
        problems.append("the refuted direction is back")
    if not ("`expand_graph_matches_production` reads False for the graph-expanded "
            "default arm and True only for a `--no-graph` run") in block:
        problems.append("the pins' direction (False by default, True only for "
                        "--no-graph) is not stated")
    return problems


def test_the_3009_header_cites_its_parity_pins_by_node_name():
    """#4259: the header comment points at both pins by `def test_` name, resolves
    each in the named file's AST, and states the flag the way the pins assert it."""
    block = _comment_block_3009(Path(__file__).read_text(encoding="utf-8"))
    assert "_RETIRED_PARITY_CLAIMS" not in block and block, block[:300]
    assert _parity_pin_comment_problems(block) == [], block
    # Can it fail? Each mutation is the defect #4259 was filed for, or its sibling.
    stale = block.replace("`tests/test_eval_scorer.py`",
                          "`tests/test_eval_scorer.py:" + "774`")
    assert _parity_pin_comment_problems(stale), "a re-added line number passed"
    ghost = block.replace("test_a_default_run_records_production_config",
                          "test_a_node_that_does_not_exist")
    assert _parity_pin_comment_problems(ghost), "a node absent from its file passed"
    backwards = block + " so the " + _REFUTED_PARITY_DIRECTION + " today."
    assert _parity_pin_comment_problems(backwards), "the refuted direction passed"


# --------------------------------------------------------------------------- #
# tools.md §2 "Routes on :8500" against the aggregator's mounted routes (#4435)
# --------------------------------------------------------------------------- #

#: The Starlette routes the aggregator mounts beside the MCP transport.
_MCP_MAIN = ROOT / "agent_mcp" / "main.py"
_ROUTES_HEADING = "### Routes on :8500"
_ROUTE_ROW = re.compile(r"^\|\s*`(?:GET|POST|PUT|PATCH|DELETE)\s+(/[^`\s]*)`\s*\|",
                        re.MULTILINE)


def mounted_aggregator_routes(src: str) -> set[str]:
    """`Route("…")` paths inside `custom_starlette_routes=[ … ]`, plus `/mcp`.

    `/mcp` is the SDK's own transport mount, never a `Route(...)` in that list, so it
    is added by name — the table's first row is it.
    """
    m = re.search(r"custom_starlette_routes=\[(.*?)^\s*\],", src, re.DOTALL | re.MULTILINE)
    assert m, "no `custom_starlette_routes=[ … ]` block in agent_mcp/main.py"
    return set(re.findall(r'Route\(\s*"([^"]+)"', m.group(1))) | {"/mcp"}


def routes_table(text: str) -> str:
    """The `### Routes on :8500` subsection of tools.md, up to the next heading."""
    m = re.search(rf"^{re.escape(_ROUTES_HEADING)}$(.*?)(?=^#{{2,3}} |\Z)",
                  text, re.MULTILINE | re.DOTALL)
    assert m, f"no {_ROUTES_HEADING!r} subsection in architecture/tools.md"
    return m.group(1)


def documented_aggregator_routes(text: str) -> set[str]:
    return set(_ROUTE_ROW.findall(routes_table(text)))


def route_table_drift(doc: str, src: str) -> tuple[set[str], set[str]]:
    """(mounted but not in the table, in the table but not mounted)."""
    mounted, documented = mounted_aggregator_routes(src), documented_aggregator_routes(doc)
    return mounted - documented, documented - mounted


def test_the_routes_table_names_exactly_the_routes_the_aggregator_mounts():
    """#4435 clause 4: §2 presents itself as the enumeration of what :8500 serves, and it
    lost `POST /browser/input` the day the route was mounted. Set equality, both ways."""
    src, doc = _MCP_MAIN.read_text(encoding="utf-8"), _text("tools.md")
    mounted = mounted_aggregator_routes(src)
    assert len(mounted) > 1 and "/browser/input" in mounted, (
        f"the route extraction found {sorted(mounted)}; an extractor that matched "
        "nothing would pass on an empty diff")
    assert documented_aggregator_routes(doc), "the §2 table parsed as no rows"
    missing, extra = route_table_drift(doc, src)
    assert (missing, extra) == (set(), set()), (
        f"architecture/tools.md §2 drifted from agent_mcp/main.py: mounted but not "
        f"listed {sorted(missing)}, listed but not mounted {sorted(extra)}")


def test_the_routes_parity_check_fails_when_a_row_is_deleted():
    """#4435 clause 4, the planted defect: drop the `/browser/input` row from a copy of
    the page and the same helper the parity node uses reports exactly that route."""
    src, doc = _MCP_MAIN.read_text(encoding="utf-8"), _text("tools.md")
    rows = [l for l in doc.splitlines() if l.startswith("| `POST /browser/input` |")]
    assert len(rows) == 1, "the /browser/input row is not on the page exactly once"
    planted = doc.replace(rows[0] + "\n", "")
    assert route_table_drift(planted, src) == ({"/browser/input"}, set())
    planted_src = src.replace('Route("/loaded"', 'Route("/planted", x),\n        Route("/loaded"')
    assert route_table_drift(doc, planted_src) == ({"/planted"}, set())


def test_the_browser_input_row_says_what_it_serves_who_may_call_it_and_where_the_tradeoff_is():
    """#4435 clauses 1-3: the row names its reader and payload, states the credential as a
    fact (`/health` is the only open path), and points at the Mission Control section that
    already carries the route-not-a-tool / gate trade-off instead of restating it."""
    rows = [l for l in routes_table(_text("tools.md")).splitlines()
            if l.startswith("| `POST /browser/input` |")]
    assert len(rows) == 1
    serves = rows[0].split("|")[2]
    for need in ("Mission Control", "Browser tab", "pointer", "keyboard", "Playwright"):
        assert need in serves, f"the row's Serves cell no longer says {need!r}"
    assert "`X-Lloyd-Aggregator-Token`" in serves and "`/health`" in serves
    assert "OPEN_PATHS" in serves
    anchor = "Pointer and keyboard, and the password mask"
    assert f"`architecture/mission-control.md` §{anchor}" in serves
    assert re.search(rf"^### {re.escape(anchor)}\b", _text("mission-control.md"),
                     re.MULTILINE), "the section the row points at no longer exists"
    import agent_mcp.aggregator_auth as auth
    assert auth.OPEN_PATHS == frozenset({"/health"}), (
        "OPEN_PATHS moved; the row's 'only entry' claim needs re-checking")


# ── #4294: the egress posture names the read the arming ruling is taken from ──

def test_the_egress_posture_names_the_bash_inventory_beside_the_separate_decision(tmp_path):
    """source: architecture/guard-coverage.md §3, the `agent_mcp/egress.py` row.

    The row says arming `enforce` is a separate decision; #4294 requires it to name,
    right there, the reporter that decision is read from — and the facts the row
    quotes about that reporter (its script, its accessor, its 14-day gate and the
    words its insufficient gate prints) are re-derived here, so the sentence cannot
    outlive the code.
    """
    from agent_mcp import egress

    row = [ln for ln in _guard_coverage_lines() if ln.startswith("| `agent_mcp/egress.py` |")]
    assert len(row) == 1, row
    flat = " ".join(row[0].split())
    anchor = 'Arming `enforce` is a separate decision'
    reporter = "scripts/maintenance/egress_bash_inventory.py"
    assert anchor in flat, "the row no longer carries the separate-decision sentence"
    assert reporter in flat and "egress.bash_inventory()" in flat, (
        "the posture row does not name the reporter the arming ruling is taken from")
    gap = flat.index(reporter) - (flat.index(anchor) + len(anchor))
    assert 0 <= gap <= 80, (
        f"the reporter is named {gap} characters from the separate-decision sentence; "
        "it has to sit beside it, as the read that decision is taken from")
    assert (ROOT / reporter).is_file()
    assert "#4294" in flat

    assert egress.BASH_INVENTORY_REQUIRED_DAYS == 14
    assert "span 14 days" in flat
    line = egress.bash_inventory(db=tmp_path / "absent.db")["sufficiency"]["line"]
    for quoted in ("coverage INSUFFICIENT", "cannot be made from this inventory"):
        assert quoted in flat, f"the row no longer quotes {quoted!r}"
        assert quoted in line, f"the reporter no longer prints {quoted!r}: {line!r}"
