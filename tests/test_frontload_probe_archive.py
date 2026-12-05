"""#4884: the frontload probe's archived bytes, asked about where they are claimed.

`eval/measurements/desc-frontload-4375-2026-11-21.md` publishes a ~4.3 h cost bound
(78 queries x 4 arms = 312 arm-runs at 199.5 s / concurrency 4) and a ~0.9 h floor off the
faster arm's 42.5 s sample. Every one of those figures was read out of the runtime witness the
note's Provenance cost bullet names — `frontload-probe-4375-20261121-014037.json` under the
data root's `eval/baselines/` (the whole path is spliced below, see the last paragraph), sha256
`e2c87da2cd7ac4c88bffe027b1aa4d4493bd753688b0d3cbf900f86c1d240087`, `wc -l -c` = `195 10521` —
and until this round the note's Provenance section named ONLY that path. The
runtime tree is not a git tree, `eval/baselines/**` is ignored in the repo (`.gitignore:141`),
and the bytes sit outside every groundskeeper store — `scripts/groundskeeper/retention-sweep.py`
excludes `eval/baselines/` (store 17 is `eval/tool-quality/`) — so the exposure is not "a sweep
takes them this week", it is that they had **no history at all**: one copy, in a directory
nothing manages, of the bytes a published bound is computed from.

Nothing in the suite could see that. `tests/test_prefetch_cost_eval.py:936-941` says of its own
`PROBE_ARTIFACT` that it is "a string, never a read", and its sibling nodes check the note's
PROSE for the path, the sha and `195 10521` — which stayed true whether or not any copy of the
bytes existed anywhere. So this file asks the vault, the way #4118 asked it for the k-sweep doc
in `tests/test_ksweep_artifact_archive.py` (repo `b29c3520e` + vault `631713718`), whose shape
is copied deliberately down to the placement of the archived file.

One node per acceptance clause, plus the seams:

| clause | node |
|---|---|
| 1 the vault holds the artifact's bytes at the bare basename, tracked, re-deriving `195 10521` | `test_the_vault_holds_the_archived_probe_bytes` |
| 2 the node asks a vault the gate actually resolves, and is not deselected by it | `test_the_vault_question_is_asked_by_a_node_the_gate_runs` |
| 3 the note's cost bullet names the archived home beside the runtime home, keeping the sha and the size figure in that one dated, instrumented bullet | `test_the_cost_bullet_names_the_archived_home_beside_the_runtime_home` |
| 4 the note still refuses a repo copy, and its owed list no longer owes the vault copy | `test_the_note_refuses_a_repo_copy_and_owes_no_more_vault_copy` |
| 5 no `.json` and no `.gitignore` change reaches this repo, and no test or script opens the runtime path | `test_the_repo_tracks_no_copy_of_the_probe_bytes`, `test_no_test_or_script_opens_the_runtime_artifact` |

Why these nodes are NOT marked `live_vault`: `tests/test_ksweep_artifact_archive.py` gives the
reason for the same reason, and `tests/test_archived_skill_artifacts.py` gives it for that one.
A marked vault assertion is deselected by the gate's own `-m "not live_vault and not
fault_injection"` (`TESTS_MARK_EXPR`, `scripts/automod/gate.py:1034`), so it certifies nothing
and "nothing enforces it" is precisely the failure #4884 was filed on. Clause 2 is therefore
enforced as an assertion in this file, not as an absence. The coupling that buys is cheap
because these bytes are immutable history: one sha-pinned extract, written once, named by no
writer and edited by no nightly job. The vault root comes from `board_presence.vault_root()`
(`LLOYD_OBSIDIAN_VAULT`, else `~/obsidian`), consulted per call — never from `app.paths`, which
re-anchors to a round's worktree, where a `backlog/data/` path does not exist and a check built
on it would read nothing and pass.

Why the runtime path is SPLICED below rather than written out: the item's own check (5) greps
`tests/` and `scripts/` for the data root's prefix joined to this artifact's filename (the
pattern in `RUNTIME_NAMED` below), and a test that spelled that path to prove the note spells it
would itself be the first hit — so the string that node hunts must not occur in its own source,
which is why the assertion message prints it by pattern and not by quote. The pieces are individually
innocuous and concatenate at runtime; the two nodes below grep the corpus for the SPLICED
pattern, so the guard fires on prose that names the runtime home and stays silent on this file.
"""
from __future__ import annotations

import ast
import hashlib
import re
import subprocess
import textwrap
from pathlib import Path

import board_presence

ROOT = Path(__file__).resolve().parents[1]
NOTE = ROOT / "eval" / "measurements" / "desc-frontload-4375-2026-11-21.md"
GATE = ROOT / "scripts" / "automod" / "gate.py"

#: The probe run's own filename, as the note and `tests/test_prefetch_cost_eval.py:941` both
#: spell it. Kept in one constant because the archived copy goes to the bare basename the
#: witness route hands out for a free slot (`_witness_artifact`,
#: `scripts/automod/witness.py:172`), and a dated slot would let the next write re-derive the
#: note's figure to something else — the #3398 failure mode.
ARTIFACT = "frontload-probe-4375-20261121-014037.json"

#: The runtime home, spliced (see the module docstring). Nothing in this file opens it: the
#: bytes' truth here is the COMMITTED copy, and the hash below was taken from the runtime file
#: at triage, so equality with it IS the "a placement, not a re-derivation" clause.
RUNTIME_HOME = "/home/alansrobotlab/lloyd-data/eval/baselines/" + ARTIFACT

#: Where the copy lives, relative to the vault root — `WITNESS_ARTIFACT_DIR`
#: (`scripts/automod/backlog.py:1426`), the directory the `--witness-artifact` route writes
#: into and the route that landed these bytes, at the bare basename `_witness_artifact` hands
#: out for a free slot (`scripts/automod/witness.py:172`).
ARCHIVED_REL = f"backlog/data/{ARTIFACT}"

#: How the note is required to name that home: the reference form and the phrase that puts it
#: beside the runtime one, both taken from the #4118 precedent's shape
#: (`eval/measurements/context-rot-ksweep-2026-11-08.md:3`, "archived copy for history at …").
ARCHIVED_REF = f"~/obsidian/{ARCHIVED_REL}"
ARCHIVED_SHAPE = "archived copy for history at"

#: The artifact's own `sha256sum`, measured at #4884's triage on 2026-12-05 from the runtime
#: file, and its `wc -l -c` output — the figure the note publishes at its Provenance cost
#: bullet. A copy that re-serialised the JSON (one space, one key order, one reformatted
#: float) fails on the hash; one that was truncated or re-ended fails on the line count.
ARCHIVED_SHA = "e2c87da2cd7ac4c88bffe027b1aa4d4493bd753688b0d3cbf900f86c1d240087"
ARCHIVED_LINES = 195
ARCHIVED_BYTES = 10521
ARCHIVED_WC = f"{ARCHIVED_LINES} {ARCHIVED_BYTES}"

#: The sentence the note must keep saying, and the sentence #4884 discharges. Both are matched
#: on whitespace-normalised prose, because the note hard-wraps mid-sentence.
NO_REPO_COPY = ("No copy of this JSON is added to this repo by this note and none is owed here")
DISCHARGE = "DISCHARGED, 2026-12-05"

#: The owed bullet the note carried at :256 until this round struck it, verbatim. Asserted
#: against the pattern before the pattern's absence is trusted: an absence proved by an
#: instrument nobody watched fire is the guard wearing the bug's clothes
#: (`tests/test_ksweep_artifact_archive.py:98-105` strikes the same bargain).
RETIRED_OWED_BULLET = ("The vault witness copy of that JSON under `backlog/data/` and its own "
                       "`wc -l -c` figure.")
OWES_VAULT_COPY = re.compile(r"(vault witness copy|copy of that JSON under `backlog/data)", re.I)

#: What check (5) forbids anywhere under `tests/` or `scripts/`, spliced so this file's own
#: source cannot satisfy it.
RUNTIME_NAMED = re.compile("lloyd-data/eval/baselines/" + "frontload")

#: Provenance and Owed are the two sections of the note this file reads, split on their
#: headings so a promise cannot move between them and keep counting as kept.
PROV_HEADING = "## Provenance of every figure in this note"
OWED_HEADING = "## Owed after this note lands"


def _flat(text: str) -> str:
    """Single-spaced prose: the note hard-wraps at ~88 columns, and a clause about what a
    sentence SAYS must not depend on where the author broke the line."""
    return " ".join(text.split())


def _section(text: str, heading: str) -> str:
    """One `## ` section of the note, up to the next heading — so a figure or a promise that
    drifts out of its section stops being covered by the check that looks inside it."""
    assert heading in text, f"{NOTE.name} lost the section {heading!r}"
    return text.split(heading, 1)[1].split("\n## ", 1)[0]


def _provenance_bullets() -> list[str]:
    """The Provenance section as bullets — the same split
    `tests/test_prefetch_cost_eval.py:1041-1042` performs and the same figure-holder rule its
    `:1048-1055` applies, so a bullet that satisfies this file cannot dodge that one by
    changing shape."""
    return [b for b in _section(_note_text(), PROV_HEADING).split("\n- ") if b.strip()]


def _note_text() -> str:
    assert NOTE.exists(), (
        f"{NOTE.relative_to(ROOT)} is the published standing of #4375's ruled-not-spent run; "
        "its cost bound is what these bytes exist to keep re-derivable")
    return NOTE.read_text(encoding="utf-8")


def _git(args: list[str], cwd: Path = ROOT) -> subprocess.CompletedProcess:
    """A read-only git probe. Only `ls-files` and `check-ignore` are ever passed here: no
    staging, no commit, no config — the git plumbing that sank the previous round on the
    #4118 doc was `git add` running inside the gate's candidate tree.
    (`tests/test_architecture_coverage_doc_claims.py:1306` and
    `tests/test_agent_mcp_autonomy_tasks_gate.py:1085` are the house precedent.)"""
    return subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=False)


def _archived() -> Path:
    """The archived copy under the vault root the note points at, or a failure that names the
    path so a missing home reads as a broken promise and not as a stack trace."""
    p = board_presence.vault_root() / ARCHIVED_REL
    assert p.is_file(), (
        f"{p} is named as the archived home of {ARTIFACT} by "
        f"{NOTE.relative_to(ROOT)} and is not there — the note's cost bound is then "
        "re-derivable only from runtime bytes no test may open")
    return p


def corpus_hits(pattern: re.Pattern[str], root: Path) -> list[str]:
    """Every `<path>:<line>` under `root` whose text matches `pattern`.

    The item states check (5) as `git grep -n ... -- tests/ scripts/`; this is that corpus
    walked, for the two reasons `tests/test_ksweep_artifact_archive.py:210-235` gives: a walk
    needs no gitdir to be honest about what it saw, and it can be shown firing on a seeded
    line before its empty answer is trusted.
    """
    hits: list[str] = []
    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.is_symlink():
            continue
        try:
            body = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, ln in enumerate(body.splitlines(), 1):
            if pattern.search(ln):
                hits.append(f"{f}:{n}")
    return hits


# --------------------------------------------------------------------------- #
# Clause 1 — the bytes have a committed home
# --------------------------------------------------------------------------- #

def test_the_vault_holds_the_archived_probe_bytes():
    """Clause 1. The path is a promise about bytes; this is the check that the promise holds,
    in the vault rather than in the runtime directory the copy is meant to outlive.

    The size figure is RE-DERIVED here (`newlines`, `len(bytes)`, the same two quantities
    `wc -l -c` prints) rather than compared against a quoted string, so the note's published
    `195 10521` is shown to come out of the committed file and not merely to be asserted of it.
    """
    p = _archived()
    body = p.read_bytes()

    got = hashlib.sha256(body).hexdigest()
    assert got == ARCHIVED_SHA, (
        f"{p} holds {got}, not the runtime artifact's {ARCHIVED_SHA} — a re-serialised, "
        "re-wrapped or truncated copy is a SECOND artifact, and the note would then cite bytes "
        "its own figures were not computed from")

    lines, size = body.count(b"\n"), len(body)
    assert (lines, size) == (ARCHIVED_LINES, ARCHIVED_BYTES), (
        f"`wc -l -c < {p}` yields {lines} {size}, not the {ARCHIVED_WC} the note publishes — "
        "the figure is only re-derivable from committed bytes if the committed bytes are those")

    tracked = _git(["ls-files", "--error-unmatch", ARCHIVED_REL], board_presence.vault_root())
    assert tracked.returncode == 0, (
        f"{ARCHIVED_REL} is on the vault's disk but not tracked at HEAD, so it has the history "
        f"this item exists to give it: {tracked.stderr.strip()}")


# --------------------------------------------------------------------------- #
# Clause 2 — the question is asked where the gate can hear it
# --------------------------------------------------------------------------- #

def test_the_vault_question_is_asked_by_a_node_the_gate_runs():
    """Clause 2, as an assertion rather than an absence.

    Three ways this file's whole premise quietly dies, each refused here: the vault is resolved
    from `app.paths` (which inside a round re-anchors to the worktree, where `backlog/data/`
    does not exist, so the copy would be read from a tree that never held it); a
    `live_vault` / `skip` / `xfail` mark lands on a node here, which the gate's selection drops
    and every author afterwards reads as green; or `TESTS_MARK_EXPR` itself stops deselecting
    `live_vault`, which would mean the exemption this file deliberately waived was the thing
    holding its neighbours honest.
    """
    import inspect

    src = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imports = ({a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
               | {n.module for n in ast.walk(tree)
                  if isinstance(n, ast.ImportFrom) and n.module})
    assert "board_presence" in imports, (
        "this file stopped importing `board_presence`, so its vault path is no longer the one "
        f"the note's `~/obsidian` reference resolves to; imports are {sorted(imports)}")
    assert not any(m == "app.paths" or m.startswith("app.paths.") or m == "app.paths"
                   for m in imports), (
        "`app.paths` re-anchors to a round's worktree, where `backlog/data/` does not exist: a "
        "vault check built on it reads nothing and passes")
    assert "vault_root()" in src, "the vault root must be consulted per call, not imported once"

    mod = __import__(__name__)
    forbidden = {"skip", "skipif", "xfail", "live_vault", "fault_injection"}
    module_marks = {m.name for m in getattr(mod, "pytestmark", [])}
    assert not (module_marks & forbidden), (
        f"this module carries module-level {sorted(module_marks & forbidden)}: every node in it "
        "is being routed around, not fixed — and clause 2's point is that the gate RUNS it")
    nodes = [n for n in dir(mod) if n.startswith("test_") and callable(getattr(mod, n))]
    assert nodes, "this file has no test nodes to run"
    for name in nodes:
        fn = getattr(mod, name)
        marks = {m.name for m in getattr(fn, "pytestmark", [])}
        assert not (marks & forbidden), (
            f"{name} carries {sorted(marks & forbidden)}: a marked vault assertion is deselected "
            "by the gate and certifies nothing, which is the exact failure #4884 was filed on")
        # AST, not a substring hunt: the first draft of this very assertion looked for the text
        # `pytest.skip` in the function source and went red on the line that looked.
        fdef = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
        decs = [ast.unparse(d) for d in getattr(fdef, "decorator_list", [])]
        assert not any(re.search(r"(pytest\.|mark\.)(skip|skipif|xfail)\b", d) for d in decs), (
            f"{name} carries a skip/xfail decorator: {decs}")
        callees = {ast.unparse(n.func) for n in ast.walk(fdef) if isinstance(n, ast.Call)}
        assert not (callees & {"pytest.skip", "pytest.xfail", "pytest.fail"}), (
            f"{name} excuses itself from inside its own body via {sorted(callees)}")

    assert GATE.is_file(), f"{GATE} is gone, so the selection below is unreadable"
    expr = ""
    for node in ast.parse(GATE.read_text(encoding="utf-8")).body:
        if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "TESTS_MARK_EXPR" for t in node.targets)
                and isinstance(node.value, ast.Constant)):
            expr = node.value.value
    assert "not live_vault" in expr, (
        f"`TESTS_MARK_EXPR` is now {expr!r}: with `live_vault` no longer deselected, an "
        "unmarked node is no longer the difference between enforcement and a report, and this "
        "file's reason for being unmarked has to be re-argued rather than assumed")


# --------------------------------------------------------------------------- #
# Clause 3 — the note's cost bullet carries both homes
# --------------------------------------------------------------------------- #

def test_the_cost_bullet_names_the_archived_home_beside_the_runtime_home():
    """Clause 3. One bullet has to carry the runtime home, the sha256, the `wc -l -c` figure,
    the archived home and the date — because `test_every_figure_in_the_note_is_dated_and_names_
    its_instrument` grades a figure bullet by bullet, and a size figure parked in a bullet that
    names no path would let the bound be read as prose about prose.
    """
    required = (RUNTIME_HOME, ARCHIVED_SHA, f"`{ARCHIVED_WC}`", "`wc -l -c`", ARCHIVED_REF)
    holders = [b for b in _provenance_bullets()
               if all(tok in _flat(b) or tok in b for tok in required)]
    assert holders, (
        f"no Provenance bullet names all of {required} together: the cost inputs would then "
        "rest on a path with no committed copy, or a copy with no figures. Bullets read: "
        f"{[b[:90] for b in _provenance_bullets()]}")

    # `[\s`]+` because the note wraps and the reference is backticked; the #4118 precedent puts
    # the phrase and the path on opposite sides of exactly that seam.
    shape = re.compile(re.escape(ARCHIVED_SHAPE) + r"[\s`]+" + re.escape(ARCHIVED_REF))
    for b in holders:
        flat = _flat(b)
        assert shape.search(flat), (
            f"the archived home is not named in the `{ARCHIVED_SHAPE} …` shape beside the "
            f"runtime home, as the #4118 precedent names its two copies; the bullet reads: {flat}")
        assert "2026-11-" in flat, f"the bullet carries no measurement date: {flat[:160]}"
        assert "2026-12-" in flat, (
            "the bullet carries no date for the day the re-derivation from committed bytes ran, "
            f"so a later pass cannot tell whether the copy predates the figures: {flat[:160]}")
        named = set(re.findall(r"~/obsidian/(backlog/data/[^\s`;)]+\.json)", flat))
        assert named == {ARCHIVED_REL}, (
            f"the bullet names {sorted(named)} as its vault home, which must be exactly the "
            f"copy this file hashes ({ARCHIVED_REL}) — otherwise the prose and the bytes are "
            "two different claims")


# --------------------------------------------------------------------------- #
# Clause 4 — no repo copy, and the owed vault copy is discharged
# --------------------------------------------------------------------------- #

def test_the_note_refuses_a_repo_copy_and_owes_no_more_vault_copy():
    """Clause 4. Two halves, and the order matters: the instrument is shown firing on the
    retired text FIRST, then the owed section is shown clean, then the refusal of a repo copy
    and the affirmative discharge are shown PRESENT. A note that had merely deleted the owed
    line without recording the placement is the other way this rot is made.
    """
    assert OWES_VAULT_COPY.search(RETIRED_OWED_BULLET), (
        "the fixture no longer carries the wording this guard exists to catch, so the owed "
        "section's silence would prove nothing about any other promise")

    text = _note_text()
    owed = _section(text, OWED_HEADING)
    assert OWES_VAULT_COPY.search(owed) is None, (
        f"the owed section still owes the vault witness copy: {[ln for ln in owed.splitlines() if OWES_VAULT_COPY.search(ln)]}")
    assert RETIRED_OWED_BULLET not in _flat(text), (
        "the struck bullet survives verbatim somewhere in the note")

    flat = _flat(text)
    assert NO_REPO_COPY in flat, (
        "the note stopped stating that no copy of the JSON is added to THIS repo. It is still "
        "true after the vault placement: `eval/baselines/**` and `*.json` are ignored and "
        "`.gitignore` is a path no round may write (the #4204 ruling), so dropping the sentence "
        "would invite a later round to propose the ignored-path edit the gate refuses")
    assert DISCHARGE in _section(text, PROV_HEADING), (
        f"the Provenance section does not record the placement in the affirmative "
        f"({DISCHARGE!r} + the date), which is what stops a later owed-check pass re-filing "
        "the same copy")


# --------------------------------------------------------------------------- #
# Clause 5 — nothing reaches the repo, and nothing opens the runtime path
# --------------------------------------------------------------------------- #

def test_the_repo_tracks_no_copy_of_the_probe_bytes():
    """Clause 5's repo half. The artifact's bytes must have exactly one committed home, the
    vault's: a second copy committed here would be a file whose writer is a round that had no
    route to it, and whose readers would disagree with the note the moment one copy was
    corrected and the other was not. `eval/baselines/*` is ignored at `.gitignore:141`, but two
    shapes are un-ignored under it at :142 and :144 (`skill-ab-*.md`,
    `compaction-recall-*.json`), so "the pattern covers it" is not a fact about the filename —
    it is a fact about the ignore rules as they stand, which is why the node below asks git
    rather than trusting a glob.

    `.gitignore` itself is a path the gate denies to any round, so this node cannot read a diff
    it was never allowed to make; what it CAN observe is the consequence that has to survive —
    the ignore rule still fires. Delete that rule and this fails, which is the only honest form
    of "the diff does not touch `.gitignore`" available from inside a test.
    """
    probe_path = f"eval/baselines/{ARTIFACT}"

    tracked = _git(["ls-files", "--error-unmatch", probe_path])
    assert tracked.returncode != 0, (
        f"{probe_path} is tracked in THIS repo, so the artifact now has two committed copies "
        f"and the note cites whichever one rots slower: {tracked.stdout.strip()}")

    ignored = _git(["check-ignore", "-q", "--no-index", probe_path])
    assert ignored.returncode == 0, (
        f"`git check-ignore` no longer ignores {probe_path}: the rule that keeps a repo copy of "
        "these bytes out of the tree is gone, and with it the reason the note can say no repo "
        "copy is owed")

    same_bytes = []
    for rel in _git(["ls-files", "eval/"]).stdout.split("\n"):
        rel = rel.strip()
        if not rel or not rel.endswith(".json"):
            continue
        f = ROOT / rel
        try:
            if f.stat().st_size != ARCHIVED_BYTES:
                continue
        except OSError:
            continue
        if hashlib.sha256(f.read_bytes()).hexdigest() == ARCHIVED_SHA:
            same_bytes.append(rel)
    assert same_bytes == [], (
        f"these bytes are committed under a second name in this repo: {same_bytes}")


def test_no_test_or_script_opens_the_runtime_artifact(tmp_path):
    """Clause 5's access half, and the seam that matters: the runtime witness is a file in a
    data tree no test owns, so a suite that opened it would green whenever that directory
    happens to stand and red when it is moved — the #3989 ruling therefore keeps the path in
    prose only. This node keeps it that way, and proves the walker fires before believing it
    is empty.
    """
    seed = tmp_path / "seed.py"
    seed.write_text(f'RUNTIME = "{RUNTIME_NAMED.pattern}"\n', encoding="utf-8")
    assert corpus_hits(RUNTIME_NAMED, tmp_path) == [f"{seed}:1"], (
        "the corpus walker does not fire on the very string it is meant to catch, so its empty "
        "answer over tests/ and scripts/ would be an artifact of the walker, not a clean tree")

    for sub in ("tests", "scripts"):
        root = ROOT / sub
        assert root.is_dir(), f"{root} is not the corpus this check is about"
        hits = corpus_hits(RUNTIME_NAMED, root)
        assert hits == [], (
            f"`git grep -n '{RUNTIME_NAMED.pattern}' -- {sub}/` is not empty: {hits}. A node "
            "that opens the runtime witness couples the suite to a data directory no round "
            "controls; the committed vault copy is the file tests may read.")

    # This file's own source first, because it is the one file in that corpus that could have
    # failed quietly: the runtime home is spliced above, so check (5) can still be stated as a
    # grep over these two trees. Spell the path here and this is the node that goes red.
    own = [f"{Path(__file__).name}:{n}"
           for n, ln in enumerate(Path(__file__).read_text(encoding="utf-8").splitlines(), 1)
           if RUNTIME_NAMED.search(ln)]
    assert own == [], (
        f"this file spells the runtime path it exists to keep unspelled: {own}")
