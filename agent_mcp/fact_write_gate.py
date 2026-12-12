"""The ADD / UPDATE / NOOP decision in front of a fact write (#1487).

#499 refuses a byte-identical re-statement of a fact the entity already holds
(`(entity, text_hash)`, `agent_mcp/facts.py::_store_copy_of`). A paraphrase
walks straight through it, and paraphrase is how the writers duplicate: on the
live store 2026-09-25, of the 10,615 facts written after the 09-23 rebuild,
1,867 had a same-entity, same-category prior fact with token Jaccard >= 0.7 —
the nightly extractor re-reading a changed document states the same claims
again in new words, and the re-armed post-capture writes `stream_chat` four
times from four sessions. This module is the Mem0-shaped gate for that, built
on djev (`app/djev.py`), in three steps:

1. **Shortlist, lexically, with no model call.** The ACTIVE facts the caller puts
   in front of it — the target file's own list, plus since #4680 whatever
   `cross_category` carries, which is the entity's active facts in its OTHER
   categories (`entity_fact_pool`, read off `facts_idx`) — scored by token Jaccard
   against the new text; those at or above `SHORTLIST_FLOOR`, best `SHORTLIST_K`.
   An empty shortlist is ADD and djev is never asked — most writes stop here.
   The pool is WIDER, the bar is not lower: `SHORTLIST_K = 1` and both thresholds
   are untouched, so a cross-category candidate gets NOOP exactly when it clears
   P(restated) >= 0.8, and the 400-write holdout (`eval/measurements/
   fact-write-gate-2026-09-25.md`) was measured on one same-category candidate
   alone. What widening buys is the chance to be asked at all, never a softer cut.
2. **A deterministic identity check first, with no model call (#4842).** If the new
   fact and the lexical best candidate contain each other's content words once the
   auxiliary/modal/article words of `_RESTATE_IGNORED` are dropped from both sides —
   the new side allowed at most `RESTATE_EXTRA` word of its own — and the pair
   agrees on every number and every negation, then the write restates a claim the
   entity already holds and it is NOOP with djev never asked. `restated_noop` is
   the reason; `djev.asked` stays False. This exists because the extractor re-files
   one sentence in the prescriptive voice and djev reads `is` → `should be` as a new
   claim: re-derived 2026-12-12 with this module's shipped `content()` equality over the
   post-#4680 window `ts` in [2026-11-28, 2026-12-04T13:13:14.610851+00:00) — **1,337**
   writes equalled a shortlisted candidate's content, **129** were written anyway and
   **1,208** were already NOOPed, P(restated) on the 129 spanning 0.0056-0.9996 with 7 of
   them at or above the 0.8 cutoff but discarded on `label_mass` before the cutoff is read,
   so no cutoff placement sees them. Containment rather than set equality because the
   leak is never exactly equal: across the seven post-landing writes of
   `Recorded LLM step`, three restate with a modal swapped and a word dropped, two
   ADD one word (`worker`, `test`), one loses one (`test`), and one SWAPS a noun
   (`job` → `workflow`) — which the last is, and stays djev's. Suppression of a POOL
   row destroys nothing, which is #4680's own boundary.
3. **One djev decision over the shortlist** — the lexical best candidate, one
   `choice` question (`QUESTION` below, negative option first, the ordering
   `eval/djev/schemas.py` measured better for pair questions).
4. **A calibrated cutoff per verdict.** djev's probabilities are an ordering,
   not a probability (`app/djev.py`'s module docstring: "a fixed 0.5 cutoff is
   meaningless"), so NOOP and UPDATE each carry their own threshold, measured on
   a hand-labelled replay (`eval/measurements/fact-write-gate-2026-09-25.md`).
   A write clears a threshold or it is ADD.

What the result may do is bounded by `mode()`:

* ``off`` (the default) — nothing here runs.
* ``shadow`` — decide and log, write as today.
* ``noop`` — apply NOOP (nothing written), record UPDATE as ADD. Whether a djev
  label may expire a fact at all is RESERVED, not open: #1487 never arms
  UPDATE. Arming it takes an explicit decision from Alan plus a measured
  LloydMemEval `knowledge_update` gain, and the reason to be slow about both is
  on the record — #499 measured `fact_entity_recall` 0.35 → 0.30 from retiring
  the wrong copy of a pair — so NOOP, which destroys nothing, is its own step.
  And no size of log settles it: an ``update`` row logged while UPDATE is not
  armed records the UPDATE as an ADD and expires nothing, and carries no
  ground-truth field, so it cannot say whether expiring the fact it named would
  have been safe.
* ``on`` — RESERVED, and not by this module: mode() takes
  `LLOYD_FACT_WRITE_GATE=on` with no guard behind it, so the reservation lives
  in `knowledge_graph.write_gate` in `config.yaml`. NOOP and UPDATE both apply.
  UPDATE supersedes: the new fact is appended and the ONE prior fact the
  decision named is stamped `expired_at`. Never a delete, and — since #4680 —
  never a fact that arrived through `cross_category`: the widened pool may
  SUPPRESS a write, which destroys nothing in any mode, but it may not retire a
  row in a file this write holds no lock on. Such a verdict degrades to ADD.

**Every failure is ADD.** djev unreachable, timing out, answering malformed,
switched off, splitting the canvas, or `low_trust` on the answer that would
decide: the write proceeds exactly as it would with the gate off. A gate that
drops a real fact is worse than a duplicate.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

logger = logging.getLogger("lloyd-fact-write-gate")

MODES = ("off", "shadow", "noop", "on")
MODE_ENV = "LLOYD_FACT_WRITE_GATE"
SEAM = "fact_write"

#: Token Jaccard at or above which an existing fact is put to djev at all.
#: On the 09-25 labelled pairs 2 of 16 in the 0.2-0.3 band were duplicates,
#: against 14 of 36 at 0.3-0.5 and 33 of 36 at 0.5-0.7; the floor gives up
#: that thin band so djev is asked on ~40% of writes, not ~50%.
SHORTLIST_FLOOR = 0.30
#: Candidates per canvas: ONE, the lexical best. Measured on the same 400
#: held-out writes: with up to 6 on one canvas djev read "restated" onto
#: several candidates at once and 12 of 81 NOOPs dropped a detail the new fact
#: carried (0.852 right); with the top one alone, 76 of 77 were right (0.987)
#: and the NOOP count barely moved (81 -> 77). It is also the shape the
#: thresholds were calibrated on.
SHORTLIST_K = 1
#: Characters of each fact on the canvas. Facts are one sentence; this only
#: stops a pathological one from widening the prompt.
FACT_CHARS = 400
#: djev is on the write path: a stall must cost a duplicate, never a write.
TIMEOUT_S = 3.0

#: The frozen question. Option ORDER is part of it (negative first); changing
#: wording or order invalidates the thresholds below — re-label and re-run
#: `eval/run_fact_write_gate_eval.py` before trusting them.
QUESTION = {
    "type": "choice",
    "criteria": {
        "different": "they state different claims, or each says something "
                     "the other does not: keep both",
        "restated": "the existing fact already says everything the new fact "
                    "says: the new fact adds nothing",
        "superseded": "the new fact says everything the existing fact says "
                      "and more, or corrects it: the existing fact is replaced",
    },
}
#: No canvas-wide instructions: the thresholds below were measured without
#: any, and a sentence here is part of the frozen schema like the options.
INSTRUCTIONS: str | None = None

#: Calibrated cutoffs on P(label), measured 2026-09-25 on 160 hand-labelled
#: replay pairs and held out on a production-shape replay —
#: `eval/measurements/fact-write-gate-2026-09-25.md`. `None` means not
#: calibrated, and an uncalibrated verdict never applies (ADD).
#:
#: NOOP at 0.8: on the labelled pairs P(restated) separates "the new fact
#: adds nothing" at AUC 0.958, and at 0.8 it was right on 74 of 76.
NOOP_THRESHOLD: float | None = 0.8
#: UPDATE expires a fact, and djev alone is not good enough for it: at every
#: cutoff P(superseded) put 18-38% of its supersedes on a pair where the old
#: fact held something the new one lacked (a different date, a status the new
#: one contradicts). So an UPDATE also needs `contains(new, old)` — every word
#: and number of the old fact appears in the new one — which makes "nothing
#: the old fact said is lost" a property checked in Python rather than a
#: model's opinion, with djev as the second vote at a low cutoff.
UPDATE_THRESHOLD: float | None = 0.3
#: Below this `label_mass` the deciding answer is not trusted (ADD).
LABEL_MASS_FLOOR: float | None = 0.3
#: How many rows the cross-category pool (`entity_fact_pool`, #4680) contributes to
#: ONE write's shortlist. A ceiling on the read, not on the verdict: `SHORTLIST_K = 1`
#: still decides how many of them djev is ever asked about.
POOL_LIMIT = 500
#: Marks a candidate that arrived through `cross_category` rather than the caller's
#: own file. `shortlist` copies unknown keys into its output and `log_decision`
#: publishes `candidates`, so the log says which file a suppression was judged
#: against; `_find` never looks at it, which is what keeps a foreign row from being
#: the one stamped `expired_at`.
CROSS_CATEGORY_KEY = "_cross_category"

#: Function words a paraphrase may drop without dropping information. Short on
#: purpose, and without "not"/"no": a negation is information.
_CONTAIN_STOP = frozenset(
    "a an the and or of to in on at for with by from as is are was were be been "
    "has have had its it this that into onto".split())
_ALNUM = re.compile(r"[a-z0-9]+")


def contains(new_text: str, old_text: str) -> bool:
    """Every content word and number of `old_text` also appears in `new_text`,
    and `new_text` says more.

    Numbers count however short they are: "released 2026-05-16" against
    "released 2026-07-06" differs only in two-digit tokens, and that pair is
    exactly the wrong supersede this check exists to refuse.
    """
    old = {w for w in _ALNUM.findall((old_text or "").lower()) if w not in _CONTAIN_STOP}
    new = {w for w in _ALNUM.findall((new_text or "").lower()) if w not in _CONTAIN_STOP}
    return bool(old) and old <= new and len(new) > len(old)

_STOP = frozenset(
    "the and for with that this from are was were has have had its into onto "
    "than then but not all any can will would should could been being also "
    "uses used use via per when what which who how does did".split())
_WORD = re.compile(r"[a-z0-9_]+")


def tokens(text: str) -> frozenset[str]:
    return frozenset(w for w in _WORD.findall((text or "").lower())
                     if len(w) >= 3 and w not in _STOP)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# ── the deterministic restatement rule (#4842) ───────────────────────────────

#: `Decision.reason` for a write THIS rule refused. Kept distinct from djev's
#: `restated p=...` so a reader of `fact-write-gate.jsonl` can separate a
#: suppression decided in Python from one decided on the canvas — and from
#: `below_threshold`, which is the reason every one of these rows logged on its
#: way IN, on its way to being written.
RESTATE_REASON = "restated_noop"

#: How many content words the NEW fact may carry that the candidate does not, and
#: still be called the same claim. The forward direction (the new fact's content
#: wholly inside the candidate's) is the item's own class and needs no allowance:
#: it adds nothing by construction. The REVERSE direction — the candidate inside
#: the new fact — is what this number bounds, and ONE is forced by the data rather
#: than chosen. The two leaks still running when this round opened are both of that
#: shape: 2026-12-03T06:40 adds `worker`, 2026-12-04T04:24 adds `test`. Without this
#: arm the entity keeps gaining a row every night and clause 4 of #4842 cannot be
#: satisfied. Accuracy costs nothing by taking it: on the 09-25 labelled replay NOOP
#: rightness is 76/77 with the arm and 76/77 without it (the single miss pre-existing
#: and djev's own) and no UPDATE verdict is turned into a NOOP. It is not a licence
#: to grow — at TWO added words the hand labels turn (rows 360 and 374 of that
#: replay: `Self-diagnostics ... enabling faster triage` beside `... enabling
#: automated responses`, and `MCP ... created by Ido Salomon ...` beside `MCP ... for
#: agent context sharing`), and rightness falls to 76/78.
#:
#: THE PRICE, PAID IN #4680's FIXTURES: it pinned a one-word append as the shape the
#: gate must NOT answer. That fixture and the 12-04 leak are structurally identical
#: (token Jaccard 0.9231 each), so no rule can catch the leak and keep the fixture;
#: #4680's five nodes are about the POOL and the MODES rather than about an append,
#: so their fixture is now TWO words, which this cap leaves to djev.
RESTATE_EXTRA = 1

#: Words `same_claim` drops from BOTH sides before comparing: `_CONTAIN_STOP`,
#: which `contains()` already declares to be "function words a paraphrase may drop
#: without dropping information", plus the modals that list lacks. One
#: normalisation for both of this module's paraphrase checks is the point of
#: reusing it rather than inventing a narrower list — and the 2026-11-30T07:33
#: leak is what a narrower list costs: that row restates the stored fact as `is TO
#: be replayed` against `should be replayed`, and `to` is only in `_CONTAIN_STOP`.
#: MEASURED class, not guessed: re-derived 2026-12-12 with the shipped `content()` equality
#: over `ts` in [2026-11-28, 2026-12-04T13:13:14.610851+00:00), 1,337 writes equalled a
#: shortlisted candidate's content and 129 were written anyway. The tokens those 129 pairs
#: disagreed on are none — the match IS content-set equality, so their content-word
#: symmetric difference is empty and 0 of them differ in a number, which is structural:
#: nothing numeric is in this list. The class is one sentence re-filed in the prescriptive
#: voice.
#:
#: What is NOT droppable is enforced separately, below, on the RAW tokens:
#:   * every negation — `_RESTATE_NEGATION`. `_CONTAIN_STOP` itself holds `not`
#:     and `no` out ("a negation is information") and this rule goes further,
#:     refusing to fire at all when the two sides disagree about one;
#:   * every number — `_DIGIT`, at any length;
#:   * `and` / `or` are droppable only because containment does the rest: an added
#:     `and` on the new side arrives with the conjunct it joins, and that content
#:     word blocks the rule (`_CONTAIN_STOP` has always dropped them, for `contains`).
#:
#: Nothing of `tokens()` is used, because its `len >= 3` floor collapses the
#: version and date fragments that make a fact new and its `_STOP` erases negation
#: outright — `tokens("The write gate is not armed in shadow mode")
#:  == tokens("The write gate is armed in shadow mode")` is True — which is exactly
#: why this rule reads `_ALNUM`.
_RESTATE_IGNORED = _CONTAIN_STOP | frozenset(
    "am do does did will would shall should can could may might must".split())

#: Words whose presence on one side and absence on the other is a change of claim,
#: not a rewording. Checked on the RAW tokens, so ignoring a function word can
#: never hide one.
_RESTATE_NEGATION = frozenset(
    "not no none never neither nor nobody nothing nowhere without".split())

#: How many content words the NEW fact may carry that the candidate does not, and
#: still be called the same claim. Read the two directions separately: NEW⊆OLD is
#: the item's own class and is uncapped here only because it is a containment (the
#: new fact adds nothing); OLD⊆NEW is allowed up to this number, and `0` would be
#: set equality in both directions.
#:
#: ONE is forced by the data, not chosen. The two leaks that were still running
#: when this round opened are both of that shape — 2026-12-03T06:40 adds `worker`,
#: 2026-12-04T04:24 adds `test` — so a rule without this arm lets the entity keep
#: gaining a row a night and clause 4 of the item cannot be satisfied. Accuracy
#: costs nothing by taking it: on the 09-25 labelled replay NOOP rightness is
#: 76/77 with the arm and 76/77 without it (the one miss pre-existing and djev's
#: own), and no UPDATE verdict is flipped to NOOP. What it is NOT is a licence to
#: grow: at TWO added words the labels turn (rows 360 and 374 of that replay,
#: `Self-diagnostics ... enabling faster triage` beside `... enabling automated
#: responses`, and `MCP ... created by Ido Salomon ...` beside `MCP ... for agent
#: context sharing`), and rightness falls to 76/78.
#:
#: THE PRICE, PAID IN ANOTHER ITEM'S FIXTURES: #4680 pinned this shape as the one
#: the gate must NOT answer — five nodes put `PARAPHRASE + " again"` to djev and
#: assert the call happens. That fixture and the 2026-12-04 leak are the same
#: structure (token Jaccard 0.9231 each), so no rule can keep both, and #4680's
#: five nodes are about the POOL and the MODES, not about a one-word append; their
#: fixture is now TWO words (`RESTAT_AIM`), which the cap leaves to djev.
_DIGIT = re.compile(r"^\d")


def content(text: str) -> frozenset[str]:
    """What a sentence claims: every alphanumeric token except `_RESTATE_IGNORED`.

    Numbers survive at any length and so does every negation — the two ways
    `tokens()` silently throws away information.
    """
    return frozenset(w for w in _ALNUM.findall((text or "").lower())
                     if w not in _RESTATE_IGNORED)


def _agree_on_numbers_and_negations(new_raw: frozenset[str],
                                    old_raw: frozenset[str]) -> bool:
    """True when both texts carry exactly the same numbers and the same negations.

    Containment alone would let `OpenClaw released version 2026.3.23 on
    2026-03-24` into a store that holds `OpenClaw version 2026.3.2 was released on
    2026-03-03` — a new version and a new date, and the second's content is a
    subset of the first's — and would let `The write gate is armed` be refused as
    a restatement of `The write gate is NOT armed`. Both are checked on the RAW
    tokens, so no function word dropped by `_RESTATE_IGNORED` can hide them.
    """
    if {w for w in new_raw if _DIGIT.match(w)} != {w for w in old_raw if _DIGIT.match(w)}:
        return False
    return (new_raw & _RESTATE_NEGATION) == (old_raw & _RESTATE_NEGATION)


def same_claim(new_text: str, old_text: str) -> bool:
    """`new_text` is one claim that `old_text` already makes, worded differently.

    The content words of the two — everything `_RESTATE_IGNORED` leaves after
    articles, the copula/auxiliary and the modals are dropped — contain each other,
    the new side carrying at most `RESTATE_EXTRA` words of its own, AND the pair
    agrees on every number and every negation.

    Forward is the item's own class, the extractor re-filing one sentence in
    another voice and often a word shorter (`... can be replayed ...` beside `... is
    replayed ...`). The reverse arm is what the two newest nights of the leak look
    like — 2026-12-03 adds `worker`, 2026-12-04 adds `test` — so without it the
    entity keeps gaining a row nightly; `RESTATE_EXTRA` and its measurement are
    above. A write that grows by MORE than that word still goes to djev and is
    judged there as an UPDATE, and a write that SWAPS a content word (`... without
    running the full workflow` beside `... the full job`) is neither direction's
    subset and is left to djev too.
    """
    new_raw, old_raw = frozenset(_ALNUM.findall((new_text or "").lower())), \
        frozenset(_ALNUM.findall((old_text or "").lower()))
    new_c = frozenset(w for w in new_raw if w not in _RESTATE_IGNORED)
    old_c = frozenset(w for w in old_raw if w not in _RESTATE_IGNORED)
    if not new_c or not old_c:
        return False        # a sentence of nothing but function words proves nothing
    if not _agree_on_numbers_and_negations(new_raw, old_raw):
        return False
    return (new_c <= old_c
            or (old_c <= new_c and len(new_c - old_c) <= RESTATE_EXTRA))


def restatement_of(fact_text: str, candidates: Sequence[Mapping]) -> int | None:
    """The index of the shortlisted candidate this write restates, else None.

    Only the shortlist is read, so this can fire on no write the gate was not
    already going to put to djev: `SHORTLIST_FLOOR` and `SHORTLIST_K` stay the
    gate's, no threshold moves, and the whole check is one pass over at most
    `SHORTLIST_K` dicts with no model call and no store read.
    """
    for i, cand in enumerate(candidates):
        if same_claim(fact_text, str(cand.get("fact") or "")):
            return i
    return None


def mode() -> str:
    """`LLOYD_FACT_WRITE_GATE`, else `knowledge_graph.write_gate.mode`, else off.

    An unknown value reads as ``off``: a typo must not arm a gate that can
    expire facts.
    """
    raw = os.environ.get(MODE_ENV)
    if raw is None:
        try:
            from app.config import CONFIG
            raw = ((CONFIG.get("knowledge_graph") or {}).get("write_gate") or {}).get("mode")
        except Exception:  # noqa: BLE001
            raw = None
    raw = str(raw or "off").strip().lower()
    return raw if raw in MODES else "off"


@dataclass
class Decision:
    """What the gate concluded about one write, and why."""

    verdict: str = "add"                 # add | noop | update
    reason: str = ""                     # no_candidates | djev_failed | below_threshold | ...
    target: dict | None = None           # the existing fact a noop/update names
    candidates: list[dict] = field(default_factory=list)
    answers: dict[str, dict] = field(default_factory=dict)
    latency_ms: float | None = None
    asked: bool = False

    def as_dict(self) -> dict:
        return {"verdict": self.verdict, "reason": self.reason,
                "target": self.target, "asked": self.asked,
                "latency_ms": None if self.latency_ms is None else round(self.latency_ms, 1),
                "candidates": [{k: c.get(k) for k in ("fact_id", "fact", "jaccard")}
                               for c in self.candidates],
                "answers": self.answers}


def entity_fact_pool(entity: str, exclude_category: str | None = None,
                     limit: int = POOL_LIMIT) -> list[dict]:
    """The entity's ACTIVE facts in every category but `exclude_category`.

    #4680. `gate_write` was handed one (entity, category) file's rows and compared
    every write only against them, so the same claim filed under a SECOND category
    reached an empty shortlist and was written: the live store holds 21 active rows
    for `Recorded LLM step`, every one created in 2026-11 from one document
    (`projects/lloyd/channel-eval/ai-engineer.md`) and spread over five categories
    (`state`, `goal`, `general`, `skill`, `preference`), so no write of that batch
    ever saw a prior copy — while the same gate refused 780 restatements that landed
    in the category they restated. The escape was never the mode, the threshold or
    the shortlist size; it was the pool's width, which is why this function adds rows
    and no constant moves.

    `exclude_category` drops the caller's own category instead of letting `shortlist`
    dedupe it by `fact_id`: the file the caller holds IS the set whose bytes it
    verified, and a row of it appearing twice would spend `SHORTLIST_K = 1` twice.

    Read through `app.kg_store`, which owns `kg.sqlite` — the same store
    `_apply_write` already opens to resolve an UPDATE, and for the same reason: a
    caller holding one fact FILE has no cheap way to name what ELSE the entity has,
    which is exactly what that file cannot show. An absent or unreadable store yields
    nothing rather than raising, so a pool this layer cannot read leaves the gate
    deciding on what it was handed — the same fail-open direction as a djev that never
    answers, and never a write blocked by a read that failed. Rows stamped
    `expired_at` or `invalid_at` are left out, so a superseded claim cannot win a
    shortlist, as the caller's own file already drops its expired rows.
    """
    try:
        from app import kg_store
        rows = kg_store.store().facts_idx.for_entity(entity,
                                                     include_expired=False)
    except Exception:  # noqa: BLE001 - the docstring's fail-open, not a swallow
        return []
    # `id` is the key `shortlist` and `_find` look for; the store's row spells the
    # same value `fact_id`, and a pool row that arrived without an `id` would be an
    # unaddressable candidate.
    return [{**r, "id": r.get("fact_id"), "category": r.get("category", ""),
             "fact": r.get("fact") or "", CROSS_CATEGORY_KEY: True}
            for r in list(rows)[:limit]
            if (r.get("fact") or "").strip()
            and r.get("category") != exclude_category]


def shortlist(fact_text: str, existing: Iterable[Mapping], *,
              floor: float | None = None, k: int | None = None) -> list[dict]:
    """The active existing facts worth asking djev about, best first."""
    floor = SHORTLIST_FLOOR if floor is None else floor
    k = SHORTLIST_K if k is None else k
    new = tokens(fact_text)
    scored = []
    for f in existing:
        if not isinstance(f, Mapping):
            continue
        if f.get("expired_at") or f.get("invalid_at"):
            continue
        text = str(f.get("fact") or "")
        j = jaccard(new, tokens(text))
        if j >= floor:
            scored.append({**dict(f), "jaccard": round(j, 4)})
    scored.sort(key=lambda c: c["jaccard"], reverse=True)
    return scored[:k]


def state_for(entity: str, category: str, fact_text: str,
              candidates: Sequence[Mapping]) -> str:
    body = "\n".join(f"[{i}] {str(c.get('fact') or '')[:FACT_CHARS]}"
                     for i, c in enumerate(candidates))
    return (f"Entity: {entity}\nCategory: {category}\n\n"
            f"EXISTING facts:\n{body}\n\nNEW fact: {fact_text[:FACT_CHARS]}")


def questions_for(candidates: Sequence[Mapping]) -> dict[str, dict]:
    return {f"c{i}": {**QUESTION,
                      "instructions": f"How does the NEW fact relate to existing fact [{i}]?"}
            for i in range(len(candidates))}


def ask(entity: str, category: str, fact_text: str,
        candidates: Sequence[Mapping], *, timeout: float = TIMEOUT_S):
    """The raw djev answers for one write, or None on any failure."""
    from app import djev
    out = djev.ask_sync(state_for(entity, category, fact_text, candidates),
                        questions_for(candidates), timeout=timeout, seam=SEAM,
                        instructions=INSTRUCTIONS)
    if out is None or out.cross_chunk:
        return None
    return out


def verdict_from(answers: Mapping[str, Mapping], candidates: Sequence[Mapping],
                 fact_text: str, *,
                 noop_threshold: float | None = NOOP_THRESHOLD,
                 update_threshold: float | None = UPDATE_THRESHOLD,
                 label_mass_floor: float | None = LABEL_MASS_FLOOR) -> tuple[str, str, int | None]:
    """(verdict, reason, candidate index) from per-candidate answer dicts.

    Pure, so the offline replay and the write path decide identically. NOOP is
    checked first: of the two, it is the one that destroys nothing.
    """
    def prob(i: int, label: str) -> float | None:
        a = answers.get(f"c{i}")
        if not a:
            return None
        if label_mass_floor is not None and float(a.get("label_mass", 0.0)) < label_mass_floor:
            return None
        return float((a.get("probabilities") or {}).get(label, 0.0))

    if noop_threshold is None and update_threshold is None:
        return "add", "uncalibrated", None
    if noop_threshold is not None:
        scored = [(p, i) for i in range(len(candidates))
                  if (p := prob(i, "restated")) is not None]
        if scored:
            p, i = max(scored)
            if p >= noop_threshold:
                return "noop", f"restated p={p:.3f}", i
    if update_threshold is not None:
        # Only a candidate the new text contains may be expired, so the best
        # superseded one among THOSE — not the argmax, which could hide one.
        scored = [(p, i) for i in range(len(candidates))
                  if (p := prob(i, "superseded")) is not None
                  and contains(fact_text, str(candidates[i].get("fact") or ""))]
        if scored:
            p, i = max(scored)
            if p >= update_threshold:
                return "update", f"superseded p={p:.3f}, contained", i
    return "add", "below_threshold", None


def decide(entity: str, category: str, fact_text: str,
           existing: Iterable[Mapping], *, cross_category: Iterable[Mapping] = (),
           timeout: float = TIMEOUT_S) -> Decision:
    """The gate's decision for one write. Never raises.

    `cross_category` (#4680) is the entity's active facts in its OTHER categories.
    They join the shortlist and nothing else: the threshold, `SHORTLIST_K`, the
    question, the fail-open and the value returned in `verdict_from` all read the
    same whether a candidate came from the target file or the pool, and `target`
    naming a pool row is answered by `_find` finding no such row in `existing`.
    """
    try:
        cands = shortlist(fact_text, [*existing, *cross_category])
        if not cands:
            return Decision(reason="no_candidates")
        same = restatement_of(fact_text, cands)
        if same is not None:
            # Decided in Python, so djev is never asked and `asked` stays False: the
            # canvas would only add a second, noisier opinion on a question this
            # check has already answered exactly. NOTHING is expired by this verdict
            # in any mode — it is a NOOP, and under `noop` a NOOP suppresses and
            # stamps nothing; `target` names the row for the caller's log line only.
            c = cands[same]
            return Decision(verdict="noop", reason=RESTATE_REASON,
                            target={"fact_id": c.get("id") or c.get("fact_id"),
                                    "fact": c.get("fact"),
                                    "jaccard": c.get("jaccard")},
                            candidates=cands)
        t0 = time.perf_counter()
        out = ask(entity, category, fact_text, cands, timeout=timeout)
        latency = (time.perf_counter() - t0) * 1e3
        if out is None:
            return Decision(reason="djev_failed", candidates=cands, asked=True,
                            latency_ms=latency)
        answers = {k: a.as_dict() for k, a in out.answers.items()}
        verdict, reason, idx = verdict_from(answers, cands, fact_text)
        target = None
        if idx is not None:
            c = cands[idx]
            target = {"fact_id": c.get("id") or c.get("fact_id"),
                      "fact": c.get("fact"), "jaccard": c.get("jaccard")}
        return Decision(verdict=verdict, reason=reason, target=target,
                        candidates=cands, answers=answers, latency_ms=latency,
                        asked=True)
    except Exception as exc:  # noqa: BLE001 — every failure is ADD
        logger.debug("fact write gate failed open: %s", exc)
        return Decision(reason=f"error:{type(exc).__name__}")


def gate_write(entity: str, category: str, fact_text: str, existing: list,
               *, cross_category: Iterable[Mapping] = (),
               read_pool: bool = True,
               mode_: str | None = None, now_iso: str | None = None,
               source_doc: str | None = None) -> tuple[str, Decision | None]:
    """Decide one write against the entity's active facts and apply what `mode`
    allows. Returns (the verdict the write TOOK, the decision or None).

    Called inside the caller's file lock with the list it is about to write
    back, so an UPDATE is one more mutation of that list — the target's
    `expired_at` stamped in place, never removed — and lands in the same
    atomic write as the new fact. `existing` is the category file's list:
    one file per (entity, category) is exactly "the entity's facts in the
    same category", and it is the ONLY list this function may mutate.

    `cross_category` (#4680) widens what the write is JUDGED against, never what it
    may touch: the entity's active facts from its other categories, judged at the
    same thresholds. A NOOP on one of those suppresses this write and destroys
    nothing; an UPDATE on one cannot be applied, because `_find` searches `existing`
    and a pool row is not in it, so the verdict degrades to ADD rather than the gate
    retiring a row in a file this write holds no lock on. `read_pool` is for a caller
    that already holds the pool (the extractor, which reads it once per pass, and
    tests): False keeps the old one-category behaviour and is what the interactive
    `fact_add` path keeps, since the 0.8 cutoff was calibrated same-category.
    """
    m = mode_ or mode()
    if m == "off":
        return "add", None
    if read_pool:
        cross_category = [*cross_category,
                          *entity_fact_pool(entity, exclude_category=category)]
    d = decide(entity, category, fact_text, existing,
               cross_category=cross_category)
    took = d.verdict
    if m == "shadow" or (m == "noop" and took == "update"):
        took = "add"
    if took == "update":
        target = _find(existing, d.target)
        if target is None:
            took = "add"            # the named fact moved; never guess another
        else:
            target["expired_at"] = now_iso or datetime.datetime.now(
                datetime.timezone.utc).isoformat()
    log_decision(entity, category, fact_text, d, mode_=m, applied=took,
                 source_doc=source_doc)
    return took, d


def _find(existing: list, target: Mapping | None):
    """The one active entry the decision named: same id AND same text."""
    if not target:
        return None
    hits = [f for f in existing if isinstance(f, dict)
            and f.get("id") == target.get("fact_id")
            and str(f.get("fact") or "") == str(target.get("fact") or "")
            and not (f.get("expired_at") or f.get("invalid_at"))]
    return hits[0] if len(hits) == 1 else None


def log_decision(entity: str, category: str, fact_text: str, decision: Decision,
                 *, mode_: str, applied: str, source_doc: str | None = None) -> None:
    """One jsonl row per decision the gate TOOK.

    The un-asked ADDs (`no_candidates`, `djev_failed`, `error:*`) stay out of the
    log: they are most of the writes and record nothing but a non-decision. Since
    #4842 one un-asked verdict IS logged — a deterministic `restated_noop`, which
    suppressed a write and is exactly the row the leak is measured by, so `asked`
    alone cannot be the condition.
    """
    if not decision.asked and decision.reason != RESTATE_REASON:
        return
    try:
        from app.paths import FACT_WRITE_GATE_LOG
        row = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
               "mode": mode_, "applied": applied, "entity": entity,
               "category": category, "fact": fact_text, "source_doc": source_doc,
               **decision.as_dict()}
        FACT_WRITE_GATE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(FACT_WRITE_GATE_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — the log never costs the write
        pass
