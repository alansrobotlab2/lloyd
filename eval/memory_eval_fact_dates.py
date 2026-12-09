#!/usr/bin/env python3
"""Offline check: do LloydMemEval's gold facts now reach `<facts>` with a date,
and is it the date the question is about? No model, no daemon, no network.

For every question in a slice (default: v1 dev, `temporal`), each gold fact named
in `source.facts` (`Entity/Entity-state.md#stat-001`) is read from a facts tree
(read-only) and rendered through the production line renderer
(`app.prefetch._dated_fact_line`, which is what `_search_fact_records` emits).
Reported per slice:

  n_facts / n_resolved   gold facts named, and found in the tree
  n_dated                rendered lines that carry a `(YYYY-MM-DD, conf …)` date
  by_source              which field the date came from (event_date, valid_at,
                         source_doc, created_at)
  n_matches_evidence     dated lines whose date equals the date of one of the
                         question's own evidence sessions — the date a temporal
                         question is actually asking about
  order                  for `temporal_kind: order` questions whose two gold facts
                         are both dated: how often the earlier fact date belongs to
                         the entity the gold says was mentioned first (`agree`),
                         later (`disagree`), or the same day (`tie`). A disagree
                         is a date that points the model at the wrong answer.

The last number is the honest ceiling on what dates alone can buy the prefetch
arm on this set: the set's sessions are synthetic and dated by the builder, while
a fact's date is the real record's, so a date that does not match is a correct
date about the wrong event. Selection is not exercised here — whether the gold
facts are *selected* into the block is the `prefetch-retrieval` subcommand's
question, and it needs the KG store.

    .venvs/lloyd/bin/python eval/memory_eval_fact_dates.py \
        --facts-root ~/lloyd-data/_pipeline/vault-derived/facts [--category temporal] [--leg dev]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import yaml  # noqa: E402

SET_ROOT = HERE / "memory_eval"
_DATED = re.compile(r"\((\d{4}-\d{2}-\d{2}), conf [^)]*\)$")


def _date_source(fact: dict) -> str:
    from app.prefetch import _SOURCE_DATE_RE
    for key in ("event_date", "valid_at"):
        if re.match(r"\d{4}-\d{2}-\d{2}", str(fact.get(key) or "")):
            return key
    if _SOURCE_DATE_RE.search(str(fact.get("source_doc") or "")):
        return "source_doc"
    return "created_at" if fact.get("created_at") else "none"


def _read_fact(facts_root: Path, ref: str) -> dict | None:
    from agent_mcp._shared import _parse_fact_frontmatter
    rel, _, fid = ref.partition("#")
    path = facts_root / rel
    try:
        doc = _parse_fact_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    for f in doc.get("facts") or []:
        if isinstance(f, dict) and str(f.get("id")) == fid:
            return f
    return None


def check(facts_root: Path, version: str = "v1", leg: str = "dev",
          category: str | None = "temporal") -> dict:
    from app.prefetch import _dated_fact_line
    leg_dir = SET_ROOT / version / leg
    doc = yaml.safe_load((leg_dir / "questions.yaml").read_text(encoding="utf-8"))
    qs = [q for q in doc.get("questions") or doc if not category or q.get("category") == category]
    rep = {"facts_root": str(facts_root), "set": f"{version}/{leg}", "category": category,
           "n_questions": len(qs), "n_facts": 0, "n_resolved": 0, "n_dated": 0,
           "n_matches_evidence": 0, "by_source": Counter(), "examples": [],
           "order": Counter()}
    for q in qs:
        episode = json.loads((leg_dir / q["source"]["session_file"]).read_text(encoding="utf-8"))
        ev = set(q.get("evidence") or [])
        ev_dates = {s.get("date") for s in episode.get("sessions") or [] if s.get("sid") in ev}
        dated: dict[str, str] = {}
        for ref in q["source"].get("facts") or []:
            rep["n_facts"] += 1
            f = _read_fact(facts_root, ref)
            if f is None:
                continue
            rep["n_resolved"] += 1
            line = _dated_fact_line(ref.split("/")[0], str(f.get("fact") or "").strip(),
                                    f.get("confidence", 0.0), f)
            m = _DATED.search(line)
            if m:
                dated[ref.split("/")[0]] = m.group(1)
                rep["n_dated"] += 1
                rep["by_source"][_date_source(f)] += 1
                if m.group(1) in ev_dates:
                    rep["n_matches_evidence"] += 1
            if len(rep["examples"]) < 3:
                rep["examples"].append({"q": q["id"], "line": line, "evidence_dates": sorted(ev_dates)})
        if q.get("temporal_kind") == "order" and len(dated) == 2:
            first = {str(v).lower() for v in ((q.get("accept") or {}).get("all_of") or [[]])[0]}
            gold = [e for e in dated if e.lower() in first]
            if len(gold) == 1:
                other = next(e for e in dated if e != gold[0])
                a, b = dated[gold[0]], dated[other]
                rep["order"]["tie" if a == b else "agree" if a < b else "disagree"] += 1
    rep["by_source"] = dict(rep["by_source"])
    rep["order"] = dict(rep["order"])
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="eval/memory_eval_fact_dates.py")
    ap.add_argument("--facts-root", required=True, help="facts tree to read (read-only)")
    ap.add_argument("--version", default="v1")
    ap.add_argument("--leg", default="dev", choices=("dev", "holdout"))
    ap.add_argument("--category", default="temporal", help="'' for every category")
    a = ap.parse_args(argv)
    print(json.dumps(check(Path(a.facts_root).expanduser(), a.version, a.leg, a.category or None),
                     indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
