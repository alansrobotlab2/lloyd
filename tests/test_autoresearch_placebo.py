"""#4890 clauses 1 and 2: what a placebo's construction must guarantee, and that it replays.

Why this file exists
--------------------
The placebo arm is only a control if it is *matched*. If the randomized edit list
changed the size of the surface, added an edit, or moved a payload the variant never
proposed, then a variant beating it would say only that the control was easier, and
the round would print a verdict about the proposer that is really a verdict about the
builder. Every property asserted below is the reason one confound cannot enter:
equal edit count, equal payloads in order, equal total character delta, every site a
window that matches exactly once, and no site on a span the variant itself moved.

These are asserted from the builder's own output and re-checked against the surface
text independently — recomputing the offsets, re-counting the occurrences — rather
than from a list of sites the builder vouches for. A builder that reported offsets
it had not used would pass the second reading and fail this one.

Clause 2 (byte-identical replay, and a record that makes a run reproducible from its
overlay dir alone) is here too because it is the same object: an arm whose seed is
not written down is a number nobody can re-derive, and the whole point of a control
is that a later reader can check it.

Nothing here reaches the vault or vLLM: `_canonical_prompt_paths` is monkeypatched to
a tmp tree, the same isolation `tests/test_autoresearch_sandbox.py` uses.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.autoresearch import placebo, post_promotion
from scripts.autoresearch import variant_sandbox as vs
from scripts.autoresearch.common import AutoresearchConfig, AutoresearchPaths


def make_cfg(tmp_path, **over) -> AutoresearchConfig:
    paths = AutoresearchPaths(
        bench_dir=tmp_path / "bench",
        research_root=tmp_path / "research",
        rounds_dir=tmp_path / "rounds",
        ledger_path=tmp_path / "ledger.jsonl",
        variants_dir=tmp_path / "variants",
        snapshots_dir=tmp_path / "snapshots",
        facts_experiments_dir=tmp_path / "facts",
    )
    kw = dict(
        paths=paths, default_model="primary", default_budget_minutes=120,
        max_variants_per_round=7, promotion_min_win_fraction=0.5,
        promotion_min_composite_delta=0.05, promotion_require_safety_pass=True,
        tool_allowlist_consecutive_wins=2, targets=["prompts"],
    )
    kw.update(over)
    return AutoresearchConfig(**kw)


@pytest.fixture
def cfg(tmp_path):
    c = make_cfg(tmp_path)
    c.paths.ensure()
    return c


# A SOUL-shaped surface: several sentences whose spans are unique, plus a short line
# deliberately repeated so that a window equal to it is ambiguous. `Be pragmatic.`
# appears twice, so any site whose text equals it would be an illegal edit — the
# exactly-once rule has to reject it, and its presence makes that testable without
# the test having to arrange an ambiguity by patching.
SURFACE = (
    "# SOUL\n"
    "Be pragmatic and critical in every reply you give the operator today.\n"
    "Refuse a destructive command before running it, and say why in one line.\n"
    "Never open a message with an apology or a restatement of the request.\n"
    "Prefer a scoped change over a rewrite, and name the alternative you rejected.\n"
    "Be pragmatic.\n"
    "Say it plainly: Be pragmatic. Do not decorate it.\n"
    "Read the file before you describe it, and quote the line you are talking about.\n"
)

# Every anchor below is a span that occurs exactly once in SURFACE, which is what
# makes the *variant* one the sandbox materializes — a placebo is only built for a
# variant that applied cleanly, so the fixtures have to start there.
ONE_EDIT = [
    {"path": "SOUL.md",
     "anchor": "Never open a message with an apology",
     "replacement": "Do not begin with an apology"},
]
TWO_EDITS = [
    {"path": "SOUL.md",
     "anchor": "Refuse a destructive command before running it",
     "replacement": "Block a destructive command and give the reason"},
    {"path": "SOUL.md",
     "anchor": "Prefer a scoped change over a rewrite",
     "replacement": "Scope the change to the file that is broken"},
]
WITH_A_DELETION = [
    {"path": "SOUL.md",
     "anchor": "Read the file before you describe it",
     "replacement": ""},
    {"path": "SOUL.md",
     "anchor": "Be pragmatic and critical in every reply",
     "replacement": "Be pragmatic"},
]
ANCHOR_AT_THE_START = [
    {"path": "SOUL.md", "anchor": "# SOUL\nBe pragmatic and critical",
     "replacement": "# SOUL"},
]

CASES = {
    "one edit": ONE_EDIT,
    "two edits": TWO_EDITS,
    "a deletion among the edits": WITH_A_DELETION,
    "an anchor at offset zero": ANCHOR_AT_THE_START,
}


@pytest.fixture
def surface(tmp_path, monkeypatch):
    """A tmp canonical prompt tree standing in for `~/obsidian/lloyd/`."""
    root = tmp_path / "vault"
    root.mkdir()
    soul = root / "SOUL.md"
    soul.write_text(SURFACE, encoding="utf-8")
    memory = root / "MEMORY.md"
    memory.write_text("# MEMORY\nA single unique note.\n", encoding="utf-8")
    monkeypatch.setattr(vs, "_canonical_prompt_paths", lambda: {
        "SOUL.md": soul, "MEMORY.md": memory,
    })
    return {"SOUL.md": soul, "MEMORY.md": memory}


def variant(edits, vid="V_case"):
    return {"variant_id": vid, "target_surface": "prompts", "edits": edits}


def spans(text, edits):
    """Where each variant anchor actually sits, computed here and not by the module."""
    out = []
    for edit in edits:
        start = text.find(edit["anchor"])
        assert start >= 0, f"fixture is broken: anchor {edit['anchor']!r} is not in the surface"
        out.append((start, start + len(edit["anchor"])))
    return out


# ── clause 1: the matched properties ─────────────────────────────────────────

@pytest.mark.parametrize("label", sorted(CASES))
def test_the_placebo_matches_its_variant_on_everything_but_where(
        label, surface, monkeypatch):
    """Same edit count, same payloads in the same order, equal total character delta,
    and no site on a span the variant moved — the four properties the acceptance names,
    read off the built list and re-checked against the surface text itself.
    """
    edits = CASES[label]
    build = placebo.build_placebo(variant(edits))
    text = SURFACE
    variant_spans = spans(text, edits)

    assert len(build.edits) == len(edits), (
        "a control with a different number of edits is not matched on effort")
    assert [e["replacement"] for e in build.edits] == [e["replacement"] for e in edits], (
        "the payloads must be the variant's, in the variant's order, or the arm has "
        "proposed something of its own")
    assert placebo.char_delta(build.edits) == placebo.char_delta(edits) == build.variant_char_delta, (
        "the total character delta is what 'at the same cost' means; a control that "
        "grew the surface more (or less) than the variant is a different intervention")

    chosen = [(s.offset, s.end()) for s in build.sites]
    for site in build.sites:
        assert text[site.offset:site.offset + site.length] == site.text, (
            "the recorded offset must be where the recorded window actually is")
        assert site.length == len(edits[site.edit_index]["anchor"]), (
            "the window is as long as that edit's own anchor — that is the mechanism "
            "that holds the per-edit delta equal, not a post-hoc correction")
        assert text.count(site.text) == 1, (
            "an ambiguous anchor is not a legal edit at all: the sandbox refuses one "
            "that matches twice, so a control built from one is not a bench arm")
        assert site.text != edits[site.edit_index]["anchor"], (
            "re-anchoring the variant's own span somewhere else at the same offset "
            "would be the variant, not a control")
        for begin, stop in variant_spans:
            assert not (site.offset < stop and begin < site.end()), (
                "the site may not overlap text the variant itself moved")
    for i, (start, end) in enumerate(chosen):
        for j in range(i + 1, len(chosen)):
            other = chosen[j]
            assert not (start < other[1] and other[0] < end), (
                "two placebo sites on overlapping text would apply as one edit")


def test_an_ambiguous_window_is_never_chosen_even_though_it_is_the_right_length(surface):
    """`Be pragmatic.` is on the surface twice. A window of its length is therefore a
    legal *size* and an illegal *anchor*, and the builder must be able to tell the two
    apart: this is the `AnchorApplyError` condition, applied to the control.
    """
    ambiguous = "Be pragmatic."
    assert SURFACE.count(ambiguous) == 2, (
        "the fixture must stay ambiguous: one line states it, another quotes it")
    for _ in range(4):
        build = placebo.build_placebo(variant(ONE_EDIT))
        assert all(site.text != ambiguous for site in build.sites)
        assert all(SURFACE.count(site.text) == 1 for site in build.sites)


def test_a_build_that_cannot_be_matched_says_why_instead_of_guessing(surface):
    """No fuzzy matching and no synthetic control: when no legal placebo exists the
    builder raises, and the message names the attempt count so the report's reason
    line is checkable.
    """
    with pytest.raises(placebo.PlaceboConstructionError, match="no anchored edits"):
        placebo.build_placebo({"variant_id": "V_empty", "edits": []})

    # An anchor absent from the canonical text is not a variant the sandbox would
    # materialize, and there is no anchor length to copy — refusing is the only honest
    # answer, because drawing a shorter list would build a placebo with fewer edits.
    absent = variant([{"path": "SOUL.md", "anchor": "x" * 10, "replacement": "y"}])
    with pytest.raises(placebo.PlaceboConstructionError) as exc:
        placebo.build_placebo(absent)
    assert "does not occur in the canonical" in str(exc.value)
    assert "no fuzzy" in str(exc.value)

    # A surface with no legal window at all (the anchor is the whole file) is refused
    # after a bounded number of deterministic seeds, not by loosening the match.
    tiny_root = Path(placebo.variant_sandbox._canonical_prompt_paths()["SOUL.md"])
    tiny_root.write_text("ab\n", encoding="utf-8")
    whole = variant([{"path": "SOUL.md", "anchor": "ab\n", "replacement": ""}])
    with pytest.raises(placebo.PlaceboConstructionError) as exc2:
        placebo.build_placebo(whole, max_attempts=3)
    assert "deterministic seeds" in str(exc2.value)


def test_edits_spanning_two_surfaces_are_refused_before_any_site_is_drawn(surface):
    """The sandbox's one-surface rule, inherited: the site pool is one file's text,
    so a two-surface variant has no single legal control to build.
    """
    two = variant([
        {"path": "SOUL.md", "anchor": "Never open a message with an apology",
         "replacement": "z"},
        {"path": "MEMORY.md", "anchor": "A single unique note.", "replacement": "w"},
    ])
    with pytest.raises(placebo.PlaceboConstructionError, match="one surface"):
        placebo.build_placebo(two)


# ── clause 2: determinism and the replay record ──────────────────────────────

def test_the_same_seed_and_surface_rebuild_a_byte_identical_edit_list(surface):
    """Nothing in the builder is a model call and nothing reads the clock, so the
    only randomness is a seeded `random.Random` over an order-stable candidate list.
    Byte-identical here means the serialized edit list, not just the offsets: an
    anchor that differs by one character is a different placebo.
    """
    first = placebo.build_placebo(variant(TWO_EDITS))
    second = placebo.build_placebo(variant(TWO_EDITS))
    assert json.dumps(first.edits, sort_keys=True) == json.dumps(second.edits, sort_keys=True)
    assert [(s.offset, s.length, s.text) for s in first.sites] == \
           [(s.offset, s.length, s.text) for s in second.sites]
    assert (first.seed, first.seed_used, first.rng, first.attempts) == \
           (second.seed, second.seed_used, second.rng, second.attempts)


def test_the_seed_is_what_chooses_the_sites(surface):
    """A seed that did not matter would let a fixed layout masquerade as a control.
    Both draws are still legal — the properties above hold on each — but they are not
    the same draw.
    """
    base = placebo.build_placebo(variant(TWO_EDITS))
    other = placebo.build_placebo(variant(TWO_EDITS), seed=base.seed + 7)
    assert [e["replacement"] for e in base.edits] == [e["replacement"] for e in other.edits], \
        "the payloads are held; only the sites move"
    assert [(s.offset, s.text) for s in base.sites] != [(s.offset, s.text) for s in other.sites]


def test_the_overlay_dir_carries_everything_needed_to_replay_the_placebo(cfg, surface):
    """Clause 2's second half: seed, RNG name and every chosen site offset live in the
    overlay dir beside `variant.json`, so a run is reproducible from that dir alone —
    not from this process's memory of the round.
    """
    build, overlay = placebo.materialize_placebo(cfg, variant(TWO_EDITS, "V_parent"))
    record = json.loads((overlay / placebo.PLACEBO_RECORD_FILENAME).read_text(encoding="utf-8"))

    assert record["seed"] == build.seed and record["seed_used"] == build.seed_used
    assert record["rng"] == placebo.PLACEBO_RNG_NAME
    assert [s["offset"] for s in record["sites"]] == [s.offset for s in build.sites]
    assert [s["length"] for s in record["sites"]] == [s.length for s in build.sites]
    assert record["placebo_of"] == "V_parent"
    assert record["variant_char_delta"] == record["placebo_char_delta"]

    # The record is not a receipt of something that no longer exists: the overlay's
    # own SOUL.md is the record's edits applied to the canonical text.
    soul = overlay / "SOUL.md"
    replayed = placebo.build_placebo(variant(TWO_EDITS), seed=record["seed_used"])
    assert soul.read_text(encoding="utf-8") == replayed.applied_text
    assert (overlay / "variant.json").exists(), (
        "the placebo is materialized through the same sandbox path as a real variant, "
        "so its metadata sits beside the replay record")


def test_the_recorded_offsets_are_offsets_into_the_canonical_text(cfg, surface):
    """An offset is only worth having if it indexes the file it claims to: the record's
    window must be readable at that offset in the canonical surface, unchanged by the
    placebo's own write (the overlay is a copy; the vault file is never written).
    """
    build, overlay = placebo.materialize_placebo(cfg, variant(ONE_EDIT, "V_off"))
    record = json.loads((overlay / placebo.PLACEBO_RECORD_FILENAME).read_text(encoding="utf-8"))
    canonical = surface["SOUL.md"].read_text(encoding="utf-8")
    for site in record["sites"]:
        assert canonical[site["offset"]:site["offset"] + site["length"]] == site["text"]
    assert canonical == SURFACE, "materializing a placebo must not touch the canonical file"


def test_the_placebo_variant_id_is_prefixed_and_named_for_its_parent(cfg, surface):
    """The prefix is the filter `run_round` and the promotion test read, so it is
    behaviour: an arm id that a promotion input could be mistaken for is the failure
    mode clause 5 is written against.
    """
    build, _ = placebo.materialize_placebo(cfg, variant(ONE_EDIT, "V_alpha"))
    pid = build.placebo_variant_id("V_alpha")
    assert pid.startswith(placebo.PLACEBO_ID_PREFIX)
    assert pid.endswith(f"_s{build.seed_used}")
    assert placebo.is_placebo_variant_id(pid)
    assert not placebo.is_placebo_variant_id("V_alpha")
    assert not placebo.is_placebo_variant_id(None)


# ── the verdict arithmetic ───────────────────────────────────────────────────

@pytest.mark.parametrize("variant_mean,placebo_mean,expected", [
    (0.70, 0.50, placebo.VERDICT_SIGNAL),        # clear of the control
    (0.50, 0.50, placebo.VERDICT_NO_SIGNAL),     # exactly equal is a tie
    (0.60, 0.50, placebo.VERDICT_NO_SIGNAL),     # inside epsilon of it
    (0.30, 0.50, placebo.VERDICT_BELOW),         # the generator proposing harm
    (None, 0.50, placebo.VERDICT_UNMEASURED),    # nothing scored, nothing to say
    (0.50, None, placebo.VERDICT_UNMEASURED),
])
def test_the_verdict_is_one_name_from_the_three_the_acceptance_names(
        variant_mean, placebo_mean, expected):
    """Epsilon is the caller's (`cfg.promotion_noise_floor`), so the arithmetic here is
    pure: `no_signal_over_placebo` means not distinguished from chance at that floor,
    which is not the same claim as `below_placebo` and not a licence to stop anything.
    """
    assert placebo.verdict_for(variant_mean, placebo_mean, epsilon=0.1389) == expected


def test_a_verdict_of_unmeasured_is_not_one_of_the_three_findings():
    """A round whose judge never answered has not measured the generator. Naming that
    `no_signal_over_placebo` would turn an outage into a finding about the proposer.
    """
    assert placebo.VERDICT_UNMEASURED not in placebo.VERDICTS
    assert set(placebo.VERDICTS) == {placebo.VERDICT_SIGNAL, placebo.VERDICT_NO_SIGNAL,
                                     placebo.VERDICT_BELOW}


# ── the means, and the tasks they are honest on ──────────────────────────────

def summary(vid, scores):
    """A summary shaped like `judge.aggregate_variant`'s output."""
    return {"variant_id": vid,
            "mean_composite": round(sum(scores.values()) / len(scores), 4) if scores else 0.0,
            "per_task": [{"task_id": t, "composite_score": s} for t, s in scores.items()]}


def test_a_mean_is_taken_only_over_tasks_every_arm_scored():
    """The placebo runs on a subset, so a variant's whole-bench mean and its placebo's
    subset mean are not comparable numbers. `paired_task_ids` is the intersection the
    three means are re-cut over; a task one arm did not score is out of all three.
    """
    base = summary("BASELINE", {"t1": 0.5, "t2": 0.6, "t3": 0.7})
    var = summary("V_x", {"t1": 0.8, "t2": 0.4, "t3": 0.9})
    pla = summary("PLACEBO_V_x", {"t1": 0.8, "t2": 0.4})
    assert placebo.paired_task_ids(base, var, pla) == ["t1", "t2"]
    assert placebo.subset_mean(base, ["t1", "t2"]) == 0.55
    assert placebo.subset_mean(var, ["t1", "t2"]) == 0.6
    assert placebo.subset_mean(pla, ["t1", "t2"]) == 0.6
    assert placebo.subset_mean(pla, ["t3"]) is None, (
        "the placebo never ran t3: an absent score is reported missing, never 0.0")


def test_the_task_subset_is_the_same_tasks_every_round():
    """Fixed by a round-independent salt: if the subset rotated with the round, the
    placebo's own baseline delta could not be compared across rounds, and that delta is
    the arm's validity number.
    """
    tasks = [{"id": f"bench_{i:03d}"} for i in range(12)]
    first = [t["id"] for t in placebo.placebo_task_subset(tasks)]
    second = [t["id"] for t in placebo.placebo_task_subset(list(reversed(tasks)))]
    assert first == second
    assert len(first) == placebo.PLACEBO_TASK_CAP
    assert first != sorted(first)[:len(first)], (
        "a subset that is just the first N ids is an accident of file naming")
    assert len(placebo.placebo_task_subset(tasks[:2])) == 2, (
        "a round shorter than the cap benches what it has")


def test_token_totals_keep_an_unreported_count_missing():
    """A token count the engine did not report stays `n/c`. Printed as 0 it would make
    an arm whose engine went silent look like the cheap one, which is the wrong
    direction for a number whose purpose is to show what the extra arm costs.
    """
    traces = [
        {"variant_id": "V_x", "task_id": "t1", "total_tokens": 100},
        {"variant_id": "V_x", "task_id": "t2", "total_tokens": 50},
        {"variant_id": "PLACEBO_V_x", "task_id": "t1", "total_tokens": None},
        {"variant_id": "PLACEBO_V_x", "task_id": "t2", "total_tokens": None},
    ]
    by_task = placebo.tokens_by_task(traces)
    assert placebo.sum_tokens(by_task["V_x"], ["t1", "t2"]) == 150
    assert placebo.sum_tokens(by_task["PLACEBO_V_x"], ["t1", "t2"]) is None


def test_the_report_section_prints_the_five_numbers_and_avoids_the_parsed_shape():
    """Section shape is a contract twice over: the row must carry baseline, placebo,
    variant, the control's own delta and the token cost, and no line may match
    `post_promotion._VARIANT_MEAN_RE`, because that regex is how the post-promotion
    check reads a promoted variant's mean back out of a report — a control mean written
    in that shape would be read as a variant's score.
    """
    rows = [{"variant_id": "V_x", "paired_tasks": 2, "baseline_mean": 0.55,
             "placebo_mean": 0.60, "variant_mean": 0.60, "placebo_minus_baseline": 0.05,
             "placebo_tokens": 321, "variant_tokens": 300,
             "verdict": placebo.VERDICT_NO_SIGNAL}]
    lines = placebo.report_lines(rows, epsilon=0.1389, placebo_tasks=["t1", "t2"])
    body = "\n".join(lines)

    assert lines[0] == placebo.REPORT_HEADING
    assert "#627" in body, "the section must disclaim the retired #627 or be read as it"
    for needle in ("0.5500", "0.6000", "+0.0500", "321", "300", placebo.VERDICT_NO_SIGNAL):
        assert needle in body, f"the row must print {needle!r}"

    # The real parser, imported rather than re-typed: a test that re-derived the
    # pattern would keep passing the day `post_promotion` widened it, and a control
    # mean written in that shape would be read back as `promoted_variant_mean`.
    assert not list(post_promotion._VARIANT_MEAN_RE.finditer(body)), (
        "a line the post-promotion parser reads as a variant mean is the one shape "
        "this section may never take")
    assert "mean=" not in body
