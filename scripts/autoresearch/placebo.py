"""The placebo arm (#4890) — a length-matched randomized control for a proposed variant.

What question this answers
--------------------------
The round already has two comparators for a variant: the empty-overlay baseline
(`run_round` prints `- baseline mean composite:`) and a STATIC constant,
`DEFAULT_NOISE_FLOOR` (`common.py:28`). Both answer "did the change help". Neither
answers the question this module is for: **"does the proposer's choice of WHAT to
change and WHERE beat chance at the same cost?"** A configured noise floor is a
threshold somebody typed, not a measurement of what random text movement in the
same surface is worth.

The instrument is the paper's own protocol, copied at the level of the mechanism:
arXiv 2612.05484 ("Can LLM Agents Program Model Safety? Exploring Autonomous
Safety Control in Weight Space") runs every agent-proposed weight edit against a
matched random control. Its load-bearing example is why a matched control is not
ceremony: on one editor model the authors' RANDOM edit reached 12% on the
objective while that model's best TARGETED edit reached 10%, so the model's whole
campaign — many rounds, real compute — produced no candidate supporting a claim of
an effective intervention. Without the random arm the run report would have read
as an honest negative search. A loop with one comparator cannot make that
distinction at all, and this loop had exactly one.

What a placebo is
-----------------
A third arm beside the baseline and the variant: an edit list built mechanically
from the variant's OWN edits, with no LLM in the builder. Per variant edit it keeps
(a) the edit count, (b) the replacement payloads, in order, (c) the total character
delta — held per edit by making the placebo's site a window of the canonical
surface whose length equals that edit's anchor length, so its delta is
`len(replacement) - len(anchor)` identically — and (d) anchors drawn from seeded
random *legal* sites of the same surface: windows that match exactly once, the same
condition `variant_sandbox.AnchorApplyError` (`variant_sandbox.py:40-45`) enforces
for a real edit. Sites never overlap a span the variant itself moved.

This is deliberately not #627
--------------------------------
#627 compared a variant against a retry of the UNCHANGED harness — a bar on the
promotion decision — and was retired as ceremony on 2026-10-03, correctly, because
a bar that declines nothing adds nothing. This arm is on the other side of the
loop: it measures the PROPOSING stage and emits a verdict on every scored variant
whatever the promotion outcome is, including on the rounds where the gate declines
everything. It cannot be vacuous the same way, and it is not a bar: nothing here
feeds `promote.evaluate_promotion`, and its trials go to its own JSONL
(`placebo_trials.jsonl`), never to `ledger.jsonl`, following the convention
`strategy_arms.py` states in its own docstring — arms data never enters promotion
history.

The central weakness, stated where the code is
----------------------------------------------
**There is no inert text placebo.** The paper's random control is a random weight
perturbation, near-inert in expectation; a randomized anchored TEXT edit in SOUL.md
can carry real behavioural force — re-anchoring the block-signal rule into another
section is a change, not a no-op. So the arm is only interpretable to the extent
the placebo's own delta against the baseline is small, and the report prints that
delta on every row (`placebo_minus_baseline`) as the arm's validity check, not as a
footnote. A reading in which the placebo itself moves the composite by more than
the noise floor is a red result ABOUT THE INSTRUMENT, and the honest product of
that round is "prompt surfaces do not admit a placebo arm" — a conclusion worth the
bench cost once. #4890 step 4 says to stop there rather than build a gate on the
verdict, and that is why this module ships a verdict and no gate.

No gate, no config key
----------------------
Whether persistent `no_signal_over_placebo` should stop overlay generation (a real
compute saving) is a behaviour change to the loop and a person's call — the same
division of labour as `promotion_fp_rate.py`, which measures and explicitly leaves
the keep/raise/revert decision human. The tie epsilon is
`cfg.promotion_noise_floor`, the value the promotion gate already uses for "this
fall is ordinary movement"; no new `config.yaml` key is read or needed.

Cost
----
One extra bench arm per benched variant, over a FIXED deterministic task subset
(`placebo_task_subset`, cap `PLACEBO_TASK_CAP`) rather than over the whole bench:
the same tasks every round, so placebo means accumulate comparably across rounds
and the validity number above is comparable round to round. Means for the baseline
and the variant are re-cut over that same subset from trials the round already ran
— the placebo is the only arm that costs new trials.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import variant_sandbox

logger = logging.getLogger("autoresearch.placebo")

#: Every placebo artifact's id prefix. `run_round` filters on it and so does
#: `tests/test_autoresearch_promotion.py`, which is how "this arm cannot promote"
#: is checked: no id with this prefix may ever appear in a promotion input.
PLACEBO_ID_PREFIX = "PLACEBO_"

#: Recorded, not implied: a run has to be reproducible from the overlay dir alone,
#: and "it used `random`" is not a statement a later reader can replay.
PLACEBO_RNG_NAME = "random.Random"

#: The base seed. Fixed across rounds on purpose: same seed + same surface + same
#: edits is the same placebo, so a placebo score can be compared with last round's
#: rather than being confounded by a seed that moved.
PLACEBO_BASE_SEED = 4890

#: Deterministic reseeds before the arm gives up on a variant. A collision is
#: resolved by trying another seed, never by fuzzy-matching an anchor: the
#: `AnchorApplyError` docstring's reason (guessing puts text into the surface the
#: proposal did not contain) applies with more force to a control.
PLACEBO_MAX_ATTEMPTS = 12

#: The fixed placebo bench: this many of the round's tasks, chosen once and the
#: same every round. Doubling the whole matrix is not what the item asked for
#: ("prefer running the placebo on a fixed subset of tasks ... over halving N").
PLACEBO_TASK_CAP = 4

#: Salt for the task-subset order. Round-independent, so the subset is FIXED:
#: rotating it with the round id would confound every cross-round placebo series
#: with a different task mix.
PLACEBO_TASK_SALT = "4890-placebo-subset"

#: The arm's own JSONL, under `_pipeline/research/`. Never `ledger.jsonl`.
PLACEBO_TRIALS_FILENAME = "placebo_trials.jsonl"

#: Written into the placebo's overlay dir beside `variant.json`: the seed that
#: actually built the list, the RNG name, and every chosen site offset.
PLACEBO_RECORD_FILENAME = "placebo.json"

#: The report heading, spelled once so the report test and the writer cannot drift.
REPORT_HEADING = "## Placebo arm (#4890)"

VERDICT_SIGNAL = "signal_over_placebo"
VERDICT_NO_SIGNAL = "no_signal_over_placebo"
VERDICT_BELOW = "below_placebo"
#: The three verdicts the acceptance names, in report order.
VERDICTS = (VERDICT_SIGNAL, VERDICT_NO_SIGNAL, VERDICT_BELOW)
#: Printed where a verdict would be arithmetic on nothing. Deliberately NOT one of
#: `VERDICTS`: a round whose judge was down or whose placebo could not be built has
#: not measured anything, and naming it `no_signal_over_placebo` would make an
#: outage look like a finding about the generator.
VERDICT_UNMEASURED = "no_placebo"


class PlaceboConstructionError(RuntimeError):
    """No legal placebo could be built for this variant, at any seed.

    Raised when the edit list is not a single-surface anchored list, when a site
    window cannot be found for an edit's length, or when every one of
    `PLACEBO_MAX_ATTEMPTS` deterministic seeds produced a list that
    `variant_sandbox._apply_anchored_edits` refused. The caller reports the reason
    in the report section; it does not substitute a synthetic placebo, and it does
    not fuzz an anchor into place.
    """


@dataclass
class PlaceboSite:
    """One chosen anchor site, and where the variant's own anchor was."""

    edit_index: int
    #: Offset of the window in the canonical surface text as read.
    offset: int
    #: Length of the window — equal to the variant edit's anchor length, which is
    #: what makes the per-edit and therefore the total character delta equal.
    length: int
    #: The window's text, i.e. the placebo's anchor, byte-exact from the surface.
    text: str
    #: The variant's own anchor offset in the same text, or None when that anchor
    #: did not locate uniquely (the exclusion then conservatively spans the first
    #: occurrence). Recorded so a reader can see the non-overlap by eye.
    variant_anchor_offset: int | None = None

    def end(self) -> int:
        return self.offset + self.length

    def to_record(self) -> dict[str, Any]:
        return {
            "edit_index": self.edit_index,
            "offset": self.offset,
            "length": self.length,
            "text": self.text,
            "variant_anchor_offset": self.variant_anchor_offset,
        }


@dataclass
class PlaceboBuild:
    """A built placebo: the edit list, and everything needed to replay it."""

    path: str
    seed: int
    #: The seed that actually produced the accepted list. Equal to `seed` unless a
    #: collision forced a reseed; the record file carries both so the retry count
    #: is auditable.
    seed_used: int
    rng: str
    attempts: int
    edits: list[dict[str, Any]] = field(default_factory=list)
    sites: list[PlaceboSite] = field(default_factory=list)
    variant_char_delta: int = 0
    placebo_char_delta: int = 0
    #: The text `_apply_anchored_edits` returned for this list. Kept so
    #: `materialize_placebo` can prove what it wrote is what was validated.
    applied_text: str = ""

    def placebo_variant_id(self, parent_variant_id: str) -> str:
        return f"{PLACEBO_ID_PREFIX}{parent_variant_id}_s{self.seed_used}"

    def record(self, parent_variant_id: str) -> dict[str, Any]:
        """The overlay-dir record — a run is reproducible from this alone."""
        return {
            "placebo_of": parent_variant_id,
            "path": self.path,
            "seed": self.seed,
            "seed_used": self.seed_used,
            "rng": self.rng,
            "attempts": self.attempts,
            "edits": self.edits,
            "sites": [s.to_record() for s in self.sites],
            "variant_char_delta": self.variant_char_delta,
            "placebo_char_delta": self.placebo_char_delta,
        }


def is_placebo_variant_id(variant_id: Any) -> bool:
    """Is this id the arm's rather than a proposal's?"""
    return str(variant_id or "").startswith(PLACEBO_ID_PREFIX)


def char_delta(edits: list[dict[str, Any]]) -> int:
    """Total character delta of an edit list: added minus removed characters."""
    total = 0
    for edit in edits:
        anchor = edit.get("anchor")
        replacement = edit.get("replacement")
        if not isinstance(anchor, str) or not isinstance(replacement, str):
            raise PlaceboConstructionError(
                "edit list carries a non-string anchor or replacement; the placebo "
                "builder takes only the {path, anchor, replacement} shape"
            )
        total += len(replacement) - len(anchor)
    return total


def surface_text_for(rel_path: str) -> str:
    """The canonical text a variant's edits would be applied to.

    Read through `variant_sandbox._canonical_prompt_paths` — the same attribute the
    sandbox applies against — so the offsets recorded here are offsets into the
    same bytes `_apply_anchored_edits` will match, and so one monkeypatch moves
    both sides in a test.
    """
    canonical = variant_sandbox._canonical_prompt_paths().get(rel_path)
    if canonical is None:
        raise PlaceboConstructionError(
            f"{rel_path}: not a spec-writable prompt surface "
            f"({sorted(variant_sandbox._canonical_prompt_paths())})"
        )
    if not canonical.exists():
        raise PlaceboConstructionError(
            f"{rel_path}: canonical file is absent — a placebo needs text to anchor into"
        )
    return canonical.read_text(encoding="utf-8")


def variant_anchor_offsets(text: str, edits: list[dict[str, Any]]) -> list[int | None]:
    """Where each edit's anchor sits in `text`, or None where it does not locate.

    For a variant that applied cleanly every anchor matched exactly once and so
    locates here. A None means the anchor matched twice or more in the canonical
    text (possible when an earlier edit made a later anchor unique) — the caller
    then excludes that first occurrence, which is the direction that never lets a
    placebo site land on text the variant itself moved.
    """
    offsets: list[int | None] = []
    for edit in edits:
        anchor = edit.get("anchor")
        offsets.append(text.find(anchor) if isinstance(anchor, str) and anchor else None)
    return offsets


def _overlaps(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    """True when [start, end) shares a character with any span.

    Half-open on both sides, so a window that merely touches a variant anchor's
    last character (`end == begin`) is NOT an overlap: no character is shared, and
    the sandbox's own replacement is half-open the same way.
    """
    return any(begin < end and start < stop for begin, stop in spans if stop > begin)


def _unique(text: str, window: str) -> bool:
    """The one legality condition a real anchor must meet: exactly one match."""
    return text.count(window) == 1


def candidate_offsets(text: str, length: int, blocked: list[tuple[int, int]]) -> list[int]:
    """Every offset whose window of `length` chars clears the blocked spans.

    Uniqueness is NOT checked here — it is the expensive test, and it is applied
    lazily in `choose_sites` as the shuffled order is walked. Enumerating offsets is
    cheap and its order is fixed, which is what makes the shuffle below reproducible.
    """
    if length <= 0 or length > len(text):
        return []
    return [p for p in range(0, len(text) - length + 1)
            if not _overlaps(blocked, p, p + length)]


def choose_sites(text: str, edits: list[dict[str, Any]], rng: random.Random,
                 blocked: list[tuple[int, int]]) -> list[PlaceboSite] | None:
    """Draw one legal site per edit, or None when some edit has no legal window.

    Sites are drawn in a seeded shuffle of the legal offsets and the first
    acceptable one wins, so the draw is reproducible from `(seed, surface text,
    edits)` alone and costs a handful of `str.count` calls rather than a scan of
    every window. A site must be unique, non-blank, and disjoint from both the
    variant's own anchor spans and every site already chosen for this placebo.
    """
    offsets = variant_anchor_offsets(text, edits)
    blocked = list(blocked)
    sites: list[PlaceboSite] = []
    for i, edit in enumerate(edits):
        anchor = edit.get("anchor")
        if not isinstance(anchor, str) or not anchor:
            raise PlaceboConstructionError(f"edit {i}: empty anchor, cannot size a placebo site")
        length = len(anchor)
        legal = candidate_offsets(text, length, blocked)
        if not legal:
            return None
        rng.shuffle(legal)
        chosen: PlaceboSite | None = None
        for p in legal:
            window = text[p:p + length]
            if not window.strip():
                continue          # a whitespace anchor is a no-op, not a control
            if not _unique(text, window):
                continue          # an ambiguous anchor is not a legal edit at all
            if window == anchor:
                continue          # the variant's own span, reached from elsewhere
            chosen = PlaceboSite(edit_index=i, offset=p, length=length, text=window,
                                 variant_anchor_offset=offsets[i])
            break
        if chosen is None:
            return None
        sites.append(chosen)
        blocked.append((chosen.offset, chosen.end()))
    return sites


def build_placebo(variant: dict[str, Any], *, seed: int = PLACEBO_BASE_SEED,
                  max_attempts: int = PLACEBO_MAX_ATTEMPTS) -> PlaceboBuild:
    """Build the placebo edit list for one proposed variant.

    Deterministic: the same `seed`, the same surface text and the same edits return
    a byte-identical list, because the only randomness is `random.Random` seeded
    from `seed` (reseeded to `seed + attempt` on a collision) over an
    order-stable candidate list.

    Every returned list has been applied through
    `variant_sandbox._apply_anchored_edits` before it left this function, so
    materializing it cannot raise `AnchorApplyError` — that is also the test that
    catches the one collision site selection cannot see, where an earlier
    replacement's payload contains a later site's text and makes it match twice.
    A refused draw is retried at the next seed, never repaired by matching loosely.
    """
    edits = [e for e in (variant.get("edits") or []) if isinstance(e, dict)]
    if not edits:
        raise PlaceboConstructionError(
            f"variant {variant.get('variant_id')}: carries no anchored edits to randomize")
    paths = sorted({str(e.get("path", "")) for e in edits})
    if len(paths) != 1:
        raise PlaceboBuildErrorSurface(paths)
    rel_path = paths[0]
    text = surface_text_for(rel_path)
    # Every occurrence of every anchor is blocked, not just the first. For a variant
    # that applied cleanly the distinction is invisible — its anchors matched exactly
    # once — but an anchor that matched twice in the raw text (unique only because an
    # earlier edit changed one copy) would otherwise leave the second copy available,
    # and a placebo site inside text the variant moved is the one confound the
    # construction must never allow.
    blocked: list[tuple[int, int]] = []
    for edit in edits:
        anchor = edit["anchor"]
        hit = text.find(anchor) if anchor else -1
        if hit < 0:
            # The sandbox refuses a variant whose anchor matches zero times, so such a
            # variant has no matched control to randomize: there is no anchor length to
            # copy, and quietly drawing from a shorter list would build a placebo with
            # fewer edits than the thing it is supposed to be matched to.
            raise PlaceboConstructionError(
                f"variant {variant.get('variant_id')}: anchor "
                f"{anchor[:60]!r} does not occur in the canonical {rel_path}, so the "
                f"variant itself is not appliable and has no length-matched control — "
                f"no fuzzy matching is attempted and no synthetic placebo is substituted")
        while hit >= 0:
            blocked.append((hit, hit + len(anchor)))
            hit = text.find(anchor, hit + 1)
    variant_delta = char_delta(edits)
    failures: list[str] = []

    for attempt in range(max_attempts):
        seed_used = seed + attempt
        rng = random.Random(f"{PLACEBO_RNG_NAME}:{seed_used}")
        try:
            sites = choose_sites(text, edits, rng, blocked)
        except PlaceboConstructionError:
            raise
        if sites is None:
            failures.append(f"seed {seed_used}: no legal unique window for every edit")
            continue
        if len(sites) != len(edits):
            # `choose_sites` appends exactly one site per edit or returns None, so this
            # cannot happen; it is checked because a short list would silently produce a
            # placebo with fewer edits than its variant, and the sandbox would apply it
            # happily — the equal-count property would be gone with nothing to say so.
            failures.append(f"seed {seed_used}: {len(sites)} site(s) for {len(edits)} edit(s)")
            continue
        placebo_edits = [{"path": rel_path,
                          "anchor": site.text,
                          "replacement": edits[site.edit_index].get("replacement")}
                         for site in sites]
        try:
            applied = variant_sandbox._apply_anchored_edits(rel_path, placebo_edits)
        except variant_sandbox.AnchorApplyError as exc:
            # The collision site selection cannot see: a payload that recreates a
            # later site's text. Deterministic reseed, not a fuzzy match.
            failures.append(f"seed {seed_used}: refused by the sandbox — {exc}")
            logger.info("placebo for %s: reseed after sandbox refusal (%s)",
                        variant.get("variant_id"), exc)
            continue
        placebo_delta = char_delta(placebo_edits)
        if placebo_delta != variant_delta:
            # Structurally impossible — each site is as long as its own anchor — so
            # if it ever happens the construction is wrong, and a control that is
            # not length-matched is a different experiment.
            failures.append(f"seed {seed_used}: delta {placebo_delta} != variant {variant_delta}")
            continue
        return PlaceboBuild(
            path=rel_path, seed=seed, seed_used=seed_used, rng=PLACEBO_RNG_NAME,
            attempts=attempt + 1, edits=placebo_edits, sites=sites,
            variant_char_delta=variant_delta, placebo_char_delta=placebo_delta,
            applied_text=applied,
        )

    raise PlaceboConstructionError(
        f"variant {variant.get('variant_id')}: no legal placebo in {max_attempts} "
        f"deterministic seeds ({'; '.join(failures[:max_attempts])}) — no fuzzy "
        f"matching is attempted and no synthetic placebo is substituted")


class PlaceboBuildErrorSurface(PlaceboConstructionError):
    """Raised for an edit list that spans more than one surface.

    Named separately only so the message can enumerate the surfaces; the sandbox
    has the same rule for a real variant (`one surface per variant`), and a placebo
    inherits it because the site pool is one file's text.
    """

    def __init__(self, paths: list[str]) -> None:
        super().__init__(
            f"placebo sites come from one surface's text; these edits span "
            f"{len(paths)} surfaces {paths} — one surface per variant, as the sandbox requires")


def placebo_variant_dict(build: PlaceboBuild, parent: dict[str, Any]) -> dict[str, Any]:
    """The variant dict the sandbox materializes, and the bench benches."""
    return {
        "variant_id": build.placebo_variant_id(str(parent.get("variant_id", ""))),
        "target_surface": "placebo",
        "description": (f"Placebo arm (#4890) for {parent.get('variant_id')}: the same "
                        f"{len(build.edits)} edit payload(s) and the same "
                        f"{build.placebo_char_delta:+d}-character delta, re-anchored at "
                        f"seeded-random unique sites of {build.path} (seed {build.seed_used})."),
        "hypothesis": ("A randomized control tests the proposer's choice of what to "
                       "change and where, not the change itself."),
        "parent_variant_id": parent.get("variant_id"),
        "edits": build.edits,
    }


def materialize_placebo(cfg: Any, variant: dict[str, Any], *,
                        seed: int = PLACEBO_BASE_SEED) -> tuple[PlaceboBuild, Path]:
    """Build and materialize a variant's placebo; write its replay record beside `variant.json`.

    Materialized through the same `variant_sandbox.materialize` the round uses for a
    real proposal, which is what makes it an arm rather than an abstraction: the
    bench runner points `LLOYD_OVERLAY_DIR` at the resulting dir and the prompt
    builder falls through to the canonical vault for everything the placebo did not
    override, exactly as it does for the empty-dir baseline.
    """
    build = build_placebo(variant, seed=seed)
    placebo_variant = placebo_variant_dict(build, variant)
    overlay = variant_sandbox.materialize(cfg, placebo_variant)
    record_path = overlay / PLACEBO_RECORD_FILENAME
    record_path.write_text(json.dumps(build.record(str(variant.get("variant_id", ""))),
                                      indent=2, sort_keys=True), encoding="utf-8")
    logger.info("materialized placebo %s for %s at %s (%d site(s), seed %s)",
                placebo_variant["variant_id"], variant.get("variant_id"), overlay,
                len(build.sites), build.seed_used)
    return build, overlay


def placebo_trials_path(cfg: Any) -> Path:
    """The arm's own JSONL. Deliberately not `cfg.paths.ledger_path`."""
    return Path(cfg.paths.research_root) / PLACEBO_TRIALS_FILENAME


def placebo_task_subset(tasks: list[dict[str, Any]], cap: int = PLACEBO_TASK_CAP,
                        exclude: set[str] | None = None
                        ) -> list[dict[str, Any]]:
    """The round's placebo bench: `cap` tasks, the same ones every round.

    Ordered by `sha256(salt || task_id)` — round-independent, so the subset does not
    rotate with the round id and a placebo mean means the same thing in two rounds —
    and not by id order, which would silently be "the first six bench files".
    `exclude` drops tasks the arm may not run — in practice the round's one admitted
    writes card. The arm boots no fixture-rooted aggregator of its own (the round boots
    exactly one, for that card, and #4163 binds it to the variant's own trial), so a
    placebo trial of it would have no copied state to prove against, would be dropped as
    unscoreable, and would silently shrink the placebo's paired set against the variant's.
    """
    blocked = set(exclude or ())

    def key(task: dict[str, Any]) -> tuple[str, str]:
        tid = str(task.get("id") or task.get("_path") or "")
        return (hashlib.sha256(f"{PLACEBO_TASK_SALT}|{tid}".encode()).hexdigest(), tid)

    pool = [t for t in tasks if str(t.get("id") or t.get("_path") or "") not in blocked]
    return sorted(pool, key=key)[:max(0, cap)]


def per_task_scores(summary: dict[str, Any]) -> dict[str, float]:
    """task_id -> composite score, for the tasks that were actually scored."""
    out: dict[str, float] = {}
    for row in summary.get("per_task") or []:
        tid = row.get("task_id")
        score = row.get("composite_score")
        if isinstance(tid, str) and isinstance(score, (int, float)):
            out[tid] = float(score)
    return out


def paired_task_ids(*summaries: dict[str, Any]) -> list[str]:
    """Tasks every summary scored — the only tasks a mean across arms is honest on."""
    sets = [set(per_task_scores(s)) for s in summaries if s]
    if not sets:
        return []
    common = set(sets[0])
    for s in sets[1:]:
        common &= s
    return sorted(common)


def subset_mean(summary: dict[str, Any], task_ids: list[str]) -> float | None:
    """Mean composite over `task_ids`, or None if that summary scored none of them."""
    scores = per_task_scores(summary)
    values = [scores[t] for t in task_ids if t in scores]
    return round(sum(values) / len(values), 4) if values else None


def verdict_for(variant_mean: float | None, placebo_mean: float | None,
                epsilon: float) -> str:
    """One named verdict: does the proposal beat its matched control at its own cost?

    The epsilon is `cfg.promotion_noise_floor` — the same 0.1389 the promotion gate
    reads as "this fall is ordinary movement", which is precisely the meaning a tie
    needs here. A variant inside ±epsilon of its placebo has not been distinguished
    from randomized text movement in the same file; it has not been shown to be
    worthless, and `no_signal_over_placebo` says only that.
    """
    if variant_mean is None or placebo_mean is None:
        return VERDICT_UNMEASURED
    if variant_mean > placebo_mean + epsilon:
        return VERDICT_SIGNAL
    if variant_mean < placebo_mean - epsilon:
        return VERDICT_BELOW
    return VERDICT_NO_SIGNAL


def tokens_by_task(traces: list[dict[str, Any]]) -> dict[str, dict[str, int | None]]:
    """variant_id -> task_id -> summed `total_tokens`, with None kept None.

    A count the engine never reported is not summed in, so an arm whose engine went
    silent reads `n/c` in the report and not a free run — the same rule
    `common.trial_cost_fields` states for the cost lines: a count that was never
    measured is reported missing, never as a zero.
    """
    out: dict[str, dict[str, dict[str, int]]] = {}
    for trace in traces:
        vid = str(trace.get("variant_id"))
        tid = str(trace.get("task_id"))
        bucket = out.setdefault(vid, {}).setdefault(tid, {"total": 0, "reported": 0})
        tokens = trace.get("total_tokens")
        if isinstance(tokens, int):
            bucket["total"] += tokens
            bucket["reported"] += 1
    return {vid: {tid: (b["total"] if b["reported"] else None)
                  for tid, b in tasks.items()} for vid, tasks in out.items()}


def sum_tokens(by_task: dict[str, int | None], task_ids: list[str]) -> int | None:
    """Total tokens over `task_ids`; None when the arm reported no count at all."""
    values = [by_task.get(t) for t in task_ids if by_task.get(t) is not None]
    return sum(values) if values else None


def _fmt(value: Any) -> str:
    if value is None:
        return "n/c"
    if isinstance(value, float):
        return f"{value:.4f}"
    if isinstance(value, int):
        return str(value)
    return str(value)


def _fmt_signed(value: Any) -> str:
    """A delta always carries its explicit sign, so the direction of the control's
    own movement is readable without comparing two four-decimal numbers by eye."""
    return "n/c" if value is None else f"{value:+.4f}"


def report_lines(rows: list[dict[str, Any]], *, epsilon: float,
                 placebo_tasks: list[str], seed: int = PLACEBO_BASE_SEED,
                 notes: list[str] | None = None) -> list[str]:
    """The `## Placebo arm (#4890)` section.

    Shape rules, both load-bearing. No line may match
    `post_promotion._VARIANT_MEAN_RE` (`^-\\s*`(vid)`(?: \\(baseline\\))?:\\s*mean=`):
    that regex is how the post-promotion check reads a promoted variant's mean back
    out of a report, so a control mean written in that shape would be parsed as a
    variant's score. Hence the table: every data line starts with `|`, and the
    string `mean=` never appears in the section. And the placebo's own delta against
    the baseline is printed on every row, before any verdict is worth reading.
    """
    lines = [
        REPORT_HEADING,
        "",
        "A third arm beside the baseline and the variant: each benched variant's own",
        "edit payloads and the same total character delta, re-anchored mechanically at",
        "seeded-random sites of the same surface that each match exactly once. It asks",
        "whether the proposer's choice of WHAT to change and WHERE beats chance at the",
        "same cost — not whether the change promotes. Nothing here is an input to",
        "`evaluate_promotion`, and the arm's trials are in `placebo_trials.jsonl`,",
        "never in `ledger.jsonl`.",
        "",
        "This is not #627 (a variant against a re-run of the unchanged harness, retired",
        "2026-10-03 as ceremony): that was a bar on the promotion decision, this scores",
        "the proposing stage and prints on every benched variant whatever the promotion",
        "outcome. No gate is built on a verdict here — stopping overlay generation on",
        "persistent `no_signal_over_placebo` is a human call (#4890 owed check).",
        "",
        f"- placebo seed: `{seed}` | rng: `{PLACEBO_RNG_NAME}` | epsilon: "
        f"{_fmt(epsilon)} (`cfg.promotion_noise_floor`, no new config key)",
        f"- placebo tasks (fixed subset, cap {PLACEBO_TASK_CAP}): "
        f"{', '.join(sorted(placebo_tasks)) or '(none)'}",
        "- means below are over the tasks every arm scored; the baseline and the",
        "  variant are re-cut from trials this round already ran, so the placebo is",
        "  the only arm that costs new trials.",
        "- validity check first: `placebo - baseline` is the control's own movement.",
        "  A verdict is only worth as much as that number is small; if it exceeds",
        "  epsilon, this surface has no inert control and the verdicts below are",
        "  bounded by it — that is a result about the instrument, and step 4 of the",
        "  item says to stop there rather than gate on it.",
    ]
    if notes:
        lines += [f"- {note}" for note in notes]
    lines += [
        "",
        "| variant | paired tasks | baseline | placebo | variant | placebo - baseline "
        "| placebo tokens | variant tokens | verdict |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append(
            f"| `{row['variant_id']}` | {_fmt(row.get('paired_tasks'))} "
            f"| {_fmt(row.get('baseline_mean'))} | {_fmt(row.get('placebo_mean'))} "
            f"| {_fmt(row.get('variant_mean'))} | {_fmt_signed(row.get('placebo_minus_baseline'))} "
            f"| {_fmt(row.get('placebo_tokens'))} | {_fmt(row.get('variant_tokens'))} "
            f"| {row.get('verdict', VERDICT_UNMEASURED)} |")
        if row.get("note"):
            lines.append(f"| | | | | | | | | {row['note']} |")
    return lines
