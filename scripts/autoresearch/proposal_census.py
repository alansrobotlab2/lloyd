"""What did each autoresearch round actually *vary*? (#5178, report-only).

Every other instrument on this loop reads it from the **decision** side:
:mod:`scripts.autoresearch.promote` decides, :mod:`scripts.autoresearch.coverage_leg`
scores per-task legs, :mod:`scripts.autoresearch.promotion_fp_rate` measures the gate's
false-positive rate over promoted rounds, and
:mod:`scripts.autoresearch.prediction_ledger` asks whether the proposer knew which
number it would move. None of them asks whether the **proposal stream** is searching at
all. Mini-Frontier-Lab (Meta FAIR / Stanford / UC Berkeley / Princeton / UW, 2026-12-10)
audited 357 agent trials and typed each by what it *did* rather than what it scored —
delivered 30 %, tuned the same approach 22 %, retrained 13 %, rebuilt 12 %, pivoted to a
genuinely new approach 4 % — and headlined the behavioural finding "agents act as
stubborn optimizers but not as real human scientists". This module is the same
post-hoc behavioural audit over the ledger this box already writes, and it costs no
compute beyond the runs it reads.

Why a typed census rather than another score
    Standing problem 5 of ``eval/lloyd_profile.md`` is "Autoresearch signal: hypotheses
    are noisy". If the generator keeps re-offering one class of overlay, every round
    burns a bench run inside a region the ledger already refused, the FP-rate instrument
    reads that as judge noise when it is duplication, and there is no number with which
    to justify *or* reject a diversity mechanism. The only repetition guard in the
    generator is prose: ``hypothesis_generator.py`` prints a
    "Recent losing variants (avoid repeating these approaches)" section. Prose names no
    hash, so nothing here can be confused with an enforcement point.

    The ledger cannot answer the question by itself: its own ``target_surface`` field is
    constant (``prompts`` on 1215 of the 1288 decision rows measured at triage). The
    typing input is the variant record — ``variants/<id>/variant.json``'s
    ``edits[].path`` / ``overlay_files`` — which is why this module reads the variant
    store and only joins the ledger for ``promoted`` and the reason histogram.

Two measures, deliberately not one number
    *duplicate overlay* — a non-empty overlay whose content hash already appeared
    earlier in ``created_at`` order. That is a pure search-breadth fact.
    *repeat* — a non-empty overlay whose hash already appeared on an **earlier** variant
    whose ``decision`` row says ``promoted: false``. That is the "stubborn optimizer"
    count. A re-offered overlay is not automatically waste: #595's triage showed that a
    change in tie semantics alone flipped 551 of 552 ledger refusals, so an overlay
    refused once can legitimately pass later. The repeat rate is therefore reported
    beside the duplicate rate and is never summed into a defect count.

    Empty ``edits`` are their own typed class *and* outside both denominators. 484 of
    the 2136 readable variant records at triage carry ``edits: []`` (round baselines and
    placebo-less controls); hashing an empty list collapses all of them onto one value,
    which made a naive first-pass duplicate rate read 24.4 % where the non-empty-overlay
    rate is ~1.8 % — a 10x-wrong headline. ``no-edits`` is excluded by construction, not
    by a filter a later edit can drop.

    What is *not* scored here: the automod side of this box is rigid on purpose ("do not
    invent a bad build"), so proposal diversity (a search property) and automod
    procedural rigidity (an intended invariant) are different things and only the first
    is measured.

Report-only, and built so it stays that way
    Nothing in :mod:`scripts.autoresearch.promote` or the dispatch path reads a census
    figure. The item's own acceptance rule says what a fired trigger does — it *names* a
    deterministic duplicate-overlay refusal at dispatch as the follow-up; whether to add
    one is a gate-semantics ruling this round does not make, for the same reason #4890
    and #5107 shipped mute.

Run it over the live store (read-only) with::

    cd ~/lloyd && .venvs/lloyd/bin/python -m scripts.autoresearch.proposal_census
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import paths  # noqa: E402

from .promotion_fp_rate import DEFAULT_LEDGER, decision_rows  # noqa: E402

#: Variant records live beside the ledger, one directory per proposal.
DEFAULT_VARIANTS_DIR = DEFAULT_LEDGER.parent / "variants"

#: Where a run publishes its dated artifact: the runtime data root, declared in
#: `app/paths.py` rather than spelled here, because `architecture/data-home.md`
#: requires every data path to come from `app.paths` and a run's output must never
#: resolve into the code tree (#5238). It used to be the tracked
#: `eval/measurements/` inside the checkout — the dated-`.md` convention of the
#: committed measurements already there — but those files are the RECORD of runs
#: somebody kept, while this is a NEW file every run: each hand-run left one more
#: `??` stray in a tracked directory, `git merge --ff-only` aborts over an untracked
#: twin whatever its bytes (#5194), and the automod dirty-path overlap guard refused
#: every round that would track it, so the artifact was unlandable by construction.
#: The split #2455 made for the djev name-prior probe: the tree is what an instrument
#: READS, `app.paths` is where it WRITES.
ARTIFACT_DIR = paths.EVAL_MEASUREMENTS_DIR
ARTIFACT_STEM = "autoresearch-proposal-census"

#: The three single-file axes the census names by name. Everything that is not exactly
#: one of these, and is not `no-edits`, is `other`.
NAMED_AXES = ("SOUL.md", "MEMORY.md", "USER.md")
NO_EDITS = "no-edits"
OTHER = "other"

#: Printed verbatim in every artifact header, because a type that is not reproducible
#: is a judgement and the item bars an LLM classifier from making it.
TYPE_RULE = """\
1. `edits` missing or empty                        -> `no-edits`
2. otherwise P = { basename(e["path"]) for e in edits if e["path"] }
   if P is empty: P = { basename(f) for f in overlay_files }
   if P is still empty                             -> `other`
3. P == {"SOUL.md"}                               -> `SOUL.md`
   P == {"MEMORY.md"}                             -> `MEMORY.md`
   P == {"USER.md"}                               -> `USER.md`
4. any other set (multi-file, or any other file)   -> `other`

`target_surface`, `description` and `hypothesis` prose are never read by the type:
`target_surface` is constant on the live store, so it cannot say what a variant varied.

OVERLAY HASH = sha256 of canonical JSON `{"axis": <class>, "edits": [ {path, anchor,
replacement} sorted by that JSON ]}`. A `no-edits` variant has NO hash, so it enters
neither the duplicate numerator nor the duplicate denominator."""

#: The item's trigger, quoted as code so no reader re-members the bar.
#:   dominant axis > 50 % of typed variants  OR  repeat count > 0  ->  name the follow-up
DOMINANT_TRIGGER = 0.5

#: The two coverage-leg refusal classes, whose combined share the artifact reports
#: because the item's own acceptance text turns on them.
COVERAGE_CLASSES = ("partial_heldout_coverage", "partial_targeted_coverage")

#: Last line of every artifact, so "where is the verdict" is never a scroll.
VERDICT_PREFIX = "VERDICT:"

REPORT_ONLY = ("report-only: NO promotion, dispatch or gate decision reads a figure "
               "from this artifact — nothing in `promote.evaluate_promotion` reads a "
               "census value")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── clause 1: the deterministic type and the overlay hash ────────────────────

def axis_class(record: dict[str, Any]) -> str:
    """One typed axis per variant, derived ONLY from its `variant.json` edit paths.

    The rule is :data:`TYPE_RULE`, printed verbatim in the artifact. Deterministic and
    total: every record lands in exactly one class, and prose never tips it — the live
    `hypothesis` field is free text and `target_surface` is constant.
    """
    edits = record.get("edits") or []
    if not isinstance(edits, list) or not edits:
        return NO_EDITS
    paths = {Path(str(e.get("path"))).name for e in edits
             if isinstance(e, dict) and e.get("path")}
    if not paths:
        files = record.get("overlay_files") or []
        paths = {Path(str(f)).name for f in files if f}
    if not paths:
        return OTHER
    if len(paths) == 1:
        only = next(iter(paths))
        if only in NAMED_AXES:
            return only
    return OTHER


def overlay_hash(record: dict[str, Any]) -> str | None:
    """Content hash of (changed axis + overlay text), or ``None`` for `no-edits`.

    Edit order is normalised away — the same two edits written in the opposite order is
    the same proposal — but every field of an edit is in the hash, so a re-anchored edit
    or a re-worded replacement is a different overlay and correctly does not count as a
    repeat. Returning ``None`` for an empty edit list is what keeps the 484 no-edit
    records out of a denominator they would otherwise dominate.
    """
    edits = record.get("edits") or []
    if not isinstance(edits, list) or not edits:
        return None
    normalised = sorted(
        ({"path": str(e.get("path", "")), "anchor": str(e.get("anchor", "")),
          "replacement": str(e.get("replacement", ""))}
         for e in edits if isinstance(e, dict)),
        key=lambda d: json.dumps(d, sort_keys=True, ensure_ascii=False))
    if not normalised:
        return None
    blob = json.dumps({"axis": axis_class(record), "edits": normalised},
                      sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def reason_class(reason: object) -> str:
    """Refusal reason normalised to the gate's class, never the per-run detail after it.

    The class is the leading identifier. Cutting on the first space or parenthesis alone
    was not enough: the live store carries two delimiters — `partial_heldout_coverage (9
    of 10 scored)` and `deadline_stopped: stopped after 900s` — and on the second one a
    space-or-paren cut published a bucket named `deadline_stopped:`, splitting one refusal
    class across two rows of the histogram this artifact is read for.
    """
    text = str(reason or "").strip()
    head = re.match(r"\w+", text)
    if head:
        return head.group(0)
    return text.split()[0] if text else "unspecified"


# ── store reads ──────────────────────────────────────────────────────────────

def load_variants(variants_dir: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """``(typed records in created_at order, scan coverage)`` over the variant store.

    One dict per readable ``variant.json``: ``variant_id``, ``created_at``, ``axis``,
    ``overlay_hash``, ``n_edits``. A directory with no manifest is counted in ``scan``
    rather than vanishing, because the denominator the artifact publishes has to be
    auditable against ``ls variants | wc -l``. Records sort by ``(created_at,
    variant_id)``; that order is what "EARLIER" means for the repeat rule.
    """
    records: list[dict[str, Any]] = []
    scan = {"directories": 0, "readable": 0, "missing_manifest": 0, "unreadable": 0}
    if not variants_dir.is_dir():
        raise FileNotFoundError(f"no variant store at {variants_dir}")
    for d in sorted(p for p in variants_dir.iterdir() if p.is_dir()):
        scan["directories"] += 1
        manifest = d / "variant.json"
        if not manifest.exists():
            scan["missing_manifest"] += 1
            continue
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            scan["unreadable"] += 1
            continue
        if not isinstance(raw, dict):
            scan["unreadable"] += 1
            continue
        edits = raw.get("edits") or []
        records.append({"variant_id": str(raw.get("variant_id") or d.name),
                        "created_at": str(raw.get("created_at") or ""),
                        "axis": axis_class(raw),
                        "overlay_hash": overlay_hash(raw),
                        "n_edits": len(edits) if isinstance(edits, list) else 0})
        scan["readable"] += 1
    records.sort(key=lambda r: (r["created_at"], r["variant_id"]))
    return records, scan


def load_decisions(ledger_path: Path) -> list[dict[str, Any]]:
    """Every ``event == "decision"`` row, read by the SAME reader as #428's instrument.

    Reusing :func:`promotion_fp_rate.decision_rows` is deliberate: two instruments
    reading one 48 MB store with two parsers is how the two halves start disagreeing
    about what a row is.
    """
    return decision_rows(ledger_path)


# ── clause 2 + 3: the measures ───────────────────────────────────────────────

def _share(num: int, den: int) -> float | None:
    return None if den <= 0 else round(num / den, 4)


def measure(records: list[dict[str, Any]], decisions: list[dict[str, Any]], *,
            scan: dict[str, int] | None = None,
            ledger_path: Path | None = None) -> dict[str, Any]:
    """The whole census, as data. Deterministic over (records, decisions)."""
    scan = scan or {}
    by_variant: dict[str, dict[str, Any]] = {}
    for row in decisions:
        vid = str(row.get("variant_id") or "")
        if vid:
            by_variant.setdefault(vid, row)

    counts = Counter(r["axis"] for r in records)
    total = len(records)
    typed = [{"axis": axis, "count": n, "share": _share(n, total)}
             for axis, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))]
    dominant_axis = typed[0]["axis"] if typed else None
    dominant_share = typed[0]["share"] if typed else None

    denominator = sum(1 for r in records if r["overlay_hash"])

    duplicates = 0
    repeats = 0
    seen: set[str] = set()
    refused_seen: set[str] = set()
    for r in records:
        h = r["overlay_hash"]
        if not h:
            continue
        if h in seen:
            duplicates += 1
        if h in refused_seen:
            repeats += 1
        seen.add(h)
        row = by_variant.get(r["variant_id"])
        if row is not None and not row.get("promoted"):
            refused_seen.add(h)

    axes_per_round: dict[str, set[str]] = defaultdict(set)
    for r in records:
        row = by_variant.get(r["variant_id"])
        rid = str((row or {}).get("round_id") or "")
        if rid:
            axes_per_round[rid].add(r["axis"])
    per_round = [len(v) for v in axes_per_round.values()]

    reasons = Counter(reason_class(row.get("reason")) for row in decisions)
    coverage = sum(n for cls, n in reasons.items() if cls in COVERAGE_CLASSES)
    stamps = [str(row.get("created_at") or "") for row in decisions
              if row.get("created_at")]
    variant_stamps = [r["created_at"] for r in records if r["created_at"]]

    return {
        "ledger_path": str(ledger_path) if ledger_path else None,
        "decision_rows": len(decisions),
        "promoted_rows": sum(1 for row in decisions if row.get("promoted")),
        "ledger_min": min(stamps) if stamps else None,
        "ledger_max": max(stamps) if stamps else None,
        "variant_min": min(variant_stamps) if variant_stamps else None,
        "variant_max": max(variant_stamps) if variant_stamps else None,
        "scan": {**{"directories": 0, "readable": 0, "missing_manifest": 0,
                    "unreadable": 0}, **scan},
        "typed": typed,
        "typed_total": total,
        "dominant_axis": dominant_axis,
        "dominant_share": dominant_share,
        "duplicate": {"count": duplicates, "n": denominator,
                      "share": _share(duplicates, denominator)},
        "repeat": {"count": repeats, "n": denominator,
                   "share": _share(repeats, denominator)},
        "scored_variants": sum(1 for r in records if r["variant_id"] in by_variant),
        "distinct_axis_per_round": {
            "rounds": len(per_round),
            "mean_axes": round(sum(per_round) / len(per_round), 2) if per_round else None,
            "max_axes": max(per_round) if per_round else None,
            "histogram": dict(sorted(Counter(per_round).items())),
        },
        "refusal_histogram": [{"reason": cls, "count": n,
                               "share": _share(n, len(decisions))}
                              for cls, n in sorted(reasons.items(),
                                                   key=lambda kv: (-kv[1], kv[0]))],
        "coverage_count": coverage,
        "coverage_share": _share(coverage, len(decisions)),
        "coverage_dominated": bool(decisions) and coverage * 2 > len(decisions),
    }


def verdict(stats: dict[str, Any]) -> str:
    """The item's own rule, one line, last in the artifact.

    ``dominant axis > 50 % of typed variants`` **or** ``repeat count > 0`` names the
    follow-up (a deterministic duplicate-overlay refusal at dispatch) with the counts
    cited; both clean records that the proposal stream is not collapsed. A clean census
    is a pass, not a failure of the item — so the clean branch says so and asks for no
    code change.
    """
    share = stats["dominant_share"]
    axis = stats["dominant_axis"] or "none"
    dom_hit = share is not None and share > DOMINANT_TRIGGER
    rep_hit = stats["repeat"]["count"] > 0
    dom_txt = (f"dominant axis `{axis}` is {100 * share:.2f}% of {stats['typed_total']} "
               f"typed variants" if share is not None else "no variants to type")
    rep = stats["repeat"]
    rep_txt = (f"repeat count is {rep['count']} of {rep['n']} non-empty-overlay variants"
               if rep["n"] else "repeat count is 0 (no non-empty-overlay variants)")
    if dom_hit or rep_hit:
        why = " and ".join(t for t, hit in ((f"{dom_txt} (> {100 * DOMINANT_TRIGGER:.0f}% rule)",
                                             dom_hit),
                                            (rep_txt + " (> 0)", rep_hit)) if hit)
        return (f"{VERDICT_PREFIX} TRIGGER FIRED — {why}. The follow-up this census names "
                f"is a deterministic duplicate-overlay refusal at dispatch, cited on "
                f"{rep['count']} re-offered overlay(s) hashing equal to an earlier refused "
                f"variant and a dominant axis of {axis}. This census is report-only: no "
                f"dispatch-side refusal is implemented here, and adding one is a "
                f"gate-semantics ruling this round does not make.")
    return (f"{VERDICT_PREFIX} CLEAN — {dom_txt} is at or under the "
            f"{100 * DOMINANT_TRIGGER:.0f}% bar and {rep_txt}, so the proposal stream is "
            f"not collapsed. No follow-up is owed and no code change is warranted.")


# ── clause 4: the artifact ──────────────────────────────────────────────────

def _pct(share: float | None) -> str:
    return "n/a" if share is None else f"{100 * share:.2f}%"


def _span(low: str | None, high: str | None, rows: int) -> str:
    if not low or not high:
        return f"none ({rows} decision rows)"
    return f"{low} → {high}"


def artifact_path_for(now: datetime, out: Path | None = None,
                      artifact_dir: Path | None = None) -> Path:
    """This run's artifact path: ``<stem>-<YYYY-MM-DD>.md``, dated on its face.

    The date is the point: an undated census is a number that silently goes stale, and
    the item's risk section is explicit that no later reader may take these figures as
    current.
    """
    if out is not None:
        return Path(out)
    return Path(artifact_dir or ARTIFACT_DIR) / f"{ARTIFACT_STEM}-{now:%Y-%m-%d}.md"


def render(stats: dict[str, Any], *, now: datetime,
           variants_dir: Path | None = None) -> str:
    """The markdown artifact: rule first, then one section per claim it publishes."""
    scan = stats["scan"]
    lines: list[str] = [
        f"# Autoresearch proposal census — {now:%Y-%m-%d}",
        "",
        f"Run: `{now.isoformat(timespec='seconds')}` · {REPORT_ONLY}",
        "",
        f"- ledger: `{stats['ledger_path']}`",
        f"- decision rows read: {stats['decision_rows']} "
        f"(promoted: true on {stats['promoted_rows']})",
        f"- ledger rows covered: {_span(stats['ledger_min'], stats['ledger_max'], stats['decision_rows'])}",
        f"- variant store: `{variants_dir}`",
        f"- variant records: {scan['directories']} directories, {scan['readable']} with a "
        f"`variant.json`, {scan['missing_manifest']} without one, {scan['unreadable']} unreadable",
        f"- variant records covered: {_span(stats['variant_min'], stats['variant_max'], scan['readable'])}",
        f"- typed over: proposed variants (every readable `variant.json`), "
        f"n={stats['typed_total']}. scored variants (one decision row): "
        f"{stats['scored_variants']}. Proposals outnumber scored variants, so these two "
        f"denominators are stated separately and never mixed.",
        f"- distinct typed axes over the window: {len(stats['typed'])}",
        "",
        "## Type rule (deterministic — no LLM classifier anywhere in this run)",
        "",
        "```",
        TYPE_RULE,
        "```",
        "",
        "## Typed distribution and refusal-reason histogram",
        "",
        "Both tables come off THIS run, over the same window, so a repeat-dominant axis",
        "and a coverage- or win-fraction-dominant refusal reason can be read as one story",
        "or two instead of one from today and one from a closed item's snapshot.",
        "",
        "| typed axis | count | share of typed variants |",
        "| --- | ---: | ---: |",
    ]
    for row in stats["typed"]:
        lines.append(f"| `{row['axis']}` | {row['count']} | {_pct(row['share'])} |")
    lines += ["",
              f"- dominant axis: `{stats['dominant_axis']}` at "
              f"{_pct(stats['dominant_share'])} of {stats['typed_total']} typed variants "
              f"(item's trigger: > {100 * DOMINANT_TRIGGER:.0f}%)",
              "",
              "| decision reason class | count | share of decisions |",
              "| --- | ---: | ---: |"]
    for row in stats["refusal_histogram"]:
        lines.append(f"| `{row['reason']}` | {row['count']} | {_pct(row['share'])} |")
    lines += [""]
    if stats["decision_rows"]:
        lines.append(f"- coverage legs dominate: {stats['coverage_count']} of "
                     f"{stats['decision_rows']} decisions ({_pct(stats['coverage_share'])}) "
                     f"are a coverage leg (`partial_heldout_coverage` / "
                     f"`partial_targeted_coverage`), so on the refusal side proposal "
                     f"diversity is not the binding constraint; the typed-axis share is "
                     f"the only live signal this census adds.")
    lines += [
        "",
        "## Duplicates and repeats",
        "",
        f"- duplicate overlays: {stats['duplicate']['count']} of "
        f"{stats['duplicate']['n']} non-empty-overlay variants "
        f"({_pct(stats['duplicate']['share'])}) hashed equal to an EARLIER variant. "
        f"`no-edits` variants ({next((r['count'] for r in stats['typed'] if r['axis'] == NO_EDITS), 0)}) "
        f"have no hash and are in neither this numerator nor this denominator.",
        f"- repeats against an earlier REFUSED variant: {stats['repeat']['count']} of "
        f"{stats['repeat']['n']} non-empty-overlay variants "
        f"({_pct(stats['repeat']['share'])}), by `created_at` order against a variant "
        f"whose `decision` row has `promoted: false`.",
        "- a repeat is not a defect count: a previously refused overlay can pass under "
        "changed gate semantics (#595's triage flipped 551 of 552 ledger refusals on tie "
        "semantics alone), so the retry question is separate from this rate.",
        "",
        "## Distinct typed axes per round",
        "",
        "Scored variants only: a `variant.json` records no round id, so per-round breadth",
        "is measurable only where a `decision` row supplies one, and that is stated here",
        "rather than hidden inside the word \"round\".",
        "",
        "```",
        json.dumps(stats["distinct_axis_per_round"], sort_keys=True),
        "```",
        "",
        "## Scope and continuity",
        "",
        "- window: the ledger's own row stamps above, which is the whole store as it "
        "stands at run time — no window was cut, so the distribution is a property of "
        "every round in it, not of the current generator alone.",
        "- the generator's contract changed INSIDE that window (the prediction-required "
        "proposal shape, `hypothesis_generator._validate_prediction`, landed 2026-12-11). "
        "Read the distribution as spanning that change; a later run over a narrower window "
        "is the check for whether it moved anything.",
        "- proposal diversity is an autoresearch search property. Automod's procedural "
        "rigidity is an intended invariant (\"do not invent a bad build\") and is out of "
        "scope here: no single number scores both.",
        "- this artifact is re-runnable and its numbers age: the run stamp and both date "
        "spans above are what make a later reader trust or discard them.",
        "",
        verdict(stats),
        "",
    ]
    return "\n".join(lines)


def run(*, ledger_path: Path = DEFAULT_LEDGER, variants_dir: Path = DEFAULT_VARIANTS_DIR,
        now: datetime | None = None, out: Path | None = None,
        artifact_dir: Path | None = None) -> Path:
    """Measure the store as it stands and write one dated artifact. Writes nothing else.

    Reads only the ledger and the variant manifests; the artifact is the single file this
    module creates, so a run over the live store cannot add a series file, a cache, or a
    lock to the directory it is measuring.
    """
    now = now or _now()
    variants_dir = Path(variants_dir)
    if not variants_dir.is_dir():
        raise FileNotFoundError(f"no variant store at {variants_dir}")
    records, scan = load_variants(variants_dir)
    decisions = load_decisions(Path(ledger_path))
    stats = measure(records, decisions, scan=scan, ledger_path=Path(ledger_path))
    path = artifact_path_for(now, out=out, artifact_dir=artifact_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(stats, now=now, variants_dir=variants_dir), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER,
                    help="research ledger to join for promoted/refused status")
    ap.add_argument("--variants-dir", type=Path, default=DEFAULT_VARIANTS_DIR,
                    help="the variant store that supplies the typed axis")
    ap.add_argument("--out", type=Path, default=None,
                    help=f"artifact path (default {ARTIFACT_STEM}-<date>.md in "
                         f"{ARTIFACT_DIR})")
    ap.add_argument("--artifact-dir", type=Path, default=None,
                    help="publish directory, when --out is not a full path")
    args = ap.parse_args(argv)
    path = run(ledger_path=args.ledger, variants_dir=args.variants_dir,
               out=args.out, artifact_dir=args.artifact_dir)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
