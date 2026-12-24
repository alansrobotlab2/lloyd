"""A capped item body keeps its head and its newest tail.

Bodies are append-only (triage sections, Findings, merged findings land at
the foot), and the triage prompts kept `body[:N]`, the oldest text. The
2026-12-23 review found 5 of 18 open implement-pool items with their newest
triage section past the cut. `backlog.body_view` keeps both ends.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B, state as S
from workers.sources import autotriage as M


def test_a_short_body_is_unchanged():
    assert B.body_view("abc\ndef", 100) == "abc\ndef"
    assert B.body_view("abc", 0) == "abc"


def test_a_long_body_keeps_head_and_newest_tail_within_the_limit():
    body = "# Claim\n\nThe original claim.\n" + "".join(
        f"\n## Findings (triage {n})\n\n- finding {n}\n" + "x" * 400 for n in range(60))
    out = B.body_view(body, 3000)
    assert len(out) <= 3000
    assert out.startswith("# Claim\n\nThe original claim.")
    assert "finding 59" in out, "the newest appended section survives"
    assert "finding 30" not in out
    assert "characters of older text omitted" in out


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    S.ledger_rows_reset()
    return d


def test_the_triage_prompt_shows_the_newest_findings(isolated):
    created = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    fm = {"status": "draft", "priority": "medium", "created": created, "board": "lloyd",
          "tags": ["backlog"]}
    body = ("# Long\n\nThe claim.\n" + "filler line\n" * 3000
            + "\n## Findings (triage 2026-12-24)\n\n- NEWEST-FINDING\n")
    (isolated / "9-long.md").write_text(f"---\n{yaml.dump(fm)}---\n\n{body}", encoding="utf-8")
    text = M.render_prompt(B.item_by_id(9), ledger=S.LEDGER_PATH, body_chars=2000)
    assert "NEWEST-FINDING" in text and "The claim." in text
