"""The nightly retrieval-eval report must trigger on an interval, not a delta (#696).

Autonomy task #82 runs `skills/retrieval-eval/SKILL.md` every night and its report
is the surface where a retrieval regression claim is authored. The shipped version
of that skill triggered on `|Δ| > 0.05` and called a move `flat` when it was below
0.02; on this 20-query eval the 95 % interval on a hit rate of 0.50 is
[0.299, 0.701], so the trigger fired on one query of twenty and the 09-09 report
opened with "third consecutive night of entity-side decline. Not noise." over three
flipped queries. `eval/ci_backtest.py` replayed that rule over the baselines on
disk and counted 73 of 82 verdicts indistinguishable, 20 of the 21 entity-side ones.

The rule is text, so the test is text — the same shape as
`tests/test_ambient_disclosure_contract.py`: a nightly run reads the file at
runtime, so nothing but a test keeps the retired trigger from coming back. Two
kinds of failure are pinned: the fixed threshold returning as an instruction, and
the skill drifting from the field names the writer actually emits — a report told
to quote `confidence` while `eval/run_eval.py` writes `ci` quotes nothing.

The vault is read-only and gitignored state is not in this checkout, so the file
is resolved the way the audit resolves its baselines: an override, else the live
checkout. Since #4192 the unit being read is that file *plus the sibling `.md` files
beside it*, because #4190 spills sections out of it to get under the vault's size cap;
`tests/skill_folder.py` is the reader and the `#4192` section at the end of this file is
what the widening keeps.
"""
import os
import re
from pathlib import Path

import pytest

from tests.skill_folder import disk_skill_folder

ROOT = Path(__file__).resolve().parent.parent


def _vault_skill_dir() -> Path:
    """The `skills/retrieval-eval` folder the override (else the live vault) points at.

    A function, where this used to be one inline `Path(...)`: a node has to be able to
    point `LLOYD_VAULT` at a temp folder and resolve the same path this module resolved at
    import, and that is how #4192's sibling-union clauses are pinned without re-importing
    this file and re-running the `summarize()` passes below.
    """
    return (Path(os.environ.get("LLOYD_VAULT", Path.home() / "obsidian"))
            / "skills" / "retrieval-eval")


SKILL = _vault_skill_dir() / "SKILL.md"

pytestmark = pytest.mark.skipif(not SKILL.exists(), reason=f"vault skill not present at {SKILL}")

#: `SKILL.md` by itself, and that file widened to the sibling `.md` files in its folder
#: (#4192). Whole-file assertions read `TEXT`; `section()` reads both, because a section's
#: *existence* is a claim about `SKILL.md` alone while its *content* may have been spilled
#: to a sibling. With one file in that folder — the state of the vault today — `TEXT` is
#: `SKILL_MAIN` byte for byte, so the widening costs nothing until a section actually moves.
SKILL_MAIN, TEXT = disk_skill_folder(_vault_skill_dir())


def _section(main: str, union: str, label: str, heading: str) -> str:
    """The span under `heading` in `union`, gated on `heading` existing in `main`.

    The gate is what keeps existence pinned to `SKILL.md`: a heading that appears only in
    a sibling is a section the nightly cannot find by following the page it was told to
    run, so it is the `no section headed …` failure, not a pass.
    """
    m = re.search(rf"^#{{2,3}} {re.escape(heading)}.*$", main, re.MULTILINE)
    assert m, f"no section headed {heading!r} in {label}"
    # Every heading line of `main` survives into `union` — `splice_union` only ever inserts
    # text, it never rewrites or deletes one — so a heading found in `main` is found here
    # too, and no second `assert` is needed on the union text.
    at = re.search(rf"^#{{2,3}} {re.escape(heading)}.*$", union, re.MULTILINE)
    rest = union[at.end():]
    nxt = re.search(r"^#{2,3} ", rest, re.MULTILINE)
    return rest[: nxt.start()] if nxt else rest


def section(heading: str) -> str:
    """The body under an H2/H3 heading, up to the next heading of any level.

    Bounded on purpose: a keyword scanned across the whole file would pass on a
    mention in `## Notes` while Step 3 said something else, and Step 3 is where
    the verdict gets authored.

    The span is taken across `SKILL.md` and its siblings (#4192), which is what lets
    #4190 move a section's prose to a sibling under the same heading without moving the
    keyword out of the section that owns it. The bound survives the widening — the union is
    spliced section by section, not concatenated — so a keyword parked under some other
    heading is still invisible here, whether that heading is in `SKILL.md` or in a sibling.
    """
    return _section(SKILL_MAIN, TEXT, str(SKILL), heading)


# ── the trigger is an interval ───────────────────────────────────────────────

# Phrases that WERE the trigger, verbatim from the shipped skill. Imperative
# forms: they tell the run to call something out on a fixed number.
FIXED_TRIGGER = re.compile(
    r"moved more than 0\.\d+|more than 0\.05 in either direction|flat within 0\.02"
)
# What the file must say INSTEAD.
def test_step_three_triggers_on_intervals_not_a_fixed_delta():
    body = section("Step 3")
    assert "interval" in body.lower(), body[:200]
    assert "exclude" in body.lower() and "zero" in body.lower(), body[:200]
    # The retired trigger is mentioned ONLY where the file retires it — i.e. in
    # the same breath as the reason it cannot be a threshold. This is the
    # positive control on the negative assertion below: without it, a typo in
    # FIXED_TRIGGER passes by matching nothing, which is the 0-hit-grep failure
    # mode this repo has catalogued.
    blocks = [b for b in TEXT.split("\n\n") if FIXED_TRIGGER.search(b)]
    assert blocks, "FIXED_TRIGGER matched nothing: the regex is broken, not the skill"
    for block in blocks:
        low = block.lower()
        assert ("retir" in low or "resolution limit" in low or "not a threshold" in low
                or "pre-#608" in low), block[:300]


def test_step_four_does_not_trigger_on_a_fixed_delta():
    """The reporting contract's only trigger is the test; a number sneaks back in
    as a shortcut whenever someone wants a cheaper rule."""
    body = section("Step 4")
    assert "paired test rejects" in body, body[:300]
    assert "not confident enough to decide" in body, body[:300]


# ── the skill names what the writer actually emits ───────────────────────────

def test_the_skill_names_the_ci95_field_the_eval_writes():
    """#696: the interval only reaches the report if the report is told where it
    lives. `eval/run_eval.py` writes `summary.overall.ci95` with `ci` and `n`
    keys; a skill that names some other key sends every nightly looking for a
    field that does not exist."""
    assert "ci95" in TEXT, TEXT[:200]
    body = section("Where the interval for one night lives")
    assert "summary.overall.ci95" in body
    assert "`ci`" in body or "[lo, hi]" in body, body[:300]
    assert "no verdict" in body, body[:300]


def test_the_skill_says_night_over_night_is_unpaired():
    """Cross-night comparisons must use the wider independent interval. A paired
    interval across a corpus shift manufactures precision the two runs do not
    have, and `doc_hit_rate` 0.85 → 1.00 between 09-09 and 09-14 with no code
    change is what that looks like when it is quoted tightly."""
    body = section("Night-over-night is UNPAIRED")
    assert "independent" in body.lower(), body[:200]
    assert "UNPAIRED" in body or "unpaired" in body, body[:200]
    # The pairing test the code actually applies, named the way the code names
    # it, so a reader who opens eval/ci_backtest.py finds the same vocabulary.
    for label in ("paired", "unpaired-corpus", "unpaired-ids", "unpaired-drift-unknown"):
        assert label in body, label


def test_the_skill_keeps_the_reporting_tools_named():
    """The two tools the verdict depends on must be named by path, and the
    backtest — the artifact that says how often the old rule was wrong — has to
    be reachable from the report step or it is written once and never read."""
    assert "scripts/eval_trend_stats.py" in TEXT
    assert "eval/ci_backtest.py" in TEXT


# ── the finding stays a finding ──────────────────────────────────────────────

def test_an_interval_worth_calling_out_is_still_required_to_be_reported():
    """The risk in #696 is that wide intervals become a blinder. The clause that
    forbids that must name both halves: attribute a cause, and never answer
    [SILENT]."""
    body = section("Step 4")
    assert "[SILENT]" in body, body[-400:]
    assert "excludes zero" in body, body[-400:]
    # A named cause is required for anything called out — a mechanism, not a
    # time window; "third night in a row" is explicitly not a test.
    assert "third night in a row" in body.lower(), body[-600:]


def test_a_called_out_metric_still_has_to_name_a_most_likely_cause():
    """Clause 5's other half, and the half #608 deleted: vault commit ca43ca6b
    rewrote Step 4 to ask only for the drift term "with the reason stated". An
    interval says a move is real; it does not say why. A report that stops at
    "real, cause unknown" is what lets a one-query collapse read as weather, so
    the requirement is pinned here rather than trusted to survive the next prose
    rewrite."""
    step4 = TEXT[TEXT.index("## Step 4: Report"):TEXT.index("## Notes")]
    assert re.search(r"most likely cause", step4), (
        "Step 4 no longer requires a cause for a metric it calls out — #608's "
        "vault commit ca43ca6b removed it and this round must put it back")


# ── #1600 / #1663: one rate per leg, over the gold-bearing subset ────────────

def _overall_with_gold_mixed_in() -> dict:
    """A real `summarize()` pass over two queries — one carrying entity gold, one
    carrying none — so the field names and the numbers checked below come out of
    what the writer emits, not out of a list this test wrote.

    The second query is the interesting one: it has no entity gold, so since #1663
    it is absent from the entity leg's denominator entirely while still counting on
    the document leg. Imported here rather than at module scope: the rest of this
    file is pure text and stays that way.
    """
    import sys
    sys.path.insert(0, str(ROOT))
    import eval.run_eval as ev
    return ev.summarize([
        {"id": "with-gold", "category": "single", "latency_ms": 10.0, "error": None,
         "expected": {"entities": ["Knowledge Graph"], "docs": ["knowledge/kg.md"]},
         "scoring": {"entity_hit": True, "doc_hit": True, "entity_recall": 1.0,
                     "doc_recall": 1.0, "rr_doc": 1.0, "ndcg10": 1.0,
                     "fact_entity_recall": 1.0, "first_doc_rank": 1,
                     "entity_hit_retrieval_carried": True}},
        {"id": "no-entity-gold", "category": "single", "latency_ms": 10.0, "error": None,
         "expected": {"entities": [], "docs": ["knowledge/kg.md"]},
         "scoring": {"entity_hit": False, "doc_hit": True, "entity_recall": None,
                     "doc_recall": 1.0, "rr_doc": 1.0, "ndcg10": 1.0,
                     "fact_entity_recall": None, "first_doc_rank": 1,
                     "entity_hit_retrieval_carried": False}},
    ])["overall"]


RATE_LEGS = ("entity_hit_rate", "entity_hit_rate_retrieval_carried",
             "doc_hit_rate", "mrr_doc", "ndcg10")


def test_the_skill_names_the_denominator_field_the_eval_emits():
    """#1663 clauses 1 and 4: the artifact now carries ONE rate per leg plus its
    gold-bearing denominator in `ci95`, and the skill names that field.

    The names come from `summarize()`'s own keys, so the writer renaming or
    re-introducing a field fails this test along with the prose — #696's failure
    mode (`a report told to quote `confidence` while eval/run_eval.py writes `ci`
    quotes nothing`). The exact-value asserts are the positive control: were the
    writer emitting no `ci95` block at all, the loop over the five legs would have
    nothing to check and would pass.

    The values are the re-base in two queries: the entity leg is 1.0 over the one
    query that carries entity gold (`ci95.entity_hit_rate.n == 1`), where the
    all-records denominator gave 0.5 over two; the document leg is unchanged at 1.0
    over two, because both queries carry doc gold.
    """
    overall = _overall_with_gold_mixed_in()
    assert not [k for k in overall
                if k.endswith("_gold_bearing") or k.endswith("_gold_bearing_n")], (
        "a companion key is back beside a headline that is now the same reading")
    assert overall["entity_hit_rate"] == 1.0
    assert overall["entity_hit_rate_retrieval_carried"] == 1.0
    assert overall["doc_hit_rate"] == 1.0
    ci = overall["ci95"]
    assert [ci[m]["n"] for m in RATE_LEGS] == [1, 1, 2, 2, 2], ci
    for metric in RATE_LEGS:
        assert f"`ci95.{metric}.n`" in TEXT, (
            f"skill does not name the denominator the writer emits: {metric}")


def test_the_skill_carries_one_number_per_leg_and_no_companion_instruction():
    """#1663 clause 4, the page half: the skill section that used to tell the
    nightly to print a companion beside the headline now tells it to print the rate
    with its `n`, and says out loud that the companions are gone.

    Scoped to its own section so a stray mention in `## Notes` cannot stand in for
    the report step. The negative asserts are the point: "print the gold-bearing
    rate beside the headline" surviving in the section would have the report print
    one leg twice, which after the re-base is either a duplicate or a contradiction.
    """
    body = section("Which population each scored rate is divided over")
    low = body.lower()
    assert "quote each rate with its `n`" in low, body[:400]
    assert "beside the headline" not in low, body[:400]
    assert "companions are gone" in low, body[:400]
    assert "null" in low and "never `0.0`" in body, body[:400]
    assert "no verdict" in body, body[:400]
    # #1600's two escape clauses are retired: the section may no longer claim the
    # denominator policy is un-owned, nor that the rank scores were left behind.
    assert "reserves" not in low, body[-900:]
    assert "no companion" not in low, body[-900:]


def test_the_skill_books_the_denominator_re_base_by_date():
    """#1663 clause 5: a denominator change is invisible to the trend tool, so the
    skill's dated re-base list is the only record of it, and it has to say which
    night is the first one scored the new way.

    `scripts/eval_trend_stats.py` joins nights by `records[].id` and diffs the
    `corpus` block, so five rates re-based over a stable 86-query corpus prints
    nothing: the break is `entity_hit_rate` 0.488 → 0.636 with every id intact. This
    is the same shape as the 2026-09-26 seed re-base, which is why the bullet has to
    sit in the same list rather than in the section that explains the fields.
    """
    notes = TEXT[TEXT.index("## Notes"):]
    seed = notes.index("The seed definition moved under the entity leg")
    rebase_at = notes.index("The denominator definition moved on 2026-09-28")
    assert rebase_at > seed, "the #1663 bullet is not in the re-base list"
    bullet = notes[rebase_at:notes.index("\n- ", rebase_at) + 1]
    for metric in RATE_LEGS:
        assert metric in bullet, (metric, bullet[:200])
    assert "nightly-20260929" in bullet, bullet
    assert "pre-re-base" in bullet, bullet
    # The prose #1600 wrote to refuse the re-base must not survive it.
    assert "Why this is a companion and not a re-base" not in TEXT
    assert "have **no** companion" not in TEXT


# ── #1599: the unreturnable-gold fields the writer emits ────────────────────

def test_the_skill_names_the_unreturnable_gold_fields_the_eval_emits():
    """#1599: the nightly has to report which gold no deployed collection can
    return, and a report told to quote some other name quotes nothing.

    The names come out of `summarize()`'s own keys rather than a list this test
    wrote, so a writer renaming a field fails along with the prose — #696's failure
    mode (`a report told to quote `confidence` while eval/run_eval.py writes `ci`
    quotes nothing`) applied to #1599's fields. The exact-name assert below is the
    positive control: were `summarize` emitting none of them, the loop would have
    nothing to check and would pass.
    """
    import sys
    sys.path.insert(0, str(ROOT))
    import eval.run_eval as ev
    overall = ev.summarize([{"id": "q", "category": "single", "latency_ms": 1.0,
                             "error": None,
                             "expected": {"entities": [], "docs": ["knowledge/x.md"]},
                             "scoring": {"entity_hit": False, "doc_hit": True,
                                         "entity_recall": None, "doc_recall": 1.0,
                                         "rr_doc": 1.0, "ndcg10": 1.0,
                                         "first_doc_rank": 1,
                                         "fact_entity_recall": None}}])["overall"]
    emitted = sorted(k for k in overall if k.startswith("gold_doc"))
    assert emitted == ["gold_doc_collections", "gold_doc_unreturnable",
                       "gold_doc_unreturnable_query_ids"], emitted
    # Emitted even when no collection list was supplied — as nulls. A key that only
    # appeared on the checked path would be invisible to a report reading a run that
    # could not open the index, which is the case that most needs a sentence.
    assert overall["gold_doc_unreturnable"] is None, overall
    assert overall["gold_doc_collections"] is None, overall
    for name in emitted:
        assert f"`{name}`" in TEXT, f"skill does not name the field the writer emits: {name}"


def test_the_skill_reports_the_finding_without_touching_the_gold_set():
    """#1599's instruction half, scoped to its own section so a mention in
    `## Notes` cannot stand in for the report step saying it.

    The half that matters most is the prohibition: an `unreturnable` count goes to
    zero by registering the collection, by re-pointing the labels onto indexed
    copies, or by deleting the queries — and only the first two are fixes. The other
    two raise `doc_hit_rate` with retrieval standing still, so the report step has to
    say out loud that it is not the one to make that move.
    """
    body = section("Which gold the deployed collections cannot return")
    low = body.lower()
    assert "never means editing the gold set" in low, body[:400]
    assert "person's" in body, body[:400]
    assert "no verdict" in body, body[:400]
    # Both of the two moves that legitimately end the finding are named, so a reader
    # is told what is being waited on rather than that something is broken.
    assert "register" in low and "re-point" in low, body[:500]


# ── #3800: a figure quoted without its window is a claim about the corpus ─────

def test_step_four_windows_the_figures_that_retired_the_delta_rule():
    """#3800: the bullet that retired `|Δ| > 0.05` carried its two figures as a
    property of "the shipped baselines", but both were measured over ONE bounded
    series — the 2026-09-04 .. 2026-09-17 window of 12 transitions at n=20 that
    `scripts/eval_trend_stats.py` names in its own module docstring and backlog
    #608 audited: there the largest discordance on any binary leg is two queries
    (`doc_hit` 09-08 -> 09-09, `b=2 c=0`, exact McNemar p = 0.500) and the power to
    detect a 0.10 paired change is 0.011.

    The skill's copy is the only place the window was dropped, and dropping it
    silently turned a bounded measurement into a claim about a corpus that keeps
    growing. Nine more weeks of baselines arrived underneath the sentence, and
    `scripts/eval_trend_stats.py --days 10` re-run on 2026-11-05 prints a largest
    single-leg discordance above two queries and a power figure far above 0.011,
    because its `n` is the joined paired-query count of whatever window it was
    pointed at. The retirement is not in question — the leg carrying that larger
    discordance still does not reject H0, which is the bullet's own conclusion with
    more data behind it — so what is fixed here is the window, not the rule.

    Hence the second half of this node: no rolling-window constant may take the
    number's place either. A maximum-discordance figure over a rolling window moves
    every night, so Step 4 may carry either a figure whose series is named or a
    pointer to the line the audit printed with the date it was run — the rule the
    bullet two above this one already states ("Quote it with the date it was run;
    the corpus is live and the number moves"). The node exists because that rule
    was violated two bullets below where it was written.
    """
    body = section("Step 4")
    # Whitespace-normalised: the offending phrase was wrapped across two lines, so
    # a literal grep for it returns nothing and reads as a passing check.
    flat = " ".join(body.split())
    assert "across the shipped baselines" not in flat, (
        "the unwindowed claim is back: these figures are a property of one bounded "
        "series, not of a corpus that keeps growing"
    )

    bullet_m = re.search(r"^- \*\*At n=20.*?(?=\n- |\n\n|\Z)", body,
                         re.MULTILINE | re.DOTALL)
    assert bullet_m, "Step 4 no longer carries the bullet that retires the 0.05 rule"
    bullet = bullet_m.group(0)
    stated = " ".join(bullet.split())

    # The window, named in the same sentence as the figures it bounds.
    for marker in ("2026-09-04", "2026-09-17", "12 transitions"):
        assert marker in stated, f"the retirement bullet lost its measured series: {marker!r}"
    window_at = stated.index("2026-09-04")
    # Both stale figures are governed by it: each is stated AFTER the window is
    # named, inside the same bullet, so neither reads as a property of the corpus.
    for figure in ("largest discordance", "power to detect a 0.10"):
        at = stated.find(figure)
        assert at > window_at, f"{figure!r} is stated ahead of (or absent from) its window"
    for figure in ("two queries", "0.500", "0.011"):
        assert figure in stated, f"the figure {figure!r} no longer sits inside the window"

    # No rolling-window constant in the figures' place. `16` covers the clause's
    # `up to 16`; both name one night's --days reading and move nightly.
    for banned in ("16", "35/"):
        assert banned not in body, f"{banned!r} is a rolling-window constant inside Step 4"

    # The retirement conclusion survived the re-wording, word for word.
    for kept in ("resolution limit", "not a threshold", "pre-#608", "Do not reintroduce it"):
        assert kept in bullet, f"the retirement conclusion lost {kept!r}"


def test_the_ruling_that_the_ratio_is_not_the_ruler_is_written_and_the_old_wording_is_gone():
    """#4821's prose half: the two strings that decide what a reporter is told to DO with a
    normalized ratio, pinned on the file read at the moment of that decision.

    #4640's ruling is an instruction, not a measurement — the gold-side surrogate stays a
    menu-recall floor, so a position on it does not rank the work — and an instruction that
    lives only in a closed item's text is a claim nobody re-derives. Its opposite was still
    being printed by `eval/run_eval.py` until #4821: a report line telling the reporter to
    "read the normalized gap, not the raw", so the skill and the runner disagreed on the same
    page, one saying the ratio may not be the priority input and the other naming the gap to
    read. The retired sentence is therefore pinned ABSENT in the same breath the surviving one
    is pinned present, and the pair fails together if either half rots.

    #4900 is that disagreement's other side, on the page: landing `40ed482ce` gave the runner a
    machine-readable over-ceiling marker — `summary.overall`'s `ceiling_breach` dict, keyed by
    metric (`CEILING_BREACH_KEY` at `eval/run_eval.py:3959`, written at `:3979`) — while the
    skill still asserted that no such marker rides beside the ratio. A denial of shipped
    behaviour is the same defect as the retired instruction with the opposite sign, because the
    page is read every night and nothing re-derives it, so the dict's presence is pinned in the
    same breath its denial is pinned absent. The dict is a STATE, so nothing here asks the page
    to read it as a threshold: the four flattened asserts that follow pin #4640's two ruling
    sentences, the dict's address inside `summary.overall`, and the state-not-threshold wording
    surviving the edit that added the dict. They read a whitespace-flattened `SKILL_MAIN`
    because the page wraps at ~90 columns and each of those strings sits across a line break, at
    HEAD and after.

    Asserted over `SKILL_MAIN`, not `TEXT`, for the #4060 reason in both directions: `TEXT`
    unions the four siblings, so a presence claim would still read true if a `#4299`-style
    spill moved the clause out of the main file, and an absence claim over the union could be
    satisfied by the retired wording sitting in a sibling. Two files between them leave the
    retired instruction nowhere in this tree: the runner's copy of it is pinned absent by
    `tests/test_eval_ceiling_fields.py::test_the_ambiguous_band_points_at_the_raw_rate_and_not_at_the_ratio`.
    """
    assert "menu-recall floor" in SKILL_MAIN, (
        "#4640's ruling is that the surrogate is a menu-recall floor, NOT an upper bound on "
        "retrieval. If that phrase left SKILL.md, a published ratio has no written "
        "interpretation and a reader is back to arithmetic — which is how #2014's 1.28 was "
        "read as retrieval above its ceiling")
    assert "re-prioritized against the normalized gap" not in SKILL_MAIN, (
        "the retired instruction is back in the main file: it made the normalized gap the "
        "thing to re-prioritize against, which #4640 ruled out while `ceiling.kind` is "
        "gold_label_surrogate")
    assert "ceiling_breach" in SKILL_MAIN, (
        "#4821 landed the over-ceiling marker (`40ed482ce`, `CEILING_BREACH_KEY` at "
        "`eval/run_eval.py:3959`) and the page denies it exists. A false denial is the same "
        "defect as the retired instruction above: the nightly trusts the page it reads, and "
        "this one told it no reader could tell a ratio above its ceiling from an ordinary one")
    assert "no over-ceiling marker beside it" not in SKILL_MAIN, (
        "the denial is back: the runner has published `summary.overall`'s `ceiling_breach` "
        "dict since `40ed482ce`, so the sentence is false as written")
    flat = " ".join(SKILL_MAIN.split())
    assert ("**No gate may compare a `*_normalized` value while `ceiling.kind` is "
            "`gold_label_surrogate`**") in flat, (
        "#4640's prohibition is the ruling #4900's new sentence had to leave standing: the "
        "dict names which published ratios came from `score > ceiling`, and names nothing "
        "about what to do about it")
    assert "never an input to a decision" in flat, (
        "the ratio's quota-only status lost its wording, which is the half that keeps a "
        "machine-readable breach from becoming a gate input")
    assert "`summary.overall`'s `ceiling_breach` dict" in flat, (
        "the page no longer says where the breach is published — `summary.overall`, beside "
        "`ceiling_notes` — so the presence claim above is a bare token")
    assert "never a threshold" in flat, (
        "the new wording reads as a decision input: `eval/run_eval.py:3954`'s own comment is "
        "that the dict is a STATE, never a threshold, while the ceiling's `kind` is "
        "`gold_label_surrogate`")


# ── #4192: the section span spans the FOLDER, and keeps both its boundaries ────
#
# The three nodes below grade `tests/skill_folder.py` through this module's own reader, on
# a skill folder built in `tmp_path` — never on the live vault, which today holds one file
# and therefore cannot show a sibling being read at all. Each of the three is the failure a
# simpler widening would have allowed: (1) a sibling's prose never reaching the section that
# owns it, (2) somebody else's prose reaching it, (3) a heading that only a sibling has
# reading as a section the nightly can follow.

#: A `SKILL.md` in the shape a spill leaves behind: every heading present, its own prose
#: thin, `## Notes` carrying something no other section may borrow.
_SPILL_MAIN = """# retrieval-eval

## Step 3: Test each night-over-night move
Spilled-to-sibling marker: only the pointer line survived here.

## Step 4: Report
A pointer line here too; the prose moved out.

## Notes
Notes-only marker: never a substitute for a step.
"""

#: The sibling half of the spill: the SAME `## Step 3` heading, carrying the prose that
#: moved out of `SKILL.md`.
_SPILL_SIBLING = """## Step 3: Test each night-over-night move
The interval excludes zero, and `unpaired-drift-unknown` is the fallback label.
"""

#: A second spilled section, whose prose must stay inside Step 4's span: `[SILENT]` is a
#: token Step 4 owns and Step 3 must never be allowed to borrow.
_SPILL_SIBLING_STEP4 = """## Step 4: Report
Never answer [SILENT] here.
"""


def _spilled_folder(tmp_path: Path, siblings: dict[str, str]) -> Path:
    """Build `skills/retrieval-eval/SKILL.md` plus the named siblings under `tmp_path`."""
    folder = tmp_path / "skills" / "retrieval-eval"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(_SPILL_MAIN, encoding="utf-8")
    for name, body in siblings.items():
        (folder / name).write_text(body, encoding="utf-8")
    return folder


def test_a_spilled_section_reads_its_keywords_from_the_sibling_that_carries_them(
        tmp_path, monkeypatch):
    """Clause 1: `section()` returns the folder's text for a heading, not one file's.

    `unpaired-drift-unknown` exists only in the sibling's copy of `## Step 3`, which is
    exactly what #4190's spill produces: the heading and a pointer stay in `SKILL.md`, the
    sentence moves. The node reaches the folder through `LLOYD_VAULT`, so the path it grades
    is the path this module resolves at import, and the last two lines run the real
    `section()` with this module pointed at that folder — the delegation from `section()` to
    `_section()` is itself part of what clause 1 asks for.
    """
    monkeypatch.setenv("LLOYD_VAULT", str(tmp_path))
    folder = _spilled_folder(tmp_path, {"step3-detail.md": _SPILL_SIBLING})
    assert folder == _vault_skill_dir(), (
        "LLOYD_VAULT is not the knob the module reads, so nothing below grades it")

    main, union = disk_skill_folder(folder)
    assert "unpaired-drift-unknown" not in main
    # The invariant the two `TEXT[TEXT.index(...) : …]` reads above depend on. It is NOT
    # that `union` starts with `SKILL.md` — splicing into the middle of a section breaks
    # that, and an assert written on the assumption would fail on the first real spill. It
    # is that a sibling's prose lands INSIDE the region its heading owns: a slice taken
    # between two of `SKILL.md`'s own headings still bounds that section, now holding both
    # files' prose for it and nothing from any other.
    step3_slice = union[union.index("## Step 3"):union.index("## Step 4")]
    assert "Spilled-to-sibling marker" in step3_slice, step3_slice
    assert "unpaired-drift-unknown" in step3_slice, step3_slice
    assert "Notes-only marker" not in step3_slice, step3_slice
    assert "unpaired-drift-unknown" in _section(main, union, "SKILL.md", "Step 3")

    monkeypatch.setitem(globals(), "SKILL_MAIN", main)
    monkeypatch.setitem(globals(), "TEXT", union)
    assert "unpaired-drift-unknown" in section("Step 3")


def test_a_keyword_under_the_wrong_heading_in_a_sibling_still_fails_the_section(tmp_path):
    """Clause 2: the widening keeps the bound `section()`'s docstring names its reason for.

    Both directions are graded, because concatenating the files instead of splicing them
    section by section would pass both: `step4-detail.md`'s prose must not stand in for
    Step 3's while `step3-detail.md`'s does arrive, and `SKILL.md`'s own `## Notes` prose —
    the original 09-09 failure the docstring describes — must not either.
    """
    folder = _spilled_folder(tmp_path, {"step3-detail.md": _SPILL_SIBLING,
                                        "step4-detail.md": _SPILL_SIBLING_STEP4})
    main, union = disk_skill_folder(folder)
    step3 = _section(main, union, "SKILL.md", "Step 3")
    assert "excludes zero" in step3, (
        "the sibling's Step 3 prose did not arrive in Step 3's span: the union is not "
        "being spliced under the shared heading")
    assert "[SILENT]" not in step3, (
        "Step 4's prose from a sibling reached Step 3 — a concatenated union")
    assert "Notes-only marker" not in step3, (
        "`## Notes` prose reached Step 3 again, which is the failure `section()` was "
        "written to refuse")
    assert "[SILENT]" in _section(main, union, "SKILL.md", "Step 4"), (
        "the sibling's prose went nowhere: Step 4's own span is where it belongs")


def test_a_heading_only_a_sibling_carries_is_still_a_missing_section(tmp_path):
    """Clause 3: existence stays a claim about `SKILL.md` alone.

    A nightly told to run `SKILL.md` cannot follow a heading that page does not have, so the
    union is not allowed to answer for it. `Step 9` is still visible in the whole-file text
    — a spilled section's prose does not vanish from the file-level assertions — and is still
    the `no section headed …` failure from a section-scoped one.
    """
    folder = _spilled_folder(tmp_path, {"step9-detail.md":
                                        "## Step 9: Ghost section\nOnly a sibling has this.\n"})
    main, union = disk_skill_folder(folder)
    assert "Ghost section" in union, "the sibling's prose vanished from the whole-file text"
    with pytest.raises(AssertionError, match="no section headed 'Step 9'"):
        _section(main, union, str(folder / "SKILL.md"), "Step 9")


# ── #4702: the document leg's paraphrase-invariance arm ──────────────────────────
#: `doc_hit_paraphrase` publishes into the same `summary.overall` as `doc_hit_rate`, and a
#: reader who takes it for a second reading of the same 88 queries has been told to by
#: whichever page they read. The two claims this pins are the two that page can get wrong:
#: WHICH QUERIES the rate divides (its own `doc_hit_paraphrase_n`, not the interval's
#: `ci95.doc_hit_rate.n`, and not the 88 that number carries), and WHETHER ANYTHING GATES
#: on it (nothing does, and nothing may until it has an independent series, the rule
#: #4399's `skill_hit_at_1` published under). The mechanism — one extra same-params
#: recall through the resolver pose A uses, no new scorer — is pinned by
#: `tests/test_paraphrase_invariance_arm.py`, and the zero-content-overlap rule an authored
#: pair is held to by `tests/test_eval_corpus_guard.py`; what the key is NOT allowed to
#: become is a documentation claim, and so lives here.


def test_the_arm_row_names_its_own_n_and_not_the_documents_leg_interval():
    """The table is the only place a reader learns an `n` column's meaning, and two of its
    rows carry the word `n` from different populations.

    `ci95.doc_hit_rate.n` is the document leg's gold-bearing subset; the arm divides the
    paraphrase-bearing subset, so its row has to refuse the adjacent cell out loud. A row
    that merely printed `doc_hit_paraphrase_n` without the refusal would still leave the
    reader to infer that the column above it is not the column beside it — which is the
    mistake #1600 was written to make impossible.
    """
    assert "| `doc_hit_rate` | `ci95.doc_hit_rate.n` | `expected.docs` non-empty |" in SKILL_MAIN, (
        "`doc_hit_rate`'s row moved or re-worded: the arm's row is defined as the row beside it")
    assert ("| `doc_hit_paraphrase` | **`doc_hit_paraphrase_n`, NOT `ci95.doc_hit_rate.n`** |"
            in SKILL_MAIN), (
        "the arm has no row in the denominator table, or its row stopped naming its own n")


def test_the_page_that_publishes_the_key_says_what_it_may_never_be_read_as():
    """Three claims about the arm, all on `SKILL.md` itself rather than a sibling.

    They are there because they are read-time rulings, not history: a nightly that reports
    the figure has to know, on the page it is running, that the key is report-only, that it
    is incomparable across its own introduction, and that the masked-pose 0.108 is a third
    denominator and not a reading of it. The 2026-09-23 rule (#1294: no metric compares
    across a corpus change) and #4399's `skill_hit_at_1` precedent are named because the
    arm claims to follow both.
    """
    for frag, why in (
        ("### The paraphrase-invariance arm", "the arm has no section to be read from"),
        ("report-only", "the page stopped saying nothing gates on the key"),
        ("incomparable across its own introduction",
         "the no-comparison-across-introduction rule left the page"),
        ("`doc_hit_paraphrase_n`", "the page stopped naming the arm's denominator"),
        ("paraphrase-invariance-arm.md", "the sibling the arm's detail lives in is unlinked"),
    ):
        assert frag in SKILL_MAIN, f"{why}: {frag!r}"


def test_the_gate_list_did_not_pick_up_the_new_key():
    """Report-only is a fact about a tuple in another module, not about a sentence.

    The skill page says the arm gates nothing, and prose can say that while a promotion
    verdict quietly moves on the number. The only thing that makes a key gate something is
    `workers/sources/automod_regression.py`'s closed `ARMED_METRICS` — the seven keys the
    regression runner compares across a promotion — and the narrower `FACT_LAYER_METRICS`,
    the three the counterfactual leg alone may check. Both are asserted as imported values,
    because reading the tuples is the boundary the artifact actually crosses: `eval/run_eval.py`
    writes `summary.overall`, the runner reads it, and a key in neither tuple cannot reach a
    verdict whatever its name. #4399's `skill_hit_at_1` ruling is the precedent the arm
    inherits: report the value until it has a series of its own.
    """
    from workers.sources import automod_regression as _gate

    assert "doc_hit_paraphrase" not in _gate.ARMED_METRICS, (
        f"the arm was enrolled in the promotion gate's armed list ({_gate.ARMED_METRICS}), "
        "which #4399's report-only precedent forbids until it has an independent series")
    assert "doc_hit_paraphrase" not in _gate.FACT_LAYER_METRICS, (
        f"the arm was enrolled in the counterfactual leg's fact-layer allowlist "
        f"({_gate.FACT_LAYER_METRICS}); its verdict is a document-leg answer")
    assert "doc_hit_rate" in _gate.ARMED_METRICS, (
        "`doc_hit_rate` left the armed list, so the two exclusions above prove nothing about "
        "the arm — the exclusion only means something beside the key the gate does compare")
    # And the page has to say it too, in the section a nightly report is written from.
    assert "out of the metrics the automod regression gate compares" in SKILL_MAIN, (
        "the page stopped telling a reader that a key outside the armed list is what "
        "report-only means here, so the code ruling above has no prose neighbour to find")


def test_the_key_is_out_of_both_denominator_tables_in_the_trees_that_read_them():
    """`GOLD_BEARING_LEGS` is restated in two files, and enrolling the arm in either re-bases
    its rate onto the document leg's gold-bearing subset.

    Read as source text, not as imports, because clause 5 of #4702 is about the two
    published tables: `eval/run_eval.py` writes the artifact, and `scripts/eval_trend_stats.py`
    re-defines a rate's denominator independently while reading it (#1600). `doc_hit_rate`'s
    entry is asserted present in both so this node cannot pass by the tables emptying.
    """
    for rel in ("eval/run_eval.py", "scripts/eval_trend_stats.py"):
        src = (ROOT / rel).read_text()
        assert "GOLD_BEARING_LEGS = {" in src, f"{rel} no longer restates the table"
        table = src.split("GOLD_BEARING_LEGS = {", 1)[1].split("\n}", 1)[0]
        assert "doc_hit_paraphrase" not in table, f"{rel} enrolled the arm in the denominator table"
        assert '"doc_hit_rate": "docs"' in table, f"{rel} lost the doc-leg row the arm stands beside"


def test_the_page_prints_the_gold_leakage_line_the_skill_quotes_byte_for_byte(capsys):
    """#4701 clause 5: the run prints exactly one leakage line, under `gold_docs`, spelled
    as Step 1 spells it.

    Two failure modes and this node separates them. The skill's Step 1 carries the required
    output shape — `gold_leakage` beside `mean=`, `all_terms=`, `below_0.40=` and a
    `n=x/y` — because the nightly reporter reads the page, not the JSON; a run that stops
    printing it leaves the skill instructing a line nobody writes, and a run that renames a
    label leaves the skill looking for one that is not there. That is #696's failure mode
    ("a report told to quote `confidence` while eval/run_eval.py writes `ci` quotes
    nothing") aimed at a printed line rather than a field, so the comparison is byte for
    byte against the skill's own text rather than a shape this test wrote.

    The numbers come OUT of the quoted line and go back in as the fixture's `overall`, which
    is why no value is duplicated here: a re-authored example in the skill moves the fixture
    with it, and the only thing left to fail on is the formatting — label width, the two
    spaces between fields, the `%.3f` on the mean, the `n=<resolved>/<scored>` pair.

    Exactly one line, and directly below `gold_docs`: the skill says "one line under
    `gold_docs`", and a second leakage line would put two numbers with the same name in the
    morning note over different denominators, which is the thing #1663 removed the
    `gold_bearing` companion for.
    """
    import sys
    sys.path.insert(0, str(ROOT))
    import eval.run_eval as ev

    # `SKILL_MAIN` is the main file's own text and not the sibling-joined `TEXT`: Step 1 is
    # the step the run executes, and `disk_skill_folder` splices every sibling in, so a
    # quoted example inside a dated sibling would satisfy this node while Step 1 said
    # something else.
    skill = SKILL_MAIN
    quoted = [ln for ln in skill.splitlines()
              if ln.startswith("  gold_leakage") and "mean=" in ln]
    assert len(quoted) == 1, (
        f"Step 1 must quote exactly one required `gold_leakage` output line, found "
        f"{len(quoted)}: {quoted} — with none, this node checks nothing; with two, the "
        "run cannot print both")

    numbers = re.search(
        r"mean=(?P<mean>[\d.]+)\s+all_terms=(?P<all>\d+)\s+"
        r"below_0\.40=(?P<below>\d+)\s+n=(?P<n>\d+)/(?P<total>\d+)", quoted[0])
    assert numbers, (
        f"the quoted line does not carry all four figures the skill names: {quoted[0]!r}")
    overall = {"n_queries": int(numbers["total"]),
               "gold_leakage_n": int(numbers["n"]),
               "gold_query_gold_doc_overlap_mean": float(numbers["mean"]),
               "gold_all_terms_present_count": int(numbers["all"]),
               "gold_overlap_below_040_count": int(numbers["below"])}

    record = {"id": "q", "query": "which note records the nightly retrieval eval",
              "category": "single", "latency_ms": 1.0, "error": None,
              "expected": {"entities": [], "docs": ["knowledge/x.md"]},
              "scoring": {"entity_hit": False, "doc_hit": True, "entity_recall": None,
                          "doc_recall": 1.0, "rr_doc": 1.0, "ndcg10": 1.0,
                          "first_doc_rank": 1, "fact_entity_recall": None}}
    summary = ev.summarize([record])
    summary["overall"].update(overall)
    ev.print_table([record], summary)
    page = capsys.readouterr().out.splitlines()

    emitted = [i for i, ln in enumerate(page) if ln.startswith("  gold_leakage")]
    assert len(emitted) == 1, (
        f"the page must carry exactly one leakage line, got {len(emitted)}: "
        f"{[page[i] for i in emitted]}")
    gold_docs = [i for i, ln in enumerate(page) if ln.startswith("  gold_docs ")]
    assert gold_docs and emitted[0] == gold_docs[0] + 1, (
        f"the leakage line is not the one line under `gold_docs` that Step 1 describes "
        f"(gold_docs at {gold_docs}, gold_leakage at {emitted[0]})")
    assert page[emitted[0]] == quoted[0], (
        f"the printed line and the line the skill quotes are not the same bytes:\n"
        f"  printed: {page[emitted[0]]!r}\n  quoted:  {quoted[0]!r}")


def test_the_skill_quotes_both_arm_spellings_character_for_character():
    """Clause 4 (#4715): the 'exact, spaces included' sentence is enforced, not asserted.

    `SKILL.md`'s `--skill-arm` paragraph says the arm line "is exact, spaces included" and then
    quotes two spellings — the scored one with its two spaces before `(hit@1`, and
    `skill arm: skill=absent (<why>)`. Until now nothing compared those bytes to anything:
    `grep -rn "spaces included" tests/` found one unrelated hit, and the literal inside
    `tests/test_eval_skill_arm.py` compares a copy against itself. So the sentence was a claim
    about a seam, and the seam was free to move — #4715 is the proof, since it appends a tail to
    the absent spelling and a skill that had quoted the OLD full line would then be quoting a
    line nobody prints.

    The comparison runs the shipped `skill_arm_line` over a fixture `overall` for the scored
    spelling, and reads the absent spelling out of the same function with the key nulled, so
    neither side is a string this test wrote. The skill's absent quote carries `<why>` where the
    code carries the note, so that span is aligned before the bytes are compared.
    """
    # Checkable from this file alone, no diff to read: `grep -n "skill arm: skill="
    # eval/run_eval.py` lands on `skill_arm_line`'s two format strings — the absent one at the
    # `return` that ends the streak branch, the scored one on the `return` below it, which
    # carries the two spaces before `(hit@1` — and the same grep in
    # `~/obsidian/skills/retrieval-eval/` lands on the quoted spellings: `SKILL.md` quotes the
    # scored line and the `(<why>)` form, `label-agreement-history.md` quotes the ESCALATED
    # line. Run it with `pytest tests/test_retrieval_eval_skill_ci_contract.py -k
    # both_arm_spellings`: one node, no GPU, and it skips only when the vault skill is absent.
    import eval.run_eval as ev

    printed_scored = ev.skill_arm_line({ev.SKILL_ARM_KEY: 0.7222,
                                        ev.SKILL_ARM_LABELLED_KEY: 54,
                                        ev.SKILL_ARM_NAME_KEY: "tool_embed_w2"})
    printed_absent = ev.skill_arm_line({ev.SKILL_ARM_KEY: None,
                                        ev.SKILL_ARM_NOTE_KEY: "<why>"})
    quoted = re.findall(r"`( +skill arm: skill=[^`\n]*)`", TEXT)
    assert len(quoted) == 2, (
        f"the paragraph must quote both spellings, found {len(quoted)}: {quoted}")
    q_scored, q_absent = quoted
    assert q_scored == printed_scored, (
        f"the scored quote and the printed line are not the same bytes:\n"
        f"  quoted:  {q_scored!r}\n  printed: {printed_scored!r}")
    assert q_absent == printed_absent, (
        f"the absent quote and the printed line are not the same bytes where the note is "
        f"placeholdered:\n  quoted:  {q_absent!r}\n  printed: {printed_absent!r}")
    # The tail #4715 appends must live OUTSIDE the quoted span, or the skill would be quoting a
    # line nobody prints from the second absent night onward.
    escalated = ev.skill_arm_line({ev.SKILL_ARM_KEY: None, ev.SKILL_ARM_NOTE_KEY: "<why>",
                                   "skill_arm_absent_streak": 2})
    assert escalated.startswith(q_absent), (escalated, q_absent)
    assert escalated != q_absent, "streak 2 must add something"
    # The runbook sibling quotes the ESCALATED line in a fenced block; it must be the bytes the
    # code prints at streak 2, or the recovery section instructs a line nobody writes.
    escalated_block = [ln for ln in TEXT.splitlines()
                       if ln.startswith("         skill arm: skill=absent (")]
    assert len(escalated_block) == 1, escalated_block
    assert escalated_block[0] == escalated, (
        f"the sibling's fenced escalation and the printed line differ:\n"
        f"  runbook: {escalated_block[0]!r}\n  printed: {escalated!r}")
    # And the sentence that claims all this is still in the file, or this node grades nothing.
    assert "exact, spaces included" in TEXT, (
        "the skill no longer claims the quote is exact, so this node has no claim to enforce")


#: The two framings #4715 retires, and the two facts that replaced them. Both surfaces —
#: the skill's `--skill-arm` paragraph and the comment block above `SKILL_ARM_KEY` in
#: `eval/run_eval.py` — carried them, and the code twin is why this file, which already
#: reads the vault, is the one that grades the pair.
ARM_WATCH_DISCHARGED_AT = "2026-11-26..29"
ARM_COST_MEASURED = "18.9 s"
#: Every wording that presents the watch or the timing check as owed NOW. #4399 owed leg 2 was
#: the watch ("two nightly runs are watched … until then nothing may gate on it", at
#: `eval/run_eval.py:2531-2532` at triage) and leg 3 the cost ("~150 ms-per-turn … the live
#: timing check is what #4399 owes after landing", at `SKILL.md:87-88`).
#:
#: Deliberately absent: "two nightly points". `label-agreement-history.md` says "#4399 step 6
#: asked for two nightly points before the number counted as a trend line. There are four —",
#: which is the retirement itself, in the past tense; a ban on the words would go red on the
#: sentence that closes the claim. What makes that sentence history is its past-tense verb, so
#: the node checks for that instead of banning the noun phrase.
ARM_OWED_FRAMINGS = ("owes after landing", "~150 ms",
                     "two nightly runs are watched", "until then nothing may gate on it")


def test_the_arm_watch_and_cost_are_stated_as_settled_not_owed():
    """Clause 3 (#4715): nothing published still calls #4399's watch or its timing check owed.

    Two sentences said the arm was provisional. The skill's paragraph said the number stayed
    outside the gate's metrics "**until it has two nightly points**", and said its embed cost
    "is not priced by the ceiling above — the live timing check is what #4399 owes after
    landing". Both were ruled discharged by the owed-check pass of 2026-11-29
    (`20261129_155022_owedcheck_34e2`), and the measurement behind each is in the artifacts
    that pass names: `nightly-20261126/27/28/29-*.json` each carry `skill_hit_at_1` 0.7222
    over `skill_arm_labelled_turns` 54 — four points, not the two the watch asked for — and
    the whole 54-turn labelled corpus cost **18.9 s** of wall clock, measured 2026-11-29,
    against the ~150 ms-per-turn figure the paragraph had carried as unpriced.

    #4715 re-typed them in place (vault commit `501e4eb2d`) and re-typed the code twin the
    item did not name, because a retired claim that survives in a comment is a claim that
    stays published. The re-type had to fit: `scripts/automod/vault_round.py`'s
    `SKILL_BODY_CHAR_CAP` is 12,000 and this page's body by that module's own
    `_skill_desc_and_body` is over it (61,953 chars on disk after the edit, 61,965 before),
    so the land-time refuse predicate `new_body > CAP and new_body > old_body` fires on any
    growth — the paragraph had to come out net-neutral or shorter, and came out 12 chars
    shorter. Verify: `pytest tests/test_retrieval_eval_skill_ci_contract.py -k
    watch_and_cost_are_stated_as_settled`.
    """
    import subprocess

    from scripts.automod.vault_round import SKILL_BODY_CHAR_CAP, _skill_desc_and_body

    def _sentences(text: str) -> list[str]:
        return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]

    # ── the skill's paragraph states both facts as settled ──────────────────────────
    cost_main = [s for s in _sentences(SKILL_MAIN) if ARM_COST_MEASURED in s]
    assert len(cost_main) == 1, (
        f"`SKILL.md` — the page the nightly is told to run — must state the arm's cost as "
        f"measured exactly once; found {len(cost_main)}: {cost_main}")
    # The runbook sibling restates the same figure with the nightly beside it, so the rule over
    # the whole folder is not "once" but "never without its denominator and its date".
    cost = [s for s in _sentences(TEXT) if ARM_COST_MEASURED in s]
    for sentence in cost:
        flat = " ".join(sentence.split())
        assert "54" in flat and "2026-11-29" in flat, (
            f"a stated cost with no denominator and date: {flat!r}")
    # "two nightly points" survives only as the thing that was asked for, and only there.
    asked = [s for s in _sentences(TEXT) if "two nightly points" in s]
    assert len(asked) == 1 and "asked for" in asked[0], (
        f"the retired watch must appear only as history — found {asked}")
    watch = [s for s in _sentences(TEXT) if "discharged" in s.lower()]
    assert len(watch) == 1, (
        f"the paragraph must state #4399's watch as discharged, exactly once — found "
        f"{len(watch)}: {watch}")
    assert "four nightly points" in watch[0] and ARM_WATCH_DISCHARGED_AT in watch[0], (
        f"the discharge sentence must name the four points it rests on: {watch[0]!r}")

    # ── and neither surface still says owed ─────────────────────────────────────────
    for framing in ARM_OWED_FRAMINGS:
        assert framing not in TEXT, (
            f"{framing!r} is back in the skill folder the nightly reads ({SKILL.parent}): "
            "#4399 owed legs 2 and 3 were settled on 2026-11-29 on four points at 0.7222 "
            "over 54 turns and 18.9 s measured, so this wording is a claim that work is "
            "still owed when it is not")

    # ── the code twin: the comment block above `SKILL_ARM_KEY` ─────────────────────
    lines = (ROOT / "eval" / "run_eval.py").read_text(encoding="utf-8").splitlines()
    # The constant's NAME, not its value: `ev.SKILL_ARM_KEY` is the string the artifact keys
    # on ("skill_hit_at_1"), which is not what the assignment line starts with.
    declares = [k for k, ln in enumerate(lines) if ln.startswith("SKILL_ARM_KEY = ")]
    assert len(declares) == 1, (
        f"expected one `SKILL_ARM_KEY = ` declaration in eval/run_eval.py, found {declares} — "
        "with no single assignment there is no comment block above it to read")
    at = declares[0]
    start = at
    while start > 0 and lines[start - 1].startswith("#"):
        start -= 1
    block = "\n".join(lines[start:at])
    assert "DISCHARGED" in block and ARM_WATCH_DISCHARGED_AT in block, (
        "the comment block above SKILL_ARM_KEY no longer records the watch as discharged, "
        "so the code is the one surface still publishing the retired claim")
    for framing in ARM_OWED_FRAMINGS:
        assert framing not in block, (
            f"{framing!r} is back above `SKILL_ARM_KEY = ` at eval/run_eval.py:{at + 1}")
    # 27 lines, which is what the re-type preserved: `SKILL_ARM_KEY` sits above the
    # `architecture/autonomy-jobs.md` line citations that
    # `tests/test_eval_ceiling_fields.py::CITED_PROSE_LINES` reads by number (128 / 2844 /
    # 3097), so one added comment line moves two of them and the growth pin with them.
    assert at - start == 27, (
        f"the block above SKILL_ARM_KEY is {at - start} lines, not the 27 it was re-typed "
        "into; the item's line-for-line rule is what keeps the cited line numbers below it "
        "reading true")

    # ── the size ceiling the re-type had to respect, and the delta it posted ────────
    body_chars = _skill_desc_and_body((SKILL.parent / "SKILL.md")
                                      .read_text(encoding="utf-8"))[1]
    assert body_chars > SKILL_BODY_CHAR_CAP, (
        f"this page's body is {body_chars} chars against a cap of "
        f"{SKILL_BODY_CHAR_CAP}; the growth refusal at land time is armed only while it is "
        "over, and if that stops being true the paragraph is free to grow again")
    top = subprocess.run(["git", "-C", str(SKILL.parent), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode:
        pytest.skip(f"{SKILL.parent} is not in a git work tree, so the char delta of the "
                    "#4715 edit cannot be read here — the cap leg above is the live guard")
    # Resolve both sides before asking how they relate. Under the gate's `isolate_home` a
    # round home is a symlink farm (`<round>/home/obsidian -> /home/<user>/obsidian`), so the
    # folder arrives through the link while git reports the PHYSICAL toplevel:
    # `Path.relative_to` raised `ValueError: '…/SM_20261130_093914/home/obsidian/skills/…' is
    # not in the subpath of '/home/alansrobotlab/obsidian'` in this node's first gate run
    # (tests rung, 2026-11-30), and a node that crashes where it should grade is worse than
    # the missing pin it replaced. Resolved, the two are the same tree and the leg runs.
    root = Path(top.stdout.strip()).resolve()
    here = SKILL.parent.resolve()
    rel = os.path.relpath(str(here), str(root))
    if rel.startswith(".."):
        pytest.skip(f"{here} is not under the git root {root}, so this is a fixture folder "
                    "rather than the vault — the cap leg above is the live guard here")
    rel = f"{rel}/SKILL.md" if rel != "." else "SKILL.md"
    sha = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%H",
                          "--grep", "#4715", "--", rel],
                         capture_output=True, text=True).stdout.strip()
    assert sha, f"no commit touching {rel} mentions #4715, so the edit was never landed"
    before, after = (_subprocess_body(root, sha, rel, parent) for parent in ("^", ""))
    assert after <= before, (
        f"the #4715 edit grew {rel} from {before} to {after} chars, on a page already over "
        f"the {SKILL_BODY_CHAR_CAP}-cap — the vault route refuses that, so it reached here "
        "by some route that does not")


def _subprocess_body(root: Path, sha: str, rel: str, parent: str) -> int:
    """Body chars of `rel` at `sha<parent>`, by the vault route's own loader."""
    import subprocess

    from scripts.automod.vault_round import _skill_desc_and_body

    proc = subprocess.run(["git", "-C", str(root), "show", f"{sha}{parent}:{rel}"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, f"`git show {sha}{parent}:{rel}` failed: {proc.stderr[:200]}"
    return _skill_desc_and_body(proc.stdout)[1]
