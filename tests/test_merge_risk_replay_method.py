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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from app.data_root import vault_root  # noqa: E402

BEHAVIOUR = {"tests", "review", "canary_boot", "canary_smoke"}
PREDICTOR = "blast high OR cx high"
AXES = ("blast_radius", "complexity", "damage")
HARNESS = ROOT / "scripts" / "maintenance" / "merge_risk_replay.py"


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
    """Clause 1's provenance half: the source the `.md` embeds is the committed file.

    The provisional harness was `/tmp/mr_*.py` — gone at the next reboot, which is how
    the measurement got lost once. Embedding it is only worth something if the embedded
    text is the file a re-run would use, so the two are compared byte for byte, and the
    load-bearing ref string has to be in it.
    """
    _, md_text = _artifact_pair()
    assert HARNESS.is_file(), f"{HARNESS} must be committed: an owed ask whose harness " \
                              f"lives in deletable scratch expires silently"
    src = HARNESS.read_text(encoding="utf-8")
    head, _, tail = md_text.partition("\n```python\n")
    assert tail, "the .md embeds no python block"
    # The dump contains its own ``` fences (`REPRODUCE` carries two), so the block runs
    # to the file's LAST fence: a non-greedy match truncates at the first inner one and
    # then fails for the wrong reason — comparing a third of the file.
    embedded = tail[:tail.rindex("\n```")].rstrip("\n")
    assert embedded == src.rstrip("\n"), (
        "the .md's embedded harness is not the committed file: a re-reader would run "
        "code nobody has")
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
