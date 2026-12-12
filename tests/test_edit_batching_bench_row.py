"""#5114 clause 5: the paired comparison is published, and its sample can be read.

A row that exists is not a row that decides. The first two runs of this bench
carried one trial per card per arm (n = 6) and disagreed with each other about pass
rate, so the file as a whole could not answer the question the 82 catalog tokens are
asking — and a reader who skimmed it would have ruled either way and been right by
accident. What is pinned here is the row's authority: the newest run per card carries
at least 3 trials per card per arm, every trial says which arm it ran and whether the
`edits` property was really in the schema it was offered, the observational figure the
item quoted is named as uncarried rather than restated, and the architecture page
points at these numbers instead of calling the bench owed.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from scripts.autoresearch import edit_batching as EB

MEASURE_DIR = EB.REPO_ROOT / "eval/measurements"
PAGE = EB.REPO_ROOT / "architecture/editing-safeguards.md"
#: The sample the keep/retire decision can be made from. One trial per card disagreed
#: with its twin; three is what the round recorded as the fix and what clause 5 asks.
MIN_TRIALS_PER_CARD_PER_ARM = 3


def row_files() -> list[Path]:
    rows = sorted(MEASURE_DIR.glob("edit-batching-bench-*.jsonl"))
    assert rows, (
        f"no edit-batching-bench-*.jsonl under {MEASURE_DIR}: the arms ran and nothing "
        "was committed, which is how an eval becomes an unreadable figure quoted from "
        "a probe — `.json` would not do, since `.gitignore:42` ignores it")
    return rows


def all_rows() -> list[tuple[Path, dict]]:
    out = []
    for path in row_files():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append((path, json.loads(line)))
    assert out, "the row file is empty"
    return out


def sample_of(row: dict) -> tuple[dict[str, dict[str, int]], int]:
    """Trials per card per arm, and the smallest such count — one measurement, read the
    same way by the sample-size node and by the node that checks what the page claims.

    Never a field the row declares: a row whose self-reported count outran its own trial
    list is the exact failure these nodes exist to catch, and trusting the field is how
    such a row would pass anyway.
    """
    per_arm: dict[str, dict[str, int]] = {arm: {} for arm in EB.EDIT_BATCH_ARMS}
    for trial in row["trials"]:
        arm = trial.get("arm")
        if arm in per_arm:
            per_arm[arm][trial["task_id"]] = per_arm[arm].get(trial["task_id"], 0) + 1
    counts = [v for per_card in per_arm.values() for v in per_card.values()]
    return per_arm, (min(counts) if counts else 0)


def newest_row() -> dict:
    """The most recently finished row — the append order, checked against its timestamps."""
    rows = [r for _, r in all_rows()]
    stamps = [str(r.get("finished_at") or "") for r in rows]
    assert stamps == sorted(stamps), (
        "the rows are not in finished order, so 'newest' is not the last line and a "
        "reader ruling off the tail of the file would be reading an older sample")
    return rows[-1]


def test_the_row_file_is_committed_not_just_present():
    """`$LLOYD_DATA` is deletable scratch and an uncommitted eval row is a figure nobody can read.

    The gate runs in a worktree off HEAD, so a row that exists only on this disk
    passes every local test and lands as nothing.
    """
    for path in row_files():
        rel = path.relative_to(EB.REPO_ROOT)
        tracked = subprocess.run(["git", "-C", str(EB.REPO_ROOT), "ls-files", "--error-unmatch",
                                  str(rel)], capture_output=True, text=True)
        assert tracked.returncode == 0, (
            f"{rel} is on disk but not tracked: {tracked.stderr.strip()[:120]}")


def test_the_newest_row_carries_three_trials_per_card_per_arm():
    """The sample the decision is made from, per card — not a fleet total that can hide one.

    A fleet-wide `trials: 36` is satisfiable with every trial on one card, which would
    publish a median over one task and call it a corpus. The count is therefore taken
    per `task_id` per arm, and the row's own self-report has to agree with the trials.
    """
    row = newest_row()
    cards = {p.stem for p in EB.TASKS_DIR.glob("*.md")}
    assert cards, f"no cards under {EB.TASKS_DIR}"
    per_card_by_arm: dict[str, dict[str, int]] = {}
    for arm in EB.EDIT_BATCH_ARMS:
        per_card: dict[str, int] = {}
        for trial in row["trials"]:
            if trial.get("arm") == arm:
                per_card[trial["task_id"]] = per_card.get(trial["task_id"], 0) + 1
        per_card_by_arm[arm] = per_card
        assert set(per_card) == cards, (
            f"{arm} arm ran {sorted(set(per_card))}, corpus is {sorted(cards)} — a "
            "median over a subset of the cards is not the corpus's median")
        thin = {k: v for k, v in per_card.items()
                if v < MIN_TRIALS_PER_CARD_PER_ARM}
        assert not thin, (
            f"{arm} arm has fewer than {MIN_TRIALS_PER_CARD_PER_ARM} trials on "
            f"{thin}: at one trial per card the two runs disagreed about pass rate, so "
            "this row cannot carry the keep-versus-retire decision")
    # The sample size is read off `trials`, never off a field the row declares: a row
    # whose self-reported count outran its own trial list is the exact failure this node
    # exists to catch, and trusting the field is how such a row would pass anyway.
    n = min(min(per_card.values()) for per_card in per_card_by_arm.values())
    # And the page carries the sample the newest row carries, so a re-run at a bigger n
    # cannot leave the prose quoting the one it replaced.
    prose = PAGE.read_text(encoding="utf-8")
    stated = (["one trial per card per arm"] if n == 1
              else [f"{n} trials per card per arm", f"{n} trials"])
    assert any(s in prose for s in stated), (
        f"the newest row carries {n} trial(s) per card per arm and {PAGE.name} states "
        f"none of {stated}: a page quoting a sample the newest row does not have is how "
        "an n=1 figure becomes a keep-or-retire ruling")


def test_the_published_row_carries_median_turns_and_pass_rate_for_both_arms():
    """Both medians, both pass rates, and the decision rule's outcome, per row."""
    for _, row in all_rows():
        for arm in EB.EDIT_BATCH_ARMS:
            got = row["results"][arm]
            assert got["median_turns"] is not None, (
                f"{arm} arm has no median: a null published as a measurement is the "
                "vacuous row the item warns against")
            assert 0.0 <= got["pass_rate"] <= 1.0
        paired = row["results"]["paired"]
        assert paired["median_turns_advertised"] is not None
        assert paired["median_turns_withheld"] is not None
        assert isinstance(paired["meets_30pct_reduction"], bool), (
            "the row must state the decision rule's outcome, not leave the reader to "
            "recompute which arm is which")


def test_the_published_numbers_are_recomputable_from_the_trials():
    """The row's headline medians come from its own trial rows, not from a summary in memory.

    A published median that the trials do not produce is the vacuous row again, one
    layer up: every reader after this round can only recompute from `trials`.
    """
    for _, row in all_rows():
        for arm in EB.EDIT_BATCH_ARMS:
            scored = [t for t in row["trials"]
                      if t.get("arm") == arm and t.get("scored")]
            assert scored, f"{arm}: no scored trial, so the median is not a measurement"
            turns = sorted(t["turns"] for t in scored)
            median = (turns[len(turns) // 2] if len(turns) % 2
                      else (turns[len(turns) // 2 - 1] + turns[len(turns) // 2]) / 2)
            assert float(row["results"][arm]["median_turns"]) == round(float(median), 4), (
                f"{arm}: published median {row['results'][arm]['median_turns']} is not "
                f"the median of its own {len(turns)} scored trials ({median})")
            rate = sum(1 for t in scored if t.get("passed")) / len(scored)
            # The row rounds to 4 dp (`round(..., 4)`); the recomputation rounds the
            # same way, so this compares the same measurement, not a tolerance.
            assert float(row["results"][arm]["pass_rate"]) == round(rate, 4), (
                f"{arm}: published pass rate {row['results'][arm]['pass_rate']} is not "
                f"its own trials' {round(rate, 4)} ({sum(1 for t in scored if t.get('passed'))}"
                f"/{len(scored)})")


def test_every_published_trial_names_its_arm_and_the_property_it_was_offered():
    """The row is self-evidencing: the arm is a field, and the schema agrees with it.

    #4128's rule — the arm as its own field, not only a filename — and more than
    bookkeeping here: if the withheld arm had been offered `edits` anyway, every
    published number would be a comparison of the arm with itself.
    """
    seen = 0
    for _, row in all_rows():
        for trial in row["trials"]:
            arm = trial["edit_batch_arm"]
            want = arm["requested"] == EB.ARM_ADVERTISED
            assert arm["advertised_property_present"] is want, (
                f"{EB.WITHHELD_PROPERTY}: advertised={arm['advertised_property_present']} "
                f"under {arm['requested']}")
            seen += 1
    assert seen >= 2 * MIN_TRIALS_PER_CARD_PER_ARM * len(list(EB.TASKS_DIR.glob("*.md"))), (
        "fewer trials than one per card per arm at the required sample: the row's "
        "medians would be a sample of one arm")


def test_the_baseline_the_item_quoted_is_not_restated_as_measured():
    """Step 5's 230/168/62/2.8356 have no committed source, so the row says so."""
    text = "\n".join(p.read_text(encoding="utf-8") for p in row_files())
    for _, row in all_rows():
        assert row["live_baseline"]["carried"] is False, (
            "the observational figure was carried into the row as if it were the "
            "paired baseline the item quoted — that number is unlogged")
    for token in ("230 batched", "168 applied", "62 refused"):
        assert token in text, (
            f"the row names {token!r} only as an uncarried figure, and must name it "
            "so a later reader does not re-derive it as new evidence")


def test_the_safeguards_page_no_longer_calls_the_paired_bench_owed():
    """Clause 5's second half: the owed sentence is replaced by the verdict.

    The page must also state what the newest row says, so the verdict is traceable to
    the sample it was read off and not just to the file's existence.
    """
    prose = PAGE.read_text(encoding="utf-8")
    assert "the paired `requires_runtime:` bench" not in prose, (
        "the page still lists the paired bench as owed")
    assert "edit-batching-bench-" in prose, (
        "the page must point at the row it read its verdict off, not assert one")
    assert "edit_batching" in prose
    row = newest_row()
    quoted = str(row["results"]["paired"]["median_turns_withheld"])
    assert quoted in prose, (
        f"the page does not quote the newest row's withheld median ({quoted}), so its "
        "verdict is not the row's")
    # n comes off `trials`, never off a field the row declares: a page quoting a sample
    # the newest row does not have is how an n=1 figure becomes a keep-or-retire ruling.
    _, n = sample_of(row)
    stated = (["one trial per card per arm"] if n == 1
              else [f"{n} trials per card per arm", f"{n} trials"])
    assert any(s in prose for s in stated), (
        f"the newest row carries {n} trial(s) per card per arm and {PAGE.name} states "
        f"none of {stated} — n is the part a later reader needs in order to know whether "
        "the ruling is open")
