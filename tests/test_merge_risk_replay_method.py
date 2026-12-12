"""#4933 clause 5 and the method the artifact depends on.

Two things are pinned here that a reader of the artifact cannot check from the pair
alone.

**The method.** The replay's whole claim is that it scored each round *against its own
snapshot*. That rests on the exact revision string: `refs/automod/rounds/<id>`. The bare
id is not a revision — `git diff` answers rc=128 — and `score()` converts rc=128 into
`unknown_score`, whose axes `band_of` bins into **`high`**. So a replay that got the
string wrong does not look broken: it reports every axis `high`, the OR-predictor fires
everywhere, and the table reads as a saturated signal. These nodes run the shipped
`score()` over a throwaway repo so that failure mode is a red test rather than a
plausible-looking artifact.

**Clause 5.** `architecture/automod.md` carries the measured-and-not-kept row for these
axes, and it names the number that decided it — the false-positive rate — plus
`complexity` as the saturated axis and step 4's green lane as not taken. The row's FPR
is compared against the rate recomputed from the published rows, so the prose cannot
drift from the measurement it cites.

No shipped code changes: `merge_risk.py`, `round.py` and `gate.py` stay as they are, and
the gate ladder's shape stays pinned by `tests/test_automod_gate.py`'s `_ladder_shape`
nodes (`-k _ladder_shape`).
"""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts" / "maintenance"))

from app.data_root import vault_root  # noqa: E402

import merge_risk_replay as MRR  # noqa: E402

BEHAVIOUR = {"tests", "review", "canary_boot", "canary_smoke"}
PREDICTOR = "blast high OR cx high"
AXES = ("blast_radius", "complexity", "damage")
HARNESS = ROOT / "scripts" / "maintenance" / "merge_risk_replay.py"

#: The four values `cmd_publish` interpolates, as the published
#: `2026-12-06.4933-merge-risk-replay.md` carries them: the UTC capture stamp, the
#: vault-relative artifact path, the held-tip count, and the replay's shard count.
PUBLISH_STAMP = "2026-12-06T21:34:08Z"
PUBLISH_ART = "backlog/data/2026-12-06.4933-merge-risk-replay.jsonl"
PUBLISH_TIPS_N = 1701
PUBLISH_SHARDS = 16


def _fm(block: str) -> dict:
    """`yaml.safe_load` over the region between the fences of `---<block>---`.

    That region is what a front-matter reader feeds a parser, and what #4941's own
    reproducing command feeds it. `safe_load` over the whole fenced string is a different
    question and a misleading one: in a YAML stream a closing `---` opens a second
    document, so a well-formed block raises `ComposerError: expected a single document in
    the stream`. A red here therefore means the block itself does not parse.
    """
    fenced = f"---\n{block}---\n"
    m = list(re.finditer(r"^---[ \t]*$", fenced, re.M))
    assert len(m) == 2, f"the rendered block must sit between two `---` fences: {block!r}"
    fm = yaml.safe_load(fenced[m[0].end():m[1].start()])
    assert isinstance(fm, dict), f"safe_load returned {type(fm).__name__}, not a mapping"
    return fm


def _mini_repo(tmp_path: Path) -> tuple[Path, str]:
    """A two-commit repo with the diff parked on a `refs/automod/rounds/*` ref.

    Same shape as the real population: a base commit, and one commit of changed Python
    reachable only through the round ref, so the replay's revision grammar is what is
    under test and not the size of the real tree.
    """
    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), *a], check=True,
                              capture_output=True, text=True)

    (tmp_path / "widget.py").write_text("def widget():\n    return 1\n", encoding="utf-8")
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD").stdout.strip()
    (tmp_path / "widget.py").write_text(
        "def widget():\n    return 2\n\ndef other():\n    return widget()\n",
        encoding="utf-8")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
        "-am", "round")
    git("update-ref", "refs/automod/rounds/SM_20260101_000000", "HEAD")
    return tmp_path, base


def _score(root: Path, base: str, head: str) -> dict:
    from scripts.automod import merge_risk as MR
    return MR.to_event(MR.score(root, base, head=head))


def test_the_full_ref_scores_and_the_bare_id_does_not(tmp_path):
    """The load-bearing string, run against the shipped scorer."""
    root, base = _mini_repo(tmp_path)
    good = _score(root, base, "refs/automod/rounds/SM_20260101_000000")
    bad = _score(root, base, "SM_20260101_000000")
    assert not [a for a in AXES if good["axes"][a] == "unknown"], (
        f"the full ref should measure axes, got {good['axes']} "
        f"(reasons {good['reasons']})")
    assert all(bad["axes"][a] == "unknown" for a in AXES), (
        "a bare round id measured something after all, so the rc=128 collapse this "
        "artifact's method warning rests on has changed — re-read score()")


def test_an_all_unknown_score_bands_every_axis_high():
    """Why a wrong revision reads as a signal: `band_of` puts UNKNOWN in the high bin.

    This is the shipped banding the artifact's falsification depends on — and the
    reason an axis whose value is `unknown` can never support a green lane: it lands in
    the same bin as a genuinely large blast radius.
    """
    from scripts.automod import merge_risk as MR
    assert MR.band_of(MR.UNKNOWN) == "high"
    ev = MR.to_event(MR.unknown_score("unit check"))
    assert all(ev["axes"][a] == "unknown" for a in AXES), ev["axes"]
    assert all(ev["bands"][a] == "high" for a in AXES), ev["bands"]


def test_the_front_matter_callable_renders_a_yaml_mapping_with_no_replay_behind_it():
    """#4941 clause 2: the block `publish` writes is callable, and a parser can read it.

    `cmd_publish` is unreachable from a test: it needs the shard rows in `$MR4933_OUT`,
    the merged ledger and a writable vault, which in practice means the 1,701-round replay.
    So the nine front-matter lines had never been looked at by a YAML parser before the
    artifact landed — which is exactly why an artifact that raises
    `ParserError: expected <block end>, but found '<scalar>'` at line 8 column 62 shipped
    green: the only reader in the suite, `test_merge_risk_replay_witness._front_matter`,
    splits lines on the first colon and strips quotes, and reads the bad line happily.

    `MRR.front_matter` is that block behind a callable taking the four values
    `cmd_publish` interpolates, so this node renders it and calls `yaml.safe_load` itself:
    no replay, no vault, no ledger, no subprocess.

    No `live_vault` mark, deliberately — the gate runs `-m "not live_vault"`, and a clause
    about the generator's own bytes can be graded by the gate or it is graded by nobody.
    """
    fm = _fm(MRR.front_matter(PUBLISH_STAMP, PUBLISH_ART, PUBLISH_TIPS_N, PUBLISH_SHARDS))
    assert len(fm) == 9, f"the published artifact's front matter has nine keys: {sorted(fm)}"
    # The four arguments land where `cmd_publish` put them.
    assert fm["timestamp"] == PUBLISH_STAMP, fm["timestamp"]
    assert fm["measured_at"] == PUBLISH_STAMP, fm["measured_at"]
    assert fm["artifact"] == PUBLISH_ART, fm["artifact"]
    assert f"{PUBLISH_TIPS_N:,} held tips" in fm["extracted_from"], fm["extracted_from"]
    assert fm["tool"] == "merge_risk_replay.py pop + replay x16 shards + publish", fm["tool"]
    # The constants are still constants.
    assert fm["type"] == "note" and fm["item"] == 4933 and fm["source_item"] == 4834, fm
    assert fm["producing_script"].startswith("scripts/maintenance/merge_risk_replay.py"), \
        fm["producing_script"]

    # Arguments are arguments, not decoration: a different publish must move all four
    # values and leave the fixed ones alone, or the callable is a constant with params.
    other = _fm(MRR.front_matter("2026-01-01T00:00:00Z",
                                 "backlog/data/2026-01-01.4933-merge-risk-replay.jsonl",
                                 12, 3))
    assert other["timestamp"] == other["measured_at"] == "2026-01-01T00:00:00Z", other
    assert other["artifact"] == "backlog/data/2026-01-01.4933-merge-risk-replay.jsonl", other
    assert "12 held tips" in other["extracted_from"], other["extracted_from"]
    assert other["tool"] == "merge_risk_replay.py pop + replay x3 shards + publish", other
    assert (other["type"], other["item"], other["source_item"]) == \
        (fm["type"], fm["item"], fm["source_item"]), other

    # And the instrument itself: the line the pre-#4941 generator wrote — a quoted scalar
    # followed by bare prose — is what a parser refuses. Without this arm the node above
    # could be green because `safe_load` was never actually asked to judge a trailing
    # scalar, which is the whole defect.
    bad = ("type: note\n"
           "producing_script: 'scripts/maintenance/merge_risk_replay.py' "
           "(the file's own source is embedded below, so the artifact re-derives "
           "without the repo)\n")
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(bad)


def _artifact_pair() -> tuple[list[dict], str]:
    data = vault_root() / "backlog" / "data"
    mds = sorted(data.glob("*.4933-merge-risk-replay.md"))
    if not mds:
        pytest.skip("no 4933 replay witness published in this vault root")
    md = mds[-1]
    rows = [json.loads(l) for l in md.with_suffix(".jsonl").read_text(encoding="utf-8")
            .splitlines() if l.strip()]
    return rows, md.read_text(encoding="utf-8")


@pytest.mark.live_vault
def test_the_architecture_page_records_the_measured_fpr_and_the_saturated_axis():
    """Clause 5: the measured-and-not-kept row, graded against the published rows."""
    rows, md_text = _artifact_pair()
    pos = [r for r in rows if r["refused_behaviour"]]
    neg = [r for r in rows if not r["refused_behaviour"]]
    flag = lambda r: (r["bands"]["blast_radius"] == "high"  # noqa: E731
                      or r["bands"]["complexity"] == "high")
    fpr = sum(map(flag, neg)) / len(neg)
    tpr = sum(map(flag, pos)) / len(pos)
    cx_high = sum(1 for r in rows if r["bands"]["complexity"] == "high")
    blast_high = sum(1 for r in rows if r["bands"]["blast_radius"] == "high")

    text = (ROOT / "architecture" / "automod.md").read_text(encoding="utf-8")
    row = next((l for l in text.splitlines()
                if "merge-risk" in l.lower() and l.strip().startswith("|")), None)
    assert row, ("architecture/automod.md carries no merge-risk table row: the "
                 "measured-and-not-kept record this item exists to write is missing")
    assert f"{fpr:.2f}" in row or f"{fpr:.3f}" in row, (
        f"the row does not name the measured FPR {fpr:.3f}: {row[:400]}")
    assert "complexity" in row and "saturat" in row.lower(), (
        f"the row must name complexity as the saturated axis: {row[:400]}")
    assert f"{cx_high:,}" in row or str(cx_high) in row, (
        f"the row must carry complexity's band count {cx_high:,} to make 'saturated' "
        f"checkable: {row[:400]}")
    assert cx_high > blast_high, (
        f"complexity ({cx_high}) is no longer the more saturated axis than blast "
        f"radius ({blast_high}) — the row and the artifact disagree with the rows")
    assert "green lane" in row.lower() and re.search(r"not taken|not shipped|NO-SHIP",
                                                     row, re.IGNORECASE), (
        f"the row must record that step 4's green lane is not taken: {row[:400]}")
    assert f"{tpr:.2f}" in row or f"{tpr:.3f}" in row, (
        f"the row omits the TPR {tpr:.3f} the FPR is only meaningful beside: {row[:400]}")
    assert "4933" in row and ".jsonl" in row, (
        f"the row must cite the artifact it measures: {row[:400]}")


@pytest.mark.live_vault
def test_the_published_md_carries_the_committed_harness_verbatim():
    """Clause 1's provenance half: the source the `.md` embeds is a committed file.

    The provisional harness was `/tmp/mr_*.py` — gone at the next reboot, which is how
    the measurement got lost once. Embedding it is only worth something if the embedded
    text is retrievable code rather than a script that no longer exists, so it is
    compared byte for byte against `git show <rev>:<path>`, and the load-bearing ref
    string has to be in it.

    #4941 moved the comparison from "the file as it stands at HEAD" to "the file at some
    committed revision", and the reason is that the first is a claim about the future. The
    artifact carries the generator's bytes as of publish time, so the moment anything edits
    this maintenance script — and #4941's own quoting fix is exactly such an edit — the two
    differ by construction. A node that goes red for that freezes the script against every
    later fix while staying off the gate (`live_vault`), so the red lands on the next author
    who touches an unrelated file, which is the failure mode this item tripped over in the
    other direction. The defect the node was built to kill is an uncommitted `/tmp` script,
    and a byte-for-byte match against `git show` is still what kills it: bytes matching no
    revision are bytes a re-reader can never run. Provenance is a claim about history, so
    the node reads only revisions — never the working file, which an unrelated in-flight
    edit would otherwise redden for somebody else's change, the exact reason `live_vault`
    keeps these nodes off the hard gate (pytest.ini). Re-aligning the landed note with the
    fixed generator is the owed re-publish, not this node's job.
    """
    _, md_text = _artifact_pair()
    assert HARNESS.is_file(), f"{HARNESS} must be committed: an owed ask whose harness " \
                              f"lives in deletable scratch expires silently"
    rel = HARNESS.relative_to(ROOT).as_posix()
    head, _, tail = md_text.partition("\n```python\n")
    assert tail, "the .md embeds no python block"
    # The dump contains its own ``` fences (`REPRODUCE` carries two), so the block runs
    # to the file's LAST fence: a non-greedy match truncates at the first inner one and
    # then fails for the wrong reason — comparing a third of the file.
    embedded = tail[:tail.rindex("\n```")].rstrip("\n")
    revs = subprocess.run(["git", "-C", str(ROOT), "log", "--format=%H", "--", rel],
                          capture_output=True, text=True, check=True).stdout.split()
    assert revs, f"no commit in this checkout's history touches {rel}, so the .md's " \
                 f"embedded harness cannot be a committed file"
    committed = [r for r in revs
                 if subprocess.run(["git", "-C", str(ROOT), "show", f"{r}:{rel}"],
                                   capture_output=True, text=True)
                 .stdout.rstrip("\n") == embedded]
    assert committed, (
        f"the .md embeds {len(embedded.splitlines())} lines of harness matching none of " \
        f"the {len(revs)} committed revisions of {rel}: an embedded /tmp script is how " \
        f"this measurement got lost once, and a re-reader would run code nobody has")
    assert "refs/automod/rounds/" in embedded
    assert "head=" in embedded and "score(" in embedded
    assert "def cmd_replay" in embedded and "def cmd_publish" in embedded


@pytest.mark.live_vault
def test_the_scorers_own_fallback_arm_bands_on_changed_paths_not_reach():
    """The mixed unit the artifact must name: `basis: paths` is not a reach measurement.

    `band_of` bins a `{"paths": n}` axis on the changed-path count and a
    `{"depth1": ...}` axis on symbol-reach depth, under one band name. The headline
    keeps the shipped scorer's bins — the predictor is what the gate would compute —
    so the reading that matters is that the minority exists and is counted; the
    artifact prints it and a sensitivity line that silences that arm.
    """
    from scripts.automod import merge_risk as MR
    assert MR.band_of({"basis": "paths", "paths": 3}) == "medium"
    assert MR.band_of({"basis": "paths", "paths": 11}) == "high"
    assert MR.band_of({"depth1": 1, "depth2": 0, "basis": "paths"}) == "low"
    rows, md_text = _artifact_pair()
    fb = [r for r in rows if r["basis"] == "paths"]
    assert fb, "no fallback rows in the population, so the mixed-unit sentence is stale"
    assert f"| rows whose `blast_radius` is **not** a reachability measurement " \
           f"(`basis: paths`) | {len(fb)}" in md_text, \
        f"the .md must count the {len(fb)} fallback rows where its blast arm means " \
        f"changed paths, not reach"


DOC_CLAIM_ROW_FILES = 25  # tests/ files selecting a row with startswith("|"), 2026-12-12
AUTOMOD_DOC_ROWS = 283    # `|`-starting lines in architecture/automod.md, 2026-12-12
_AUTOMOD_DOC = ROOT / "architecture" / "automod.md"


def _wrapped_table_rows(lines: list[str]) -> list[tuple[int, str]]:
    """(1-based opener line, first continuation line) for each GFM table row that
    runs onto a following non-empty line instead of closing on its own line."""
    return [(i + 1, lines[i + 1][:120])
            for i in range(len(lines) - 1)
            if lines[i].lstrip().startswith("|") and lines[i + 1].strip()
            and not lines[i + 1].lstrip().startswith("|")]


def test_no_table_row_in_the_automod_page_wraps_onto_a_continuation_line():
    """Clause 4: a later doc round cannot silently re-wrap a row the selectors read.

    25 files under `tests/` select a documentation row with
    `next(l for l in text.splitlines() if "..." in l and l.strip().startswith("|"))`
    — one physical line. A row hard-wrapped across three lines therefore keeps every
    figure in the file while the string each selector grades loses all of them at
    once: that is how commit 31ef6ed80 turned
    `test_the_architecture_page_records_the_measured_fpr_and_the_saturated_axis` red,
    leaving the row's opener holding 195 of the row's 2,177 characters while FPR
    `0.797`, TPR `0.894` and the `1,406` count sat two lines past what was graded.
    The wrap is also a published-page defect — the §14 header declares two columns,
    an unclosed single-cell row ends the table, and ~1,900 characters of measured
    record spill below it as loose prose.

    This node reads one file: extending the same guard to the rest of
    `architecture/*.md` is a scope ruling this item defers, not a claim it makes.
    """
    lines = _AUTOMOD_DOC.read_text(encoding="utf-8").splitlines()
    openers = sum(1 for l in lines if l.lstrip().startswith("|"))
    assert openers > 100, (
        f"architecture/automod.md exposes only {openers} `|`-starting lines, "
        f"against {AUTOMOD_DOC_ROWS} measured on 2026-12-12 — the file was not "
        f"read as a doc, so the wrap check below would pass on nothing")
    bad = _wrapped_table_rows(lines)
    assert not bad, (
        f"architecture/automod.md has {len(bad)} table row(s) wrapped onto a "
        f"continuation line — opener line then continuation: {bad}. The "
        f"one-physical-line row selectors in tests/ cannot follow a wrapped row, "
        f"so keep every row on one line closed with `|`.")


def test_the_merge_risk_row_is_well_formed_and_keeps_the_scorer_cross_reference():
    """Clauses 1-2: the repaired row is a closed two-column row, and a re-wrap not a revert.

    `31ef6ed80` replaced the row's `already records (§4.6).` tail with the shipped
    scorer's path and the event it records onto — §4.6 is the `judgment_replay`
    section, not this scorer, so the pointer was wrong before the wrap. Repairing
    the line break must leave that wording standing.
    """
    text = _AUTOMOD_DOC.read_text(encoding="utf-8")
    row = next((l for l in text.splitlines()
                if "merge-risk" in l.lower() and l.strip().startswith("|")), None)
    assert row, "architecture/automod.md carries no merge-risk table row"
    assert row.startswith("|") and row.endswith("|"), (
        f"the row must open and close with `|` to render at all: {row[:120]}…")
    assert row.count("|") == 3, (
        f"a row under the two-column `|---|---|` header needs exactly 3 pipes; "
        f"this one has {row.count('|')}, so GFM puts the rest of the text in cell 1")
    assert "scripts/automod/merge_risk.py" in row and "`preflight`" in row, (
        "the row no longer names the scorer and the `preflight` event — the fix "
        "reverted 31ef6ed80's cross-reference instead of re-wrapping the row")
    assert "(§4.6)" not in row, (
        "the row is back to the pre-31ef6ed80 `(§4.6)` pointer, which names the "
        "judgment_replay section rather than the merge-risk scorer")
