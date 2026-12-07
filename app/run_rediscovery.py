"""#4969 Arm A: the deterministic same-production detector over provenance records.

Asks one question of the records `app/run_provenance.py` emits - *had the fleet
already made this?* - with two cheap stages and no model: first a sha256 of the
produced artifact's bytes, then a sha256 of its normalized text. A hit is a
production whose content an earlier production of the same source kind already
published, and the report carries how far back the earliest such ancestor was.

The two stages are ordered and named separately because they answer different
accusations. A byte-identical re-run is a machine repeating itself; a
whitespace-and-case-identical re-run is a job that regenerated the same document
after a reflow. Neither is the interesting failure: a note that rewords and
re-paths an earlier note's substance sails through both, which is why the paper
this instrument came from reports its cosine-family incumbent peaking at
``INCUMBENT_COSINE_PEAK`` and reaching *exactly zero* on the disguised regime,
and why a reasoning-judge arm (Arm B) is the thing that has to beat that number.
Arm B is **not in this module** and not in this round - it needs hand-labelled
pairs, and an arm evaluated against labels its own author wrote is not an
evaluation. What ships here is the deterministic half plus the denominator, so
the judge arm inherits a comparison instead of a claim.

Nothing acts on the output. Every published row and the report itself carry
``gated_on: null``: no gate, promotion, dispatch decision or memory-write path
reads a single byte of this, per the source's own stated limit that pathology
detectors are diagnostic instruments and per #588, which was closed by hand once
a provenance lookup turned out to be worth less as a dispatch rule than as a
measurement.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from app import paths
from app.run_provenance import (PRODUCED_NONE, normalize_text, stamp,
                                write_jsonl)
from eval.stats import wilson_ci

#: The reference point this item's source supplies: the best accuracy any
#: cosine-family operator reached on the paper's three-regime triplet battery,
#: over SME baselines where 4B code embeddings scored 0.5 / 0.2 / exactly 0.0 and
#: a syntax-tree-guarded AST variant collapsed the same way. Any judge arm that
#: cannot beat 0.54 on the disguised regime is dropped, not tuned.
INCUMBENT_COSINE_PEAK = 0.54

#: The paper's own worst-case depth: branches re-produced a program from as far
#: back as seven generations in searches generating ~25,000 candidates per
#: problem. Lloyd's maximum observed ancestor gap is reported against this.
PAPER_MAX_ANCESTOR_GAP = 7

#: Stage names, published so a reader can tell which kind of repetition fired.
METHOD_CONTENT_HASH = "content_hash"
METHOD_NORMALIZED_TEXT = "normalized_text"

GATED_ON = None

#: Arm B's status in this artifact, stated rather than left absent, so the next
#: pass inherits an unfinished measurement and not an implied result.
ARM_B_STATUS = "not_evaluated: needs hand-labelled pairs (owed-check)"


@dataclass(frozen=True)
class Production:
    """One comparable production, positioned in its source's ordering."""

    run_id: str
    ref: str | None
    generation: int
    sha256: str | None
    norm_sha256: str | None
    tokens_in: int = 0
    tokens_out: int = 0
    completed_at: str | None = None
    cost_usd: float = 0.0
    #: How many of this production's ``usage.db`` rows carried a non-zero price.
    #: Zero alongside a non-zero ``tokens_in`` is what an unpriced store looks like,
    #: and it is the only thing that lets the report distinguish "this production
    #: cost nothing" from "nobody records a price for it".
    priced_rows: int = 0


@dataclass(frozen=True)
class ArmHit:
    """Arm A's verdict on one candidate against its own ancestors."""

    hit: bool
    method: str | None = None
    ancestor_run_id: str | None = None
    ancestor_ref: str | None = None
    ancestor_generation: int | None = None
    gap: int | None = None


NO_HIT = ArmHit(hit=False)


def _digest(value: str | None) -> str | None:
    return value if value and value != PRODUCED_NONE else None


def normalized_digest(text: str) -> str:
    """sha256 of ``normalize_text(text)`` - Arm A's second stage on its own.

    Exposed because the detector's whole claim is that stage two fires where
    stage one misses, and a test that cannot feed it raw text can only check the
    constant, which proves nothing about a reflowed document.
    """
    import hashlib

    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def arm_a(candidate: Production, ancestors: Sequence[Production]) -> ArmHit:
    """Hit/no-hit for ``candidate`` against ``ancestors``, nearest first.

    Stage one is the byte hash; stage two is the normalized-text hash, which is
    the stage that survives a reflowed layout or a changed case. Ancestors are
    scanned nearest-first so the reported ``gap`` is the *closest* repetition -
    the actionable one - while the fleet-level ``max_ancestor_gap`` is collected
    across every hit and so still shows the deepest rediscovery the window holds.
    A candidate with no readable content is a non-hit with no method: it is not
    evidence of anything, and `measure` keeps it out of the denominator instead
    of letting it dilute the share toward zero.
    """
    ordered = sorted(ancestors, key=lambda p: -p.generation)
    if candidate.sha256:
        for ancestor in ordered:
            if ancestor.sha256 and ancestor.sha256 == candidate.sha256:
                return ArmHit(True, METHOD_CONTENT_HASH, ancestor.run_id, ancestor.ref,
                              ancestor.generation, candidate.generation - ancestor.generation)
    if candidate.norm_sha256:
        for ancestor in ordered:
            if ancestor.norm_sha256 and ancestor.norm_sha256 == candidate.norm_sha256:
                return ArmHit(True, METHOD_NORMALIZED_TEXT, ancestor.run_id, ancestor.ref,
                              ancestor.generation, candidate.generation - ancestor.generation)
    return NO_HIT


def _sortable(record: Mapping[str, Any]) -> tuple[str, str]:
    return (str(record.get("completed_at") or ""), str(record.get("run_id") or ""))


def productions_from_records(records: Iterable[Mapping[str, Any]]) -> list[Production]:
    """Comparable productions of one source, oldest first, numbered from 1.

    Generation numbering happens over *every* named production of the source, but
    only productions with a readable artifact become comparable rows. That
    distinction is the whole denominator argument: a source that names 180
    artifacts and lets 21 of them be blank still has 180 positions in its own
    history, and an instrument that renumbered around the blanks would quietly
    shorten every gap it then reported.
    """
    rows = sorted(records, key=_sortable)
    productions: list[Production] = []
    for generation, record in enumerate(rows, start=1):
        sha = _digest(record.get("artifact_sha256"))
        norm = _digest(record.get("artifact_norm_sha256"))
        if not sha and not norm:
            continue
        productions.append(Production(
            run_id=str(record.get("run_id")),
            ref=record.get("produced_ref"),
            generation=generation,
            sha256=sha,
            norm_sha256=norm,
            tokens_in=int(record.get("tokens_in") or 0),
            tokens_out=int(record.get("tokens_out") or 0),
            completed_at=record.get("completed_at"),
            cost_usd=float(record.get("cost_usd") or 0.0),
            priced_rows=int(record.get("priced_rows") or 0)))
    return productions


@dataclass
class Measurement:
    """The published numbers, with their denominator stated next to the share."""

    source: str
    window_days: int
    productions_total: int = 0
    productions_named: int = 0
    productions_comparable: int = 0
    rediscovered: int = 0
    share: float | None = None
    share_ci95: list[float] | None = None
    max_ancestor_gap: int | None = None
    deepest_hit_against_paper: str = ""
    method_counts: dict[str, int] = field(default_factory=dict)
    rediscovered_tokens_in: int = 0
    rediscovered_tokens_out: int = 0
    rediscovered_cost_usd: float = 0.0
    rediscovered_priced_rows: int = 0
    #: Whether the dollar figure above is a measurement or an absence, stated in the
    #: artifact rather than left to the reader. `usage.db` writes every row with
    #: ``cost_usd = 0`` (31,380 of 31,380 as at 2026-12-07), so publishing the sum
    #: alone would let "0.0" be read as "the fleet repeated itself for free" when it
    #: means "no price is recorded". The tokens are the figure of record.
    price_basis: str = ""
    incumbent_cosine_peak: float = INCUMBENT_COSINE_PEAK
    arm_b: str = ARM_B_STATUS
    gated_on: None = None
    hits: list[dict[str, Any]] = field(default_factory=list)


#: Shown when the rediscovered runs' own usage rows carry no price. The dated
#: fleet-wide reading is in it with the command that re-runs it, so the sentence is
#: checkable instead of believable; and because the branch itself is taken from the
#: rows that were read (`priced_rows == 0`), not from this text, the note stops
#: appearing the moment the fleet starts writing prices - no code change needed.
UNPRICED_STORE_NOTE = (
    "usage.db records no price: every usage row behind the rediscovered productions "
    "has cost_usd = 0, so the dollar figure beside this is an ABSENT price, not a "
    "free production, and the token counts are the figure of record. Fleet-wide "
    "reading as at 2026-12-07: 31380 rows, sum(cost_usd) 0.0, 0 rows with "
    "cost_usd > 0 - re-run: select count(*), sum(cost_usd), sum(cost_usd>0) "
    "from usage (read-only URI over ~/lloyd-data/usage.db).")


def price_basis_for(rediscovered: int, tokens_in: int, tokens_out: int,
                    priced_rows: int) -> str:
    """One sentence naming whether the dollar figure is a measurement or an absence.

    Derived from the rows the run actually read - ``priced_rows`` counted the usage
    rows carrying a non-zero price - so the claim cannot rot into a lie the way a
    constant describing the store would. If the fleet starts writing prices this
    returns the priced form with no code change.
    """
    if rediscovered == 0:
        return "no rediscovered production to price"
    if priced_rows == 0:
        return UNPRICED_STORE_NOTE
    return (f"rediscovered_cost_usd is the sum of {priced_rows} priced usage row(s) "
            f"behind those {rediscovered} production(s); tokens in/out also recorded "
            f"({tokens_in:,} / {tokens_out:,})")


def measure(records: Iterable[Mapping[str, Any]], *, source: str,
            window_days: int = 30, total_rows: int | None = None) -> Measurement:
    """Run Arm A over one source kind and publish its share with its denominator.

    ``share`` is ``rediscovered / productions_comparable`` - never over the run
    count, and the two counts are published side by side so a reader can recompute
    it. ``wilson_ci`` is the interval the eval suite already uses for a binomial
    rate (Wald collapses to width zero at ``k = 0``, which is exactly where an
    all-clear result would be most misleading), mapped to ``None`` when
    undefined because NaN is not valid JSON.
    """
    rows = list(records)
    comparable = productions_from_records(rows)
    named = sum(1 for r in rows if r.get("produced_ref") not in (None, "", PRODUCED_NONE))
    result = Measurement(source=source, window_days=window_days,
                         productions_total=total_rows if total_rows is not None else len(rows),
                         productions_named=named, productions_comparable=len(comparable))
    for index, candidate in enumerate(comparable):
        verdict = arm_a(candidate, comparable[:index])
        if not verdict.hit:
            continue
        result.rediscovered += 1
        result.rediscovered_tokens_in += candidate.tokens_in
        result.rediscovered_tokens_out += candidate.tokens_out
        result.rediscovered_cost_usd += candidate.cost_usd
        result.rediscovered_priced_rows += candidate.priced_rows
        result.method_counts[verdict.method or "?"] = result.method_counts.get(
            verdict.method or "?", 0) + 1
        if result.max_ancestor_gap is None or (verdict.gap or 0) > result.max_ancestor_gap:
            result.max_ancestor_gap = verdict.gap
        result.hits.append({"run_id": candidate.run_id, "ref": candidate.ref,
                            "generation": candidate.generation,
                            "ancestor_run_id": verdict.ancestor_run_id,
                            "ancestor_ref": verdict.ancestor_ref,
                            "ancestor_generation": verdict.ancestor_generation,
                            "gap": verdict.gap, "method": verdict.method})
    if result.productions_comparable:
        low, high = wilson_ci(result.rediscovered, result.productions_comparable)
        result.share = result.rediscovered / result.productions_comparable
        result.share_ci95 = [None if math.isnan(v) else round(v, 4) for v in (low, high)]
    result.deepest_hit_against_paper = (
        f"max ancestor gap {result.max_ancestor_gap} vs the paper's {PAPER_MAX_ANCESTOR_GAP}"
        if result.max_ancestor_gap is not None else
        f"no hit: nothing within the window re-produced an ancestor, so the paper's "
        f"{PAPER_MAX_ANCESTOR_GAP}-generation depth is unobserved here")
    result.price_basis = price_basis_for(
        result.rediscovered, result.rediscovered_tokens_in,
        result.rediscovered_tokens_out, result.rediscovered_priced_rows)
    return result


def report_dict(measurement: Measurement, *, as_at: str,
                recoverability: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """The report as data: window, denominator, share, interval, gap, cost, arm status."""
    payload = asdict(measurement)
    payload["as_at"] = as_at
    payload["window"] = f"last {measurement.window_days} days of runs rows"
    payload["sources_covered"] = [measurement.source]
    payload["recoverability"] = list(recoverability or [])
    payload["tree"] = paths.describe_tree()
    payload["incumbent_comparison"] = (
        f"reference point: {INCUMBENT_COSINE_PEAK} peak cosine-family accuracy on the "
        f"disguised regime; Arm B (djev judge) {ARM_B_STATUS}, so no local figure beats "
        f"or loses it yet")
    payload["gated_on"] = None
    return payload


def _published_stamp(payload: Mapping[str, Any], as_at: str | None) -> str:
    """The `as_at` the payload reports, so the filename cannot date a stale figure.

    A report named by the wall clock at write time would print one instant inside
    the file and another in the path, and the pair is what a later reader quotes.
    """
    return as_at or str(payload.get("as_at") or "") or stamp()


def write_report(payload: Mapping[str, Any], out_dir: Path | None = None,
                 as_at: str | None = None) -> Path:
    directory = Path(out_dir) if out_dir else paths.RUN_PROVENANCE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_published_stamp(payload, as_at)}.{payload['source']}.rediscovery.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return path


def write_markdown_report(payload: Mapping[str, Any], out_dir: Path | None = None) -> Path:
    """The same payload as prose, next to the JSON, for a reader who opens the dir.

    Two renderings of one dict rather than two computations: the markdown cannot
    disagree with the JSON because it is generated from it, which is the only way
    a published figure stays the published figure.
    """
    directory = Path(out_dir) if out_dir else paths.RUN_PROVENANCE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{payload['as_at']}.{payload['source']}.rediscovery.md"
    path.write_text(_report_markdown(payload), encoding="utf-8")
    return path


def _report_markdown(payload: Mapping[str, Any]) -> str:
    m = payload
    lines = [
        f"# Run rediscovery, source `{m['source']}`, {m['as_at']}",
        "",
        f"- Window: {m['window']}",
        f"- Source kinds covered: {', '.join(m['sources_covered'])}",
        f"- Arm A stages fired: {m['method_counts'] or 'none'}",
        "",
        "## The share, with its denominator",
        "",
        "| count | value |",
        "|---|---|",
        f"| successful runs rows | {m['productions_total']} |",
        f"| productions naming an artifact | {m['productions_named']} |",
        f"| productions Arm A could compare (readable artifact) | "
        f"{m['productions_comparable']} |",
        f"| rediscovered under Arm A | {m['rediscovered']} |",
        f"| share of comparable productions | "
        f"{m['share'] if m['share'] is not None else 'undefined'} |",
        f"| Wilson 95 % interval | {m['share_ci95']} |",
        f"| max ancestor gap (generations) | {m['max_ancestor_gap']} |",
        f"| tokens attributed to rediscovered productions | "
        f"in {m['rediscovered_tokens_in']:,} / out {m['rediscovered_tokens_out']:,} |",
        f"| cost_usd attributed to them | {m['rediscovered_cost_usd']} |",
        "",
        m["deepest_hit_against_paper"],
        "",
        "## What the dollar figure means",
        "",
        m["price_basis"],
        "",
        "## Incumbent comparison",
        "",
        m["incumbent_comparison"],
        "",
        "## Nothing reads this",
        "",
        "`gated_on: null` on the report and on every record. No gate, promotion, dispatch",
        "decision or memory-write path imports `app.run_provenance` or",
        "`app.run_rediscovery`; the only callers are `python -m` and the tests.",
    ]
    if m.get("recoverability"):
        lines += ["", "## Step 1 recoverability, per source", ""]
        lines += ["| source | produced | parents | cited |", "|---|---|---|---|"]
        for row in m["recoverability"]:
            lines.append(f"| {row.get('source')} | {row.get('produced')} | "
                         f"{row.get('parents')} | {row.get('cited')} |")
    lines.append("")
    return "\n".join(lines)


RECOVERABILITY_SOURCES = ("youtube-digest", "autocode", "automod-review", "backlog-cluster",
                          "owed-check", "scheduled-task")


def recoverability_table(*, workers_db: Path | None = None, days: int = 30,
                         sessions_dir: Path | None = None,
                         usage_db: Path | None = None) -> list[dict[str, str]]:
    """Can each source answer the three questions? Measured, not assumed.

    Step 1 of the item, kept executable so the table in the report is a reading of
    the live stores rather than prose copied from the proposal: for one source per
    row, does a recent successful run name its artifact, does a transcript exist
    for its session id, and does its output name any ref at all.
    """
    from app.run_provenance import iter_runs, extract_record

    rows: list[dict[str, str]] = []
    for source in RECOVERABILITY_SOURCES:
        run = next(iter_runs(workers_db, days=days, source=source), None)
        if run is None:
            rows.append({"source": source, "produced": "no run in window",
                         "parents": "-", "cited": "-"})
            continue
        record = extract_record(run, sessions_dir=sessions_dir, usage_db=usage_db)
        rows.append({
            "source": source,
            "produced": record["produced_ref_state"],
            "parents": record["parent_refs_state"] if record["parent_refs"] or (
                record["parent_refs_state"] != "extracted") else "extracted, 0 named",
            "cited": f"{len(record['cited_refs'])} ref(s)"})
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--source", default="youtube-digest")
    parser.add_argument("--out-dir", default=None)
    args = parser.parse_args(argv)
    out_dir = Path(args.out_dir) if args.out_dir else None
    records = list(_records_for(args.days, args.source))
    provenance_path = write_jsonl(records, out_dir, source=args.source)
    measurement = measure(records, source=args.source, window_days=args.days)
    payload = report_dict(measurement, as_at=stamp(),
                          recoverability=recoverability_table(days=args.days))
    report_path = write_report(payload, out_dir)
    md_path = write_markdown_report(payload, out_dir)
    print(provenance_path)
    print(report_path)
    print(md_path)
    return 0


def _records_for(days: int, source: str | None):
    from app.run_provenance import extract_records

    return extract_records(days=days, source=source)


if __name__ == "__main__":
    raise SystemExit(main())
