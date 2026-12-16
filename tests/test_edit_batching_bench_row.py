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

import inspect
import json
import math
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


# ---------------------------------------------------------------------------
# #5259: which direction the paired marker counts as the win, and the ruling
# the safeguards page now carries in place of the owed sentence
# ---------------------------------------------------------------------------

#: (advertised median, withheld median, expected `meets_30pct_reduction`). Known
#: answers, and each one a case the shipped marker published backwards. The first is
#: the committed 2026-12-11 row; the second is the win the rule exists to report; the
#: third is the batched arm losing outright.
KNOWN_ANSWERS: tuple[tuple[float, float, bool], ...] = (
    (4.0, 5.0, False),
    (3.0, 5.0, True),
    (5.0, 3.0, False),
)

#: The figure set the keep ruling is allowed to publish: all of it comes off the two
#: committed artifacts (`edit-granularity-2026-12-16.jsonl` and the newest paired bench
#: row), which is what clause 4's "only the committed figures" means.
KEEP_RULING_FIGURES = ("0.2217", "378", "295", "4.0", "5.0", "2026-12-12")


def _arm_rows(arm: str, median: float) -> list[dict]:
    """Two scored trial rows whose median is exactly `median`, shaped like a real row.

    `aggregate()` eats trial rows, not medians, so the seed has to be rows or the node
    would be checking a number it handed itself. Floor and ceiling of the median give
    that median exactly, and keep every `turns` an integer — a half-integer median is
    the honest even-count case (`[7, 8]` → 7.5), which is how the boundary is seeded.
    """
    turns = [math.floor(median), math.ceil(median)]
    return [{"arm": arm, "task_id": f"eb_seed_{i}", "turns": t, "scored": True,
             "passed": True, "status": "success"} for i, t in enumerate(turns)]


def page_flat() -> str:
    """The safeguards page with thousands separators dropped and wrapping flattened.

    The doc is hand-wrapped at ~78 columns, so any phrase a later reader quotes straddles
    a line break, and prose writes 1,705 where a row stores 1705. What these nodes grade is
    whether the page still carries the digits and the clause, not how it wrapped them — the
    same normalization `tests/test_edit_granularity_recorder.py` applies to this page.
    """
    return " ".join(PAGE.read_text(encoding="utf-8").replace(",", "").split())


def paired_for(advertised_median: float, withheld_median: float) -> dict:
    """The `paired` block `aggregate()` publishes for two arms with those medians."""
    rows = (_arm_rows(EB.ARM_ADVERTISED, advertised_median)
            + _arm_rows(EB.ARM_WITHHELD, withheld_median))
    paired = EB.aggregate(rows)["paired"]
    assert paired["median_turns_advertised"] == advertised_median, "seed broke"
    assert paired["median_turns_withheld"] == withheld_median, "seed broke"
    return paired


def test_the_paired_marker_counts_a_lower_advertised_median_as_the_win():
    """#5259 clauses 1 and 2: the ≥30% target is the batched arm getting faster.

    The rule the row publishes in its own `decision_rule` is "keep the batched arm if
    median turns per task fall by >=30%", and a fall is the ADVERTISED median below the
    withheld one, so the denominator is the withheld baseline. The shipped marker divided
    the same difference by the advertised median instead, which is the WITHHELD arm's
    reduction: seeded advertised 5.0 / withheld 3.0 it published
    `meets_30pct_reduction: true` for an arm 67% SLOWER than its own control, and seeded
    3.0 / 5.0 it published false for an arm 40% faster. Each case below is
    (advertised, withheld) → expected marker.
    """
    for adv, withheld, want in KNOWN_ANSWERS:
        got = paired_for(adv, withheld)
        assert got["meets_30pct_reduction"] is want, (
            f"advertised {adv} against withheld {withheld}: the marker published "
            f"{got['meets_30pct_reduction']}, the decision rule wants {want}. The "
            f"advertised arm's own reduction is {(adv - withheld) / withheld:+.4f} "
            "against the withheld baseline, and the bar is <= -0.30")


def test_the_30pct_bar_is_inclusive_and_measured_off_the_withheld_baseline():
    """The boundary, not only the sign: exactly 30% below fires, 25% below does not.

    Without the boundary the known answers would still pass under `<= -0.20` or under
    `< -0.30`, and a published figure silently drifting off the rule it names is the
    failure this file exists to catch.
    """
    exact = paired_for(7.0, 10.0)    # (7.0 - 10.0) / 10.0 == -0.30 exactly
    assert exact["meets_30pct_reduction"] is True, (
        "the rule is `>=30%`, so an arm exactly 30% below the baseline hit it")
    short = paired_for(7.5, 10.0)    # (7.5 - 10.0) / 10.0 == -0.25
    assert short["meets_30pct_reduction"] is False, (
        "25% below is the committed row's own distance, and no rounding turns it into "
        "a hit")


def test_the_marker_says_in_words_which_way_is_the_win():
    """Clause 1's other half: the direction has to be in the code, not only in a fixture.

    The marker and its sibling sit on adjacent lines and disagree by design —
    `median_turns_change_pct` is `(withheld - advertised) / advertised`, the marker is
    `(advertised - withheld) / withheld` — which is precisely how one of them got
    inverted while every rung stayed green on 2026-12-11.
    """
    src = inspect.getsource(EB.aggregate)
    assert "lower advertised median is the win" in src, (
        "the comment beside `meets_30pct_reduction` no longer states the direction in "
        "words; that sentence is what stops the next reader re-inverting it")
    computed = [ln for ln in src.splitlines()
                if ln.strip().startswith('paired["meets_30pct_reduction"]')
                and "None" not in ln]
    assert len(computed) == 1, (
        f"expected exactly one computed assignment of the marker, found {len(computed)}")
    assert "(b - o) / o" in computed[0], (
        "the marker has to divide the advertised arm's shortfall by the withheld median "
        f"(`b` is advertised, `o` is withheld); it reads: {computed[0].strip()}")


def test_the_un_inversion_leaves_every_published_verdict_where_it_was():
    """Clause 3: the corrected marker recomputes each committed row's own answer.

    This is the node that shows the fix corrects a published figure instead of
    retroactively rewriting one. Every committed row has the advertised median below the
    withheld one by less than 30% (4.0/5.0, 4.0/4.5, 4.0/5.0), so the corrected rule and
    the inverted one return the same thing for each: `false`. And
    `median_turns_change_pct` keeps its advertised denominator — the page's "a 25.0%
    change" is that convention's number, so fixing only the marker is the whole change.
    """
    for path, row in all_rows():
        stored = row["results"]["paired"]
        fresh = EB.aggregate(row["trials"])["paired"]
        assert stored["meets_30pct_reduction"] is False, (
            f"{path.name}: a committed row already says the ≥30% target was met, so "
            "this node could not tell a corrected marker from a rewritten verdict")
        assert fresh["meets_30pct_reduction"] == stored["meets_30pct_reduction"], (
            f"{path.name}: recomputed {fresh['meets_30pct_reduction']} against the "
            f"published {stored['meets_30pct_reduction']} — the un-inversion moved a "
            "published verdict")
        assert fresh["median_turns_change_pct"] == stored["median_turns_change_pct"], (
            f"{path.name}: recomputed change {fresh['median_turns_change_pct']} against "
            f"the published {stored['median_turns_change_pct']}")
        assert stored["median_turns_change_pct"] == round(
            (stored["median_turns_withheld"] - stored["median_turns_advertised"])
            / stored["median_turns_advertised"] * 100.0, 2), (
            f"{path.name}: `median_turns_change_pct` is the advertised arm's change "
            "against itself while the marker is the reduction against the withheld "
            "baseline — two conventions, and only the marker's is being fixed")


def test_the_safeguards_page_records_the_keep_ruling_it_called_owed():
    """Clause 4: the ruling was made on 2026-12-16, so the page says what it ruled.

    The sentence this replaces promised the keep-versus-retire decision "stays owed to
    owed-check and is no round's to make". owed-check made it. A page that still defers
    a decision already taken is a live falsifier for it, and the next reader re-opens a
    question the committed rows already answer — so the paragraph has to name the window
    and carry only figures those rows hold.
    """
    flat = page_flat()
    assert "stays owed to owed-check" not in flat, (
        "the page still defers the keep-versus-retire ruling to owed-check")
    for figure in KEEP_RULING_FIGURES:
        assert figure in flat, f"the keep ruling no longer carries {figure}"
    assert "property is kept" in flat, (
        "the paragraph must state the decision, not only the figures behind it")
    assert "pass rate flat" in flat, (
        "flat pass rate is the condition #5114's rule is stated with; without it the "
        "ruling reads as a turns-only decision")


def test_the_page_publishes_the_bounded_retirement_trigger():
    """Clause 5: a keep with a number attached is a keep that can be re-opened.

    Three parts, and each one is the thing that decides whether the trigger fires: the
    usage test, the paired-bench test, and the cost hand-back. Plus one absence — the
    single-day share that was never committed stays off the page, by this page's own norm
    about figures no row can be re-derived from.
    """
    flat = page_flat()
    assert "(batched_calls - batched_calls_one_entry)" in flat, (
        "the usage half of the trigger has to name the fields it reads, or a later "
        "reader re-derives a third share from the same store")
    assert "< 0.05" in flat, "the usage half needs its number"
    assert "14 days" in flat, "the usage half needs its minimum window"
    assert "withheld pass rate exceeds the advertised" in flat, (
        "the bench half's pass-rate arm is missing or reworded away from its direction")
    assert "withheld median turns are at or below the advertised" in flat, (
        "the bench half's turns arm is missing: an arm that loses outright is the "
        "second way this keep dies")
    assert "at least 3 trials per card per arm" in flat, (
        "the bench half is void below the sample that replaced the n=6 disagreement")
    assert "22500" in flat and "25700" in flat, (
        "the trigger has to say what retirement costs: the 22,500 ceiling the field's 82 "
        "tokens were bought out of, and the 25,700 it has since been raised to — naming "
        "only the first would send a retirement round to restore a ceiling no longer in "
        "force")
    assert "0.3507" not in flat, (
        "the single-day share is not committed anywhere and must not become the page's "
        "evidence")
