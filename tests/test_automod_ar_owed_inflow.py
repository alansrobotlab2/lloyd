"""owed-check's inflow and waste: the bounds added on 2026-12-24.

Review of 2026-12-23 (owed-check and steward), findings 1, 5, 6, 9, 10 and 11:
324 owed-check filings in 30 days, 157 of them children of an owed-check filing
and chains up to 8 deep; a per-item cap that counted one call's filings; no
dedupe; a re-file loop on human-only data-root work (#5351's six children); a
third of passes leaving every entry owed; `reopen` on a closed item discharging
the entry; `amend_clause` able to swap a clause wholesale; `defer` erasing
entries recorded mid-session. The account is `architecture/automod.md` §3.2k,
"owed-check's inflow".
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts.automod import backlog as B, owed as O, state as S
from workers.sources import owed_check as OC

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
BODY = "Change the sweep so it reports the count, and pin it with a test."


def write_item(d: Path, item_id, *, status="done", name="A thing", tags=("backlog",),
               extra=None, body="Body.") -> Path:
    fm = {"status": status, "priority": "medium", "board": "lloyd",
          "created": "2026-12-20T00:00:00", "tags": list(tags)}
    fm.update(extra or {})
    path = d / f"{item_id}-{name.lower().replace(' ', '-')}.md"
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# {name}\n\n{body}\n",
                    encoding="utf-8")
    return path


def fm_of(path: Path) -> dict:
    return B._split_frontmatter(path.read_text(encoding="utf-8"))[0]


def body_of(path: Path) -> str:
    return B._split_frontmatter(path.read_text(encoding="utf-8"))[1]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(O, "CITE_ROOTS", {"vault": tmp_path / "nv", "repo": tmp_path / "nr"})
    monkeypatch.setattr(O, "_cite_revision", lambda: "")
    return d


def owing(d, item_id, whats, **kw):
    extra = dict(kw.pop("extra", {}) or {})
    extra.setdefault("owed", [{"what": w, "kind": "check", "since": "2026-12-20T00:00:00"}
                              for w in whats])
    p = write_item(d, item_id, extra=extra, **kw)
    return p, O.entries_of(fm_of(p), derived=False)


def work(n=1, name="Report the sweep count", body=BODY, outcome="work"):
    return {"n": n, "outcome": outcome, "evidence": "measured: still missing",
            "follow_up": {"name": name, "body": body}}


# ── finding 1: the per-item cap, the generation cap, the dedupe ──────────────

def test_the_spawn_cap_counts_follow_ups_already_settled_on_the_item(isolated):
    write_item(isolated, 11, status="draft", name="The earlier child")
    p, entries = owing(isolated, 10, ["a second debt"], extra={
        "owed_settled": [{"what": "first", "outcome": "work", "at": "2026-12-21", "follow_up": 11}]})
    out = O.apply_verdict(p, entries, [work()], item_id=10, spawn_cap=1, now=NOW)
    assert out["filed"] == [], "the one slot was spent on an earlier pass"
    assert out["appended"] == [11], "the open earlier child carries it"
    assert "Report the sweep count" in body_of(B._item_path(11))
    assert fm_of(p)["owed_settled"][-1]["appended_to"] == 11
    assert O.entries_of(fm_of(p), derived=False) == [], "the entry settles, it does not re-fire"


def test_past_the_cap_with_no_open_child_the_root_records_it(isolated):
    write_item(isolated, 21, status="done", name="Closed child")
    p, entries = owing(isolated, 20, ["more"], extra={
        "owed_settled": [{"what": "x", "outcome": "work", "at": "2026-12-21", "follow_up": 21}]})
    out = O.apply_verdict(p, entries, [work()], item_id=20, spawn_cap=1, now=NOW)
    assert out["filed"] == [] and out["appended"] == [20]
    assert "Owed work carried here" in body_of(p)


def test_a_child_files_with_its_parent_pointer(isolated):
    p, entries = owing(isolated, 30, ["debt"])
    out = O.apply_verdict(p, entries, [work()], item_id=30, spawn_cap=1, now=NOW)
    (child,) = out["filed"]
    cfm = fm_of(B._item_path(child))
    assert cfm[O.OWED_PARENT_KEY] == 30 and B.OWED_SPAWN_TAG in cfm["tags"]


def test_a_spawned_item_appends_its_work_to_the_root_under_the_generation_cap(isolated):
    write_item(isolated, 40, name="Root")
    # A legacy child: no pointer key, only the trailer `apply_verdict` writes.
    write_item(isolated, 41, tags=(B.OWED_SPAWN_TAG,), name="Child",
               body="Do it.\n\nFiled by owed-check from #40's owed entry: x")
    p, entries = owing(isolated, 42, ["grandchild debt"], tags=(B.OWED_SPAWN_TAG,),
                       extra={O.OWED_PARENT_KEY: 41})
    assert O.owed_lineage(42) == [42, 41, 40]
    out = O.apply_verdict(p, entries, [work()], item_id=42, spawn_cap=1, generation_cap=1,
                          now=NOW)
    assert out["filed"] == [] and out["appended"] == [40]
    assert "#42 is itself 2 owed-check filing(s) deep" in body_of(B._item_path(40))


def test_generation_cap_zero_files_as_before(isolated):
    p, entries = owing(isolated, 52, ["debt"], tags=(B.OWED_SPAWN_TAG,))
    out = O.apply_verdict(p, entries, [work()], item_id=52, spawn_cap=1, generation_cap=0,
                          now=NOW)
    assert len(out["filed"]) == 1


def test_a_tagged_item_with_no_readable_parent_is_its_own_root(isolated):
    write_item(isolated, 60, tags=(B.OWED_SPAWN_TAG,))
    assert O.owed_lineage(60) == [60, 60]


def test_the_dedupe_merges_into_an_open_item_that_covers_it(isolated, monkeypatch):
    from agent_mcp import backlog_similar as SIM
    write_item(isolated, 70, status="draft", name="Report the sweep count",
               body=BODY)
    monkeypatch.setattr(SIM, "semantic_candidates",
                        lambda text, **kw: [{"id": 70, "score": 0.95}])
    p, entries = owing(isolated, 71, ["debt"])
    out = O.apply_verdict(p, entries, [work()], item_id=71, spawn_cap=1, dedupe=True, now=NOW)
    assert out["filed"] == [] and out["appended"] == [70]
    assert fm_of(p)["owed_settled"][-1]["appended_to"] == 70


def test_the_dedupe_withholds_a_filing_a_closed_item_covers(isolated, monkeypatch):
    from agent_mcp import backlog_similar as SIM
    write_item(isolated, 80, status="done", name="Report the sweep count", body=BODY)
    monkeypatch.setattr(SIM, "semantic_candidates",
                        lambda text, **kw: [{"id": 80, "score": 0.95}])
    p, entries = owing(isolated, 81, ["debt"])
    out = O.apply_verdict(p, entries, [work()], item_id=81, spawn_cap=1, dedupe=True, now=NOW)
    assert out["filed"] == [] and out["appended"] == []
    rec = fm_of(p)["owed_settled"][-1]
    assert rec["covered_by"] == 80 and rec["outcome"] == "work"


def test_a_dedupe_that_fails_files_the_child(isolated, monkeypatch):
    from agent_mcp import backlog_similar as SIM

    def boom(*a, **k):
        raise RuntimeError("no daemon")
    monkeypatch.setattr(SIM, "similar_items", boom)
    p, entries = owing(isolated, 90, ["debt"])
    out = O.apply_verdict(p, entries, [work()], item_id=90, spawn_cap=1, dedupe=True, now=NOW)
    assert len(out["filed"]) == 1


# ── finding 5: the re-file loop on human-only data-root work ─────────────────

DATA_STEP = ("human-only: unlink the six top-level _maint_* names under "
             "/home/alansrobotlab/lloyd-data/ — outside the repo and the vault")


def test_work_on_a_human_only_data_root_step_is_ruled_outside(isolated):
    p, entries = owing(isolated, 100, [DATA_STEP])
    out = O.apply_verdict(p, entries, [work(name="Unlink the six names")], item_id=100,
                          spawn_cap=1, refile_guard=True, now=NOW)
    fm = fm_of(p)
    assert out["filed"] == []
    assert [r["what"] for r in fm["owed_outside"]] == [DATA_STEP]
    assert [o["item_id"] for o in O.outside_list()] == [100]


def test_without_the_guard_it_files_as_before(isolated):
    p, entries = owing(isolated, 101, [DATA_STEP])
    out = O.apply_verdict(p, entries, [work(name="Unlink the six names")], item_id=101,
                          spawn_cap=1, refile_guard=False, now=NOW)
    assert len(out["filed"]) == 1


def test_a_landable_step_is_not_ruled_outside(isolated):
    p, entries = owing(isolated, 102, ["human-only: scripts/automod/gate.py needs a guard"])
    out = O.apply_verdict(p, entries, [work()], item_id=102, spawn_cap=1, refile_guard=True,
                          now=NOW)
    assert len(out["filed"]) == 1, "a protected path lands through a round: still work"


def test_a_close_by_filing_books_the_items_clauses_as_carried(isolated):
    p, entries = owing(isolated, 110, ["decide what to do"], status="draft", extra={
        "owed": [{"what": "decide what to do", "kind": "decide", "since": "2026-12-20"}],
        "human_clauses": ["Delete the stray snapshot directory and say why it was kept",
                          "Watch the arrivals file for a week after the landing"]})
    out = O.apply_verdict(p, entries, [work()], item_id=110, spawn_cap=1, refile_guard=True,
                          now=NOW)
    fm = fm_of(p)
    assert out["moved"] == "closed" and len(out["filed"]) == 1
    assert len(out["clauses_settled"]) == 2
    assert O.derived_entries(fm) == [], "the closed item derives nothing to re-file"
    assert all(f"carried by #{out['filed'][0]}" in r["evidence"]
               for r in fm["owed_settled"][-2:])


# ── finding 6: duplicate answers, the refusal note, the back-off ─────────────

def test_two_identical_answers_to_one_entry_are_applied_once(isolated):
    p, entries = owing(isolated, 120, ["confirm it"])
    a = {"n": 1, "outcome": "settled", "evidence": "the nightly shows it"}
    out = O.apply_verdict(p, entries, [a, dict(a, evidence="the nightly shows it, run 3")],
                          item_id=120, now=NOW)
    assert out["remaining"] == 0
    assert fm_of(p)["owed_settled"][-1]["evidence"] == "the nightly shows it, run 3"


def test_answers_that_differ_in_what_they_write_still_collide(isolated):
    answers = [{"n": 1, "outcome": "reopen", "evidence": "x",
                "amend_clause": {"clause": 1, "text": "a"}},
               {"n": 1, "outcome": "reopen", "evidence": "x"}]
    assert O.answer_collisions(O.collapse_duplicate_answers(answers)) == {1}


def test_a_pass_that_moves_nothing_backs_the_item_off_and_progress_resets_it(isolated):
    p, entries = owing(isolated, 130, ["debt"])
    held = [{"n": 1, "outcome": "work", "evidence": "x"}]          # no follow-up named
    out = O.apply_verdict(p, entries, held, item_id=130, stall_backoff=True, now=NOW)
    (e,) = O.entries_of(fm_of(p), derived=False)
    assert fm_of(p)[O.STALL_KEY] == 1 and e["recheck_after"].startswith("2026-12-26")
    assert "no follow_up was given" in e["note"]
    assert any("nothing moved" in n for n in out["notes"])
    O.apply_verdict(p, O.entries_of(fm_of(p), derived=False), held, item_id=130,
                    stall_backoff=True, now=NOW)
    (e,) = O.entries_of(fm_of(p), derived=False)
    assert fm_of(p)[O.STALL_KEY] == 2 and e["recheck_after"].startswith("2026-12-28")
    O.apply_verdict(p, O.entries_of(fm_of(p), derived=False),
                    [{"n": 1, "outcome": "settled", "evidence": "done now"}], item_id=130,
                    stall_backoff=True, now=NOW)
    assert O.STALL_KEY not in fm_of(p)


def test_a_dated_recheck_is_not_a_stall(isolated):
    p, entries = owing(isolated, 131, ["debt"])
    O.apply_verdict(p, entries, [{"n": 1, "outcome": "recheck", "evidence": "after a week",
                                  "recheck_after": "2026-12-27"}],
                    item_id=131, stall_backoff=True, now=NOW)
    assert O.STALL_KEY not in fm_of(p)


def test_the_backoff_is_bounded():
    assert O.stall_backoff_date(9, NOW).startswith("2027-01-01")


# ── finding 9: `reopen` on a closed item ─────────────────────────────────────

def test_reopen_on_a_closed_item_with_a_follow_up_is_work(isolated):
    p, entries = owing(isolated, 140, ["node red at HEAD"])
    out = O.apply_verdict(p, entries, [work(outcome="reopen")], item_id=140, spawn_cap=1,
                          now=NOW)
    assert len(out["filed"]) == 1
    assert fm_of(p)["owed_settled"][-1]["outcome"] == "work"


def test_reopen_on_a_closed_item_without_one_stays_owed_and_says_why(isolated):
    p, entries = owing(isolated, 141, ["node red at HEAD"])
    out = O.apply_verdict(p, entries, [{"n": 1, "outcome": "reopen", "evidence": "red"}],
                          item_id=141, now=NOW)
    (e,) = O.entries_of(fm_of(p), derived=False)
    assert out["moved"] == "" and not fm_of(p).get("owed_settled")
    assert e["rechecks"] == 1 and "closed item" in e["note"]


# ── finding 10: amendments and reopens are bounded ───────────────────────────

def test_an_amendment_that_replaces_the_clause_is_refused(isolated):
    old = ("A spent attempt is refunded when the round died of an engine restart, "
           "pinned by tests/test_workers_queue.py")
    new = "architecture/automod.md cites the new section by name, pinned by a doc-claims test"
    assert O.amendment_coverage(old, new) < O.MIN_AMEND_COVERAGE
    p = write_item(isolated, 150, status="draft", extra={"acceptance_clauses": [old]})
    with pytest.raises(ValueError, match="replaces the clause"):
        O.amend_item_clause(p, 1, new, "why", item_id=150)


def test_an_amendment_that_rewords_the_clause_stands(isolated):
    old = ("A spent attempt is refunded when the round died of an engine restart, "
           "pinned by tests/test_workers_queue.py")
    new = ("A spent attempt is refunded when the round died of an engine restart or an "
           "OOM kill, pinned by tests/test_workers_queue.py")
    p = write_item(isolated, 151, status="draft", extra={"acceptance_clauses": [old]})
    assert O.amend_item_clause(p, 1, new, "why", item_id=151) == old


def test_reopens_past_max_reopens_are_refused(isolated):
    S.append_event({"event": "backlog_implement", "item_id": 160, "phase": "finished"},
                   path=S.LEDGER_PATH)
    prior = [{"what": f"d{i}", "outcome": "reopen", "at": "2026-12-2%d" % i} for i in (1, 2)]
    p, entries = owing(isolated, 160, ["decide"], status="draft",
                       extra={"owed_settled": prior})
    out = O.apply_verdict(p, entries, [{"n": 1, "outcome": "reopen", "evidence": "x",
                                        "ruling": "try again"}],
                          item_id=160, max_reopens=2, now=NOW)
    (e,) = O.entries_of(fm_of(p), derived=False)
    assert out["moved"] == "" and "max_reopens 2" in e["note"]


# ── finding 11: `defer` keeps what was recorded during the session ───────────

def test_defer_keeps_an_entry_recorded_during_the_session(isolated):
    p, entries = owing(isolated, 170, ["asked"])
    O.add_owed(p, ["recorded mid-session"], kind="check")
    O.defer(p, entries, [0], why="no structured answer")
    assert [e["what"] for e in O.entries_of(fm_of(p), derived=False)] == [
        "asked", "recorded mid-session"]


# ── the worker passes the bounds ─────────────────────────────────────────────

def test_inflow_bounds_ship_on_and_read_a_payload():
    assert OC.inflow_bounds({}) == OC.INFLOW_DEFAULTS
    assert OC.inflow_bounds({"generation_cap": 0, "dedupe": False})["generation_cap"] == 0


def test_config_ships_the_bounds_on():
    cfg = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text())
    src = cfg["workers"]["sources"]["owed-check"]
    assert OC.inflow_bounds(src) == OC.INFLOW_DEFAULTS


def test_execute_passes_the_bounds_to_apply_verdict(isolated, monkeypatch):
    from workers.sources import _common as C
    owing(isolated, 180, ["confirm it"])
    seen = {}
    real = O.apply_verdict

    def spy(*a, **kw):
        seen.update(kw)
        return real(*a, **kw)

    async def fake(prompt, **kw):
        return {"structured": {"entries": [{"n": 1, "outcome": "settled", "evidence": "ok"}],
                               "summary": "s"}, "session_id": "sess"}
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    monkeypatch.setattr(O, "apply_verdict", spy)

    class Job:
        payload = {"apply": True, "item_id": 180, "generation_cap": 3}
    out = asyncio.run(OC.execute(Job()))
    assert out["status"] == "success"
    assert seen["generation_cap"] == 3 and seen["dedupe"] is True and seen["max_reopens"] == 2
