"""Does a second reader on a DIFFERENT model agree with the same-model one? (#1903 / #2305)

The #1903 confirm reader ran in `shadow` from 2026-10-01T17:04Z to 2026-10-06T18:44Z
and recorded its vote on every review row it was asked about (`review_confirm`:
`overturned` 23, `upheld` 50, `not_asked` 235). #2305 switched it off because a
reader on the grader's own weights "is indistinguishable from noise". This script
replays the SAME recorded blocks through the Qwen4 secondary
(`scripts/automod/secondary_reader.py`) via `review_tools.replay_confirm` — the
same plan, the same confirm prompt, the same diff — and joins each vote to the
recorded same-model vote, so the decision on `automod.review.confirm_engine` is
made on a table rather than on a hunch:

* both retire  → the strongest available evidence that the block was spurious;
* both uphold  → agreement that it stood;
* they split   → exactly where a same-model reader's word was worth nothing.

There is no ground truth for these blocks (#2017's rework proxy found none), so
the output is an agreement table and the overturn rate of each reader, not an
accuracy. The labelled number — whether a different-model reader would release
known-good work without releasing known-bad work — is `review_tools calibrate`'s,
and it needs the primary for an hour and a half.

Usage (live: calls the secondary on :8091 once per offered entry; reads the
ledger archive; writes only `--out`):

    .venvs/lloyd/bin/python eval/second_reader_agreement.py \
        --archive ~/.local/state/lloyd-automod/promotions-archive-202610.jsonl.gz \
        --out ~/lloyd-data/eval/second-reader/agreement-<date>.json
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_events(paths: list[Path]) -> list[dict]:
    out = []
    for p in paths:
        opener = gzip.open if p.suffix == ".gz" else open
        with opener(p, "rt", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    out.append(d)
    return out


def recorded_votes(events: list[dict]) -> dict:
    """(round_id, attempt) → the shadow reader's recorded outcome."""
    return {(e.get("round_id"), e.get("attempt")): e.get("review_confirm")
            for e in events if e.get("event") == "review" and e.get("review_confirm")}


def agreement(rows: list[dict], recorded: dict) -> dict:
    """Join replayed outcomes to recorded ones. Pure; pinned by tests."""
    table: Counter = Counter()
    pairs = []
    for r in rows:
        new = r.get("outcome")
        old = recorded.get((r.get("round_id"), r.get("attempt")))
        if not new or old not in ("overturned", "upheld"):
            continue
        table[(old, new)] += 1
        pairs.append({"round_id": r.get("round_id"), "item_id": r.get("item_id"),
                      "attempt": r.get("attempt"), "same_model": old, "secondary": new,
                      "secondary_reason": str(r.get("confirm_reason") or "")[:240]})
    n = sum(table.values())
    agree = table[("overturned", "overturned")] + table[("upheld", "upheld")]
    return {"n": n, "agree": agree, "agreement": round(agree / n, 3) if n else None,
            "same_model_overturned": table[("overturned", "overturned")]
            + table[("overturned", "upheld")],
            "secondary_overturned": table[("overturned", "overturned")]
            + table[("upheld", "overturned")],
            "both_overturned": table[("overturned", "overturned")],
            "table": {f"{a}->{b}": v for (a, b), v in sorted(table.items())},
            "pairs": pairs}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--archive", action="append", required=True, type=Path,
                    help="ledger file(s), .jsonl or .jsonl.gz; repeatable")
    ap.add_argument("--since", default="2026-10-01T17:04:00Z")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    from scripts.automod import review_tools as RT
    events = load_events([p.expanduser() for p in args.archive])
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False,
                                     dir=str(Path(args.out).expanduser().parent)
                                     if args.out else None) as tmp:
        for e in events:
            tmp.write(json.dumps(e) + "\n")
        ledger = Path(tmp.name)
    try:
        out = RT.replay_confirm(since_ts=RT._since_ts(args.since), ledger=ledger,
                                reader_factory=RT._replay_reader_for("secondary"),
                                limit=args.limit)
    finally:
        ledger.unlink(missing_ok=True)
    res = agreement(out["rows"], recorded_votes(events))
    res.update({k: out[k] for k in ("blocking", "askable", "replayable", "judged",
                                     "overturned", "upheld", "not_ask_reasons")})
    print(json.dumps({k: v for k, v in res.items() if k != "pairs"}, indent=2, default=str))
    if args.out:
        p = Path(args.out).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(res, indent=2, default=str), encoding="utf-8")
        print(f"wrote {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
