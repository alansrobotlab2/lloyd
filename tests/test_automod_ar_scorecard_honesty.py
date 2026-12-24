"""Scorecard rows that read healthy without measuring, made to measure or say so.

Review of 2026-12-23 (owed-check and steward, finding 8) and the landing review
(findings 5-6): rows 1, 4, 5, 9, 14 (idle causes and the flush wait), 19, 22, 23,
and the grader-error row's grader identity.
"""

from __future__ import annotations

import json

import pytest

from scripts.automod import scorecard as SC
from tests.test_automod_scorecard import DAY, NOW, _commit, _ev, _ledger, repo  # noqa: F401


def _compute(tmp_path, repo, events, **kw):
    return SC.compute(since_days=kw.pop("since_days", 7), ledger=_ledger(tmp_path, events),
                      backlog_dir=tmp_path / "none", repo=repo, now=NOW, **kw)


def test_row_1_counts_every_recorded_landing_including_timeouts_and_vault(tmp_path, repo):
    events = [
        # a turn that timed out: no finished outcome, landed and graded on the review
        _ev("item_landed", 2, item_id=1, commit="a1", acceptance="met",
            acceptance_source="code_review"),
        _ev("item_landed", 2, item_id=2, commit="", vault=True, acceptance="met",
            acceptance_source="vault_review"),
        _ev("item_landed", 1, item_id=3, commit="c3", acceptance="not_met"),
        _ev("item_landed", 1, item_id=4, commit="d4", acceptance=""),
    ]
    row = _compute(tmp_path, repo, events)
    al = row["acceptance_landed"]
    assert (al["recorded"], al["graded"], al["met"], al["vault"], al["unreported"]) == (4, 3, 2, 1, 1)
    assert al["met_by_source"] == {"code_review": 1, "vault_review": 1}
    assert row["acceptance"]["with_outcome"] == 0, "the turns' own reading saw none of them"
    line = SC._render_acceptance(row)
    assert line.startswith("| 1 | acceptance hit rate | 67% |") and "1 vault" in line


def test_row_1_renders_an_old_row_the_old_way():
    row = {"acceptance": {"landed": 1, "with_outcome": 1, "met": 1, "hit_rate": 1.0}}
    assert SC._render_acceptance(row).startswith("| 1 | acceptance hit rate | 100% |")


def test_row_4_counts_owed_check_filings(tmp_path, repo):
    events = [
        _ev("owed_check", 1, item_id=9, apply=True, ok=True,
            result={"filed": [100, 101], "appended": [7], "withheld": {"derived": 2, "carry": 1}}),
        _ev("owed_check", 1, item_id=9, apply=False, ok=True, result={"filed": [5]}),
    ]
    spawn = _compute(tmp_path, repo, events)["spawn"]
    assert (spawn["owed_filed"], spawn["owed_appended"], spawn["owed_withheld"]) == (2, 1, 3)
    assert "owed-check filed 2, carried 1" in SC.render(_compute(tmp_path, repo, events))


def test_row_4s_gauge_reads_the_rotations(tmp_path, repo, monkeypatch):
    from scripts.automod import state as S
    seen = {}

    def merged(path=None):
        seen["merged"] = True
        return []
    monkeypatch.setattr(S, "ledger_rows_merged", merged)
    _compute(tmp_path, repo, [])
    assert seen.get("merged")


def test_row_5_rates_only_landings_with_a_full_week_of_exposure(tmp_path, repo):
    events = [_ev("promoted", 1, round_id="SM_NEW", commit="n" * 40),
              _ev("promoted", 9, round_id="SM_OLD", commit="o" * 40)]
    h = _compute(tmp_path, repo, events)["human_touch"]
    assert h["landed"] == 1 and h["exposed"] == 1 and h["exposed_touched"] == 0
    assert h["exposed_rate"] == 0.0
    h2 = _compute(tmp_path, repo, events[:1])["human_touch"]
    assert h2["exposed"] == 0 and h2["exposed_rate"] is None, "unmeasured, not 0%"
    assert "| 5 | undone by hand | — |" in SC._render_human_touch(h2)


def test_row_9_does_not_count_an_all_met_unlanded_rejection_as_evidence(tmp_path, repo):
    met = {"acceptance": "rejected", "landed": False,
           "clause_outcomes": [{"clause": 1, "outcome": "met"}]}
    real = {"acceptance": "rejected", "landed": False,
            "clause_outcomes": [{"clause": 1, "outcome": "not_met"}]}
    events = [
        _ev("backlog_implement", 2.1, item_id=1, phase="finished", round_id="R1", outcome=met),
        _ev("item_closed", 2.0, item_id=1, acceptance="rejected"),
        _ev("backlog_implement", 1.1, item_id=2, phase="finished", round_id="R2", outcome=real),
        _ev("item_closed", 1.0, item_id=2, acceptance="rejected"),
        _ev("owed_check", 1, item_id=3, apply=True, ok=True,
            outcomes=[{"n": 1, "outcome": "close"}], result={"moved": "closed"}),
    ]
    th = _compute(tmp_path, repo, events)["throughput"]
    assert th["rounds_rejected"] == 1 and th["rejected_unlanded_all_met"] == 1
    assert th["owed_closed"] == 1


def test_row_14_reports_the_flush_rounds_wait_beside_the_idle_wait(tmp_path, repo):
    events = [_ev("restart_flushed", 1, waited_s=600.0, waited_rounds_s=1200.0),
              _ev("restart_flushed", 0.5, waited_s=0.0, waited_rounds_s=0.0)]
    waits = _compute(tmp_path, repo, events)["duty_cycle"]["waits"]
    assert waits["flush"]["minutes"] == 10.0
    assert waits["flush_rounds"] == {"n": 2, "waited": 1, "minutes": 20.0,
                                     "median_s": 1200.0, "max_s": 1200.0}


def _gap_events(H):
    return [
        _ev("backlog_implement", 10 * H, item_id=1, phase="started"),
        _ev("backlog_implement", 9 * H, item_id=1, phase="finished"),
        # a flush 79 s into the gap labels it promotion_gap; the cause is a hold
        # for 60 min, then nothing ready for 60 min
        _ev("restart_flushed", 9 * H - 79 / DAY, waited_s=0.0),
        _ev("autocode_decline", 8 * H, why="nothing ready: no confirmed item in the implement pool"),
        _ev("backlog_implement", 7 * H, item_id=2, phase="started"),
        _ev("backlog_implement", 6 * H, item_id=2, phase="finished"),
    ]


def test_row_14_attributes_idle_to_the_hold_and_the_decline_in_force(tmp_path, repo, monkeypatch):
    H = 1 / 24
    hold = (NOW - 9 * H * DAY, NOW - 8 * H * DAY)
    monkeypatch.setattr(SC, "_operator_holds", lambda since, now: [hold])
    d = _compute(tmp_path, repo, _gap_events(H), since_days=1)["duty_cycle"]
    assert d["idle_minutes"] == {"promotion_gap": 120.0}, "the old label is unchanged"
    assert d["idle_causes"] == {"nothing_ready": 60.0, "operator_hold": 60.0}
    assert "idle by cause: nothing ready 60 min, operator hold 60 min" in SC.render(
        _compute(tmp_path, repo, _gap_events(H), since_days=1))


def test_row_14_says_unmeasured_without_any_evidence(tmp_path, repo, monkeypatch):
    H = 1 / 24
    monkeypatch.setattr(SC, "_operator_holds", lambda since, now: None)
    events = [e for e in _gap_events(H) if e["event"] != "autocode_decline"]
    d = _compute(tmp_path, repo, events, since_days=1)["duty_cycle"]
    assert d["idle_causes_measured"] is False
    assert "idle causes unmeasured" in SC._render_idle_causes(d)


def test_decline_classes_and_the_ledger_writer(tmp_path, monkeypatch):
    from scripts.automod import state as S
    assert SC.decline_class("nothing ready: no confirmed item") == "nothing_ready"
    assert SC.decline_class("round SM_X passed its gate and is landing") == "landing"
    assert SC.decline_class("enqueued, not yet claimed: the previous round's row") == "unclaimed"
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "l.jsonl")
    SC.ledger_decline("promotions are halted")
    (row,) = S.read_events(path=tmp_path / "l.jsonl")
    assert row["event"] == "autocode_decline" and row["class"] == "halted"


def test_autocode_ledgers_a_fresh_decline(monkeypatch):
    from workers.sources import autocode as A
    got = []
    monkeypatch.setattr(SC, "ledger_decline", lambda why: got.append(why))
    monkeypatch.setitem(A._last_decline, "why", "")
    A._log_decline("nothing ready: no confirmed item in the implement pool")
    A._log_decline("nothing ready: no confirmed item in the implement pool")
    assert got == ["nothing ready: no confirmed item in the implement pool"], "once per change"


def test_row_19_counts_refusals_or_says_unmeasured():
    assert SC._derived_refused([]) == {"derived_refused": None}
    rows = [{"result": {"withheld": {"derived": 2}}}, {"result": {"withheld": {}}}]
    assert SC._derived_refused(rows) == {"derived_refused": 2}
    line = next(ln for ln in SC._render_growth_rows(
        {"derived_work": {"created": 3, "derived": 0, "owed_filed": 1, "derived_share": 0.0,
                          "derived_refused": None}}) if ln.startswith("| 19"))
    assert "refused at write: unmeasured" in line


def test_row_22_names_stale_values_and_floors():
    block = {"measured": True, "moved": [], "benches": [
        {"bench": "tool_choice", "value": 0.85, "n": 20, "delta_7d": 0.0, "outside_noise": False,
         "age_days": 3.0, "floor_stale": "taken on X; the primary is now Y"},
        {"bench": "skill_match", "value": 0.64, "n": 54, "delta_7d": 0.0, "outside_noise": False,
         "age_days": 0.2, "floor_stale": ""}]}
    (line,) = SC._render_fitness_row({"fitness": block})
    assert "tool_choice 0.850 (n 20; +0.000 over 7 d, inside noise) [3 d old]" in line
    assert "skill_match 0.640 (n 54; +0.000 over 7 d, inside noise);" in line
    assert "floors stale or missing on 1 (tool_choice)" in line


def test_row_23_counts_a_spent_confirmation_as_an_answer():
    from scripts.automod import verdict_outcomes as VO
    assert "spent" not in VO.UNRESOLVED and "open" in VO.UNRESOLVED


def test_the_grader_error_row_names_the_grader_when_recorded():
    reading = {"measured": True, "false_met": 1, "labelled_retry": 10,
               "false_met_ci": (0.02, 0.4), "false_refusal": 0, "labelled_pass": 10,
               "false_refusal_ci": (0.0, 0.28), "age_days": 1.0, "runs": 3,
               "grader_model_served": "NemoChonk-Nano"}
    assert SC._render_grader_error({"grader_error": reading}).endswith(
        "; graded by NemoChonk-Nano |")
    del reading["grader_model_served"]
    assert "graded by" not in SC._render_grader_error({"grader_error": reading})
