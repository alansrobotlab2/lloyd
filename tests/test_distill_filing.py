"""workers/sources/_distill_filing.py — session-distill findings → improvement drafts.

Pinned: the finding parser takes only substantive Struggles/Gaps bullets; every hold
(switch off, not a human chat, nothing found, the per-day cap, the open cap) is a
journaled `held` with its reason and writes nothing; a filing goes through
`backlog_write_task`'s own handler (so the write-time dedupe applies) and leaves a
draft tagged `spawned-by-distill` with `class: improvement` and a manifest `metric`;
the tag is loop output to expiry and NOT quarantined; and the distill source calls
the hook off the event loop without letting it fail the distill.
"""
from __future__ import annotations

import asyncio
import json

import pytest
import yaml

from workers.sources import _distill_filing as DF

DISTILL = """## Struggles
- The repetition guard fired 14 times while probing the YouTube Studio DOM for the visibility radio, and the upload stalled.
- none

## Gaps
- Could not say which Zoom recording passcode belonged to the November meeting without re-reading every email.

## Skill Candidates
- A skill for posting RSSC meeting videos with chapters.

## Durable Facts
- Alan uploads the RSSC meeting videos.

## Confidence
0.8: clear
"""


def test_findings_are_the_substantive_struggles_then_gaps():
    got = DF.findings(DISTILL)
    assert [s for s, _ in got] == ["Struggles", "Gaps"]
    assert "repetition guard" in got[0][1]
    assert DF.findings("## Struggles\n- none\n- N/A\n## Gaps\n- short\n") == []


@pytest.mark.parametrize("kw, why", [
    ({"enabled": False}, "off"),
    ({"human": False}, "not a human chat"),
    ({"found": []}, "no substantive"),
    ({"filed_last_day": 1}, "last 24 h"),
    ({"open_count": 3}, "open `spawned-by-distill`"),
])
def test_every_hold_says_why(kw, why):
    base = dict(enabled=True, human=True, found=[("Struggles", "x" * 40)],
                filed_last_day=0, per_day=1, open_count=0, max_open=3)
    out = DF.decide(**{**base, **kw})
    assert out["decision"] == "held" and why in out["why"]
    assert DF.decide(**base)["decision"] == "file"


def test_the_item_names_its_bench_and_carries_a_measured_clause():
    name, body = DF.render_item(session_id="20261116_093522_ivfa28", title="RSSC upload",
                                section="Struggles", finding="The **guard** fired " * 10,
                                metric="errand")
    assert name.startswith("Alan's errand: ") and len(name) <= 110 and "**" not in name
    assert "eval/run_errand_bench.py" in body and "## Acceptance clauses" in body
    assert "20261116_093522_ivfa28" in body
    _, body = DF.render_item(session_id="s", title="", section="Gaps", finding="x" * 40,
                             metric="reply_approval")
    assert "thumbs-down" in body and "`reply_approval`" in body


def _fakes(rows, *, human=True, filed=None, open_count=0, metric="errand"):
    written = []

    def writer(name, body, *, metric, session_id):
        written.append((name, body, metric, session_id))
        return filed if filed is not None else {"success": True, "created": True, "task_id": 901}
    return dict(session_reader=lambda p: (human, "20261116_093522_ivfa28", "RSSC upload"),
                journal=lambda: rows, append=rows.append, open_count=lambda: open_count,
                metric=lambda sid: metric, writer=writer), written


def test_one_filing_then_the_daily_cap_holds_the_next():
    rows: list[dict] = []
    deps, written = _fakes(rows)
    first = DF.file_sync("/s/20261116_093522_ivfa28.json", DISTILL, {}, now=1000.0, **deps)
    assert (first["decision"], first["item_id"], first["metric"]) == ("filed", 901, "errand")
    second = DF.file_sync("/s/other.json", DISTILL, {}, now=2000.0, **deps)
    assert second["decision"] == "held" and "24 h" in second["why"]
    assert len(written) == 1 and [r["decision"] for r in rows] == ["filed", "held"]
    third = DF.file_sync("/s/later.json", DISTILL, {}, now=1000.0 + DF.DAY_S + 1, **deps)
    assert third["decision"] == "filed"


def test_a_merge_and_a_refusal_are_recorded_as_what_they_were():
    rows: list[dict] = []
    deps, _ = _fakes(rows, filed={"success": True, "created": False, "merged_into": 77})
    assert DF.file_sync("/s/a.json", DISTILL, {}, now=1.0, **deps)["decision"] == "merged"
    deps, _ = _fakes(rows, filed={"success": False, "refused": True, "error": "closed #5"})
    out = DF.file_sync("/s/b.json", DISTILL, {"file_improvements_per_day": 5}, now=2.0, **deps)
    assert out["decision"] == "refused" and "closed #5" in out["why"]


def test_switched_off_writes_nothing_and_journals_nothing():
    rows: list[dict] = []
    deps, written = _fakes(rows)
    out = DF.file_sync("/s/a.json", DISTILL, {"file_improvements": False}, now=1.0, **deps)
    assert out["decision"] == "held" and not written and not rows


def test_a_broken_step_is_an_error_row_never_an_exception():
    rows: list[dict] = []
    deps, _ = _fakes(rows)
    deps["open_count"] = lambda: (_ for _ in ()).throw(OSError("board unreadable"))
    out = DF.file_sync("/s/a.json", DISTILL, {}, now=1.0, **deps)
    assert out["decision"] == "error" and "board unreadable" in out["why"]


def test_only_a_human_chat_session_files(tmp_path):
    def write(name, platform):
        p = tmp_path / name
        p.write_text(json.dumps({"platform": platform, "title": "t", "messages": []}))
        return str(p)
    assert DF.read_session(write("20261116_093522_ivfa28.json", "mission-control"))[0]
    assert DF.read_session(write("20261116_093522_ivfa29.json", "browser"))[0]
    assert not DF.read_session(write("20261116_093522_ivfa30.json", "worker"))[0]
    assert not DF.read_session(write("20261116_093522_bench_ab12.json", "mission-control"))[0]
    assert not DF.read_session(str(tmp_path / "missing.json"))[0]


def test_the_metric_is_reply_approval_after_a_thumbs_down():
    from app import usage_store
    assert DF.metric_for("20261116_093522_ivfa28") == "errand"
    usage_store.set_reply_feedback("20261116_093522_ivfa28", "a1", "down")
    assert DF.metric_for("20261116_093522_ivfa28") == "reply_approval"


def test_a_real_write_goes_through_the_dedupe_and_is_classed(tmp_path, monkeypatch):
    from agent_mcp import backlog as BL
    from agent_mcp import backlog_similar as SIM
    from scripts.automod import backlog as B
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(BL, "BACKLOG_DIR", d)
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(SIM, "DEDUPE_LOG", tmp_path / "dedupe.jsonl")
    monkeypatch.setattr(SIM, "dedupe_config", lambda: dict(SIM.DEFAULTS))
    monkeypatch.setattr(SIM, "semantic_candidates", lambda text, **kw: [])
    name, body = DF.render_item(session_id="s1", title="t", section="Struggles",
                                finding=DF.findings(DISTILL)[0][1], metric="errand")
    out = DF.write_item(name, body, metric="errand", session_id="s1")
    assert out["success"] and out["created"]
    (path,) = list(d.glob(f"{out['task_id']}-*.md"))
    fm = yaml.safe_load(path.read_text().split("---")[1])
    assert fm["status"] == "draft" and fm["tags"] == [DF.SPAWN_TAG]
    assert (fm["class"], fm["metric"], fm["distill_session"]) == ("improvement", "errand", "s1")
    again = DF.write_item(name, body, metric="errand", session_id="s2")
    assert again.get("merged_into") == out["task_id"], again
    assert len(list(d.glob("*.md"))) == 1


def test_the_tag_is_loop_output_to_expiry_and_not_quarantined():
    from scripts.automod import backlog as B
    assert B.loop_spawn_tag([DF.SPAWN_TAG]) == DF.SPAWN_TAG
    assert DF.SPAWN_TAG not in B.quarantine_tags()


def test_the_metrics_it_names_are_manifest_benches():
    from scripts.automod.item_class import bench_names
    assert {"errand", "reply_approval"} <= set(bench_names())


def test_the_distill_source_calls_the_hook_and_survives_it(monkeypatch):
    from workers.sources import session_distill as SD

    class Turn:
        ok, text, stop_reason, num_turns, session_id = True, DISTILL, "stop", 3, "w1"
    async def fake_turn(*a, **k):
        return Turn()
    seen = []
    async def fake_file(path, text):
        seen.append(path)
        return {"decision": "held", "why": "test"}
    monkeypatch.setattr(SD, "run_prompt_on_primary", fake_turn)
    monkeypatch.setattr(SD, "_facts_without_source", lambda sid: 0)
    monkeypatch.setattr(SD, "write_staging_note", lambda **k: "/tmp/note.md")
    monkeypatch.setattr(SD, "_mark_done", lambda *a: None)
    monkeypatch.setattr(SD, "_clear_failures", lambda *a: None)
    monkeypatch.setattr(DF, "maybe_file", fake_file)

    class Item:
        payload = {"session_path": "/s/20261116_093522_ivfa28.json"}
    out = asyncio.run(SD.execute(Item()))
    assert out["status"] == "success" and seen == ["/s/20261116_093522_ivfa28.json"]
    assert out["meta"]["improvement_filing"]["decision"] == "held"


def test_maybe_file_never_raises(monkeypatch):
    monkeypatch.setattr(DF, "file_sync", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert asyncio.run(DF.maybe_file("/s/a.json", DISTILL))["decision"] == "error"


PHANTOM_STRUGGLE = """## Struggles
- **No repeated user struggle** — one user turn, no corrections, no re-asks.
"""
PHANTOM_GAP = """## Gaps
- None unresolved. Shapiro’s claims about solving the Riemann hypothesis were explicitly treated as uncorroborated or hedged rather than confidently answered as facts.
"""
GENUINE_NEGATED_STRUGGLE = """## Struggles
- the upload failed because no fixture existed for the studio page
"""
GENUINE_NONE_PREFIX = """## Struggles
- None visible in the transcript itself, but a tool-result spill exposed credentials and caused the upload to fail.
- None visible in the transcript itself: the tool result spilled credentials into the upload log.
"""
PHANTOM_NO_FAILED_ATTEMPT = """## Struggles
- No repeated user struggle and no failed assistant attempt: one user turn, and the transcript shows a satisfactory answer.
"""


def test_no_repeated_user_struggle_phantom_is_not_a_finding():
    """A positive 'what went well' bullet is not an errand (#5061 clause 1)."""
    assert DF.findings(PHANTOM_STRUGGLE) == []


def test_none_unresolved_hedging_phantom_is_not_a_finding():
    """Hedged claims are not an unanswered Gaps question (#5061 clause 2)."""
    assert DF.findings(PHANTOM_GAP) == []
    assert DF.findings(PHANTOM_NO_FAILED_ATTEMPT) == []


def test_negated_fixture_failure_remains_a_finding():
    """A genuine failure merely containing 'no' still files (#5061 clause 3)."""
    assert DF.findings(GENUINE_NEGATED_STRUGGLE) == [
        ("Struggles", "the upload failed because no fixture existed for the studio page")
    ]


def test_none_visible_with_real_spill_remains_a_finding():
    """An actual tool-result struggle after a None prefix still files (#5061 clause 4)."""
    assert DF.findings(GENUINE_NONE_PREFIX) == [
        ("Struggles", "None visible in the transcript itself, but a tool-result spill exposed credentials and caused the upload to fail."),
        ("Struggles", "None visible in the transcript itself: the tool result spilled credentials into the upload log."),
    ]


def test_screened_only_reply_is_held_with_absence_reason_and_writes_nothing():
    """Screened-only candidates journal an absence-of-defect hold and no item."""
    rows: list[dict] = []
    deps, written = _fakes(rows)
    out = DF.file_sync("/s/a.json", PHANTOM_STRUGGLE + PHANTOM_GAP, {}, now=1.0, **deps)
    assert out["decision"] == "held"
    assert "absence-of-defect" in out["why"]
    assert not written
    assert len(rows) == 1 and rows[0]["decision"] == "held"
    assert "absence-of-defect" in rows[0]["why"]
