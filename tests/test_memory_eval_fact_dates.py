"""`eval/memory_eval_fact_dates.py`: the offline check that LloydMemEval's gold
facts reach `<facts>` dated, and whether the date is the one the question asks
about. Runs over a two-fact synthetic tree — no live store, no model."""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))

import memory_eval_fact_dates as M  # noqa: E402


def _write(root: Path, entity: str, fid: str, **fields) -> None:
    d = root / entity
    d.mkdir(parents=True, exist_ok=True)
    fact = dict({"entity": entity, "fact": f"{entity} is a thing.", "confidence": 0.9, "id": fid},
                **fields)
    (d / f"{entity}-state.md").write_text(
        "---\n" + yaml.safe_dump({"type": "facts", "entity": entity, "category": "state",
                                  "facts": [fact]}) + "---\n", encoding="utf-8")


def test_lme_te_001_dated_from_two_sources_and_order_graded(tmp_path):
    # lme-te-001: "which did I mention first: DMR or Closed-Loop Evals?" — gold DMR,
    # evidence session dated 2026-06-03.
    _write(tmp_path, "DMR", "stat-001", event_date="2026-06-03")
    _write(tmp_path, "Closed-Loop Evals", "stat-008", source_doc="memory/2026-07-24.md")
    rep = M.check(tmp_path)
    assert rep["n_questions"] == 57 and rep["n_resolved"] == 2 and rep["n_dated"] == 2
    assert rep["by_source"] == {"event_date": 1, "source_doc": 1}
    assert rep["n_matches_evidence"] == 1
    assert rep["order"] == {"agree": 1}
    assert rep["examples"][0]["line"].endswith("(2026-06-03, conf 0.9)")
