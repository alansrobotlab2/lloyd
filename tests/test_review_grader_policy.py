"""Cut 2 of senses-not-supervision: the grader judges its own history.

`review.decide()` had become a policy table with a row per incident — seams
first/always/never, precheck severities, amendment exemptions, attempts keyed
by head then patch-id, two caps. Every row answered one of two questions on
the grader's behalf, from outside the evidence: *is this the same refusal as
last time?* and *can the author fix this inside the round?* The grader holds
the diff, the clauses, its own prior reviews and the tree. It is the one
placed to answer them, and since 2026-09-12 it does. The table was retired
on 2026-09-24; an object written before the two fields existed still
decides as the table decided it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.automod import review as RV


def _parsed(**kw):
    base = dict(premise="sound", clauses=[], test_honesty=[],
                seams_unverified=[], downgraded=[], summary="ok")
    base.update(kw)
    return base


def _clause(idx, verdict, **kw):
    c = dict(clause=idx, verdict=verdict, evidence_path="app/x.py", evidence_line=1,
             test_node_id="tests/t.py::test_x", how_verified="ran", note="n")
    c.update(kw)
    return c


def _honesty(actionable=True, same=False, **kw):
    h = dict(file="tests/t.py", line=3, severity="blocking", problem="p",
             actionable_in_round=actionable, same_as_prior=same)
    h.update(kw)
    return h


def _seam(actionable=True, same=False, testable=True):
    return dict(seam="loopback POST", testable_before_landing=testable,
                actionable_in_round=actionable, same_as_prior=same)


# ---------------------------------------------------------------------------
# the fields
# ---------------------------------------------------------------------------

def test_the_schema_asks_for_both_judgments_on_every_finding():
    props = RV.REVIEW_SCHEMA["properties"]
    for key in ("test_honesty", "seams_unverified"):
        item = props[key]["items"]
        assert "actionable_in_round" in item["required"], key
        assert "same_as_prior" in item["required"], key


def test_old_objects_default_to_the_old_reading():
    """Absent `actionable_in_round` reads True — every finding blocked — and
    absent `same_as_prior` reads False. So an object from before the fields
    existed is not silently reinterpreted.
    """
    assert RV._judgments({}) == {"actionable_in_round": True, "same_as_prior": False}
    assert RV._judgments({"actionable_in_round": "yes"})["actionable_in_round"] is True
    assert RV._judgments({"actionable_in_round": False})["actionable_in_round"] is False


def test_parse_review_carries_the_fields_through(tmp_path):
    obj = {"premise": "sound", "clauses": [],
           "test_honesty": [{"file": "tests/t.py", "line": 1, "severity": "blocking",
                             "problem": "x", "actionable_in_round": False,
                             "same_as_prior": True}],
           "seams_unverified": [{"seam": "s", "testable_before_landing": True,
                                 "actionable_in_round": False, "same_as_prior": False}]}
    parsed = RV.parse_review(obj, worktree=tmp_path, changed_tests=[], n_clauses=0)
    assert parsed["test_honesty"][0]["actionable_in_round"] is False
    assert parsed["test_honesty"][0]["same_as_prior"] is True
    assert parsed["seams_unverified"][0]["actionable_in_round"] is False


def test_a_bare_string_seam_still_parses_as_actionable(tmp_path):
    obj = {"premise": "sound", "clauses": [], "test_honesty": [],
           "seams_unverified": ["a loopback POST"]}
    parsed = RV.parse_review(obj, worktree=tmp_path, changed_tests=[], n_clauses=0)
    assert parsed["seams_unverified"][0]["actionable_in_round"] is True


# ---------------------------------------------------------------------------
# decide_by_grader
# ---------------------------------------------------------------------------

def test_an_actionable_finding_refuses():
    kind, findings = RV.decide_by_grader(_parsed(test_honesty=[_honesty(actionable=True)]), [])
    assert kind == "retry"
    assert "test honesty" in findings


def test_a_non_actionable_finding_is_advisory():
    """The finding the table refused twice and aborted on: a seam only
    production can cross. The grader says so; the round lands with it in the
    report.
    """
    kind, findings = RV.decide_by_grader(_parsed(seams_unverified=[_seam(actionable=False)]), [])
    assert kind == "pass"
    assert "loopback POST" in findings, "still in the report"


def test_a_repeat_is_marked_in_the_findings():
    kind, findings = RV.decide_by_grader(
        _parsed(test_honesty=[_honesty(actionable=True, same=True)]), [])
    assert kind == "retry"
    assert "[repeat]" in findings


def test_an_unmet_clause_refuses_whatever_the_findings_say():
    kind, _ = RV.decide_by_grader(_parsed(clauses=[_clause(1, "unmet")]), [])
    assert kind == "retry"


def test_post_landing_and_unsatisfiable_keep_their_meanings():
    kind, findings = RV.decide_by_grader(_parsed(clauses=[_clause(1, "post_landing")]), [])
    assert kind == "pass" and "after landing" in findings
    kind, findings = RV.decide_by_grader(_parsed(clauses=[_clause(1, "unsatisfiable")]), [])
    assert kind == "retry" and "automod_amend_clause" in findings


def test_a_precheck_is_a_fact_and_blocks_by_its_severity():
    """The pattern findings are not the grader's judgment to override."""
    kind, _ = RV.decide_by_grader(_parsed(), [
        {"file": "tests/t.py", "line": 1, "problem": "`or True`", "severity": "blocking"}])
    assert kind == "retry"
    kind, _ = RV.decide_by_grader(_parsed(), [
        {"file": "tests/t.py", "line": 1, "problem": "no new test", "severity": "advisory"}])
    assert kind == "pass"


def test_unsound_is_still_the_graders_call_alone():
    kind, _ = RV.decide_by_grader(_parsed(premise="unsound", summary="no"), [])
    assert kind == "unsound"


# ---------------------------------------------------------------------------
# severity decides (landing pace, 2026-09-13)
# ---------------------------------------------------------------------------

def test_an_advisory_finding_never_refuses_however_actionable():
    """The grader era's first day: 60 advisory test-honesty entries against
    one blocking, 43 of the advisory ones "actionable" — a docstring number
    is always fixable — and test honesty led 15 of 21 refusals. #484 met
    every clause four rounds running and was refused on a new nit each time.
    """
    kind, findings = RV.decide_by_grader(
        _parsed(clauses=[_clause(1, "met")],
                test_honesty=[_honesty(actionable=True, severity="advisory",
                                       problem="docstring says 118, the fixture makes 119")]), [])
    assert kind == "pass"
    assert "advisory tests/t.py:3: docstring says 118" in findings, "still in the report"


def test_a_blocking_finding_the_round_cannot_fix_is_demoted_not_dropped():
    kind, findings = RV.decide_by_grader(
        _parsed(test_honesty=[_honesty(actionable=False, severity="blocking",
                                       problem="the node is live_vault")]), [])
    assert kind == "pass"
    assert "the node is live_vault (blocking, but not fixable in this round)" in findings


def test_a_blocking_actionable_finding_refuses():
    kind, findings = RV.decide_by_grader(
        _parsed(test_honesty=[_honesty(actionable=True, severity="blocking",
                                       problem="`x == [] or True`")]), [])
    assert kind == "retry" and findings.startswith("test honesty tests/t.py:3: `x == [] or True`")


def test_a_refused_amendment_refuses_under_the_grader_policy_too():
    """`decide` emitted this finding and `decide_by_grader` dropped it: a
    weakened clause the grader refused could pass on the weakened text."""
    parsed = _parsed(clauses=[_clause(1, "met")], amendments_ok=False,
                     amendments_note="the new clause drops the A/B")
    kind, findings = RV.decide(parsed, [], amendments=[{"clause": 1}])
    assert kind == "retry"
    assert "amendment of clause(s) 1 refused" in findings and "drops the A/B" in findings
    # No amendment shown: the flag is inert, as under the table.
    assert RV.decide(parsed, [], amendments=[])[0] == "pass"


# ---------------------------------------------------------------------------
# seams keep the attempt rule, and repeats advise
# ---------------------------------------------------------------------------

def test_a_testable_seam_refuses_on_the_first_attempt():
    kind, findings = RV.decide(_parsed(seams_unverified=[_seam()]), [],
                               attempt=1, policy="first")
    assert kind == "retry" and findings.startswith("seam unverified: loopback POST")


def test_a_testable_seam_advises_on_the_second_attempt():
    """`seams_block` was dead code under `grader`: a testable seam refused
    every attempt, decisive in 4 of the first 21 refusals."""
    kind, findings = RV.decide(_parsed(seams_unverified=[_seam()]), [],
                               attempt=2, policy="first")
    assert kind == "pass"
    assert "seam unverified (attempt 2, not refusing again): loopback POST" in findings
    # `always` still means always.
    assert RV.decide(_parsed(seams_unverified=[_seam()]), [],
                     attempt=2, policy="always")[0] == "retry"


@pytest.mark.parametrize("attempt", [1, 2, 3])
def test_a_repeated_seam_never_refuses(attempt):
    kind, findings = RV.decide(_parsed(seams_unverified=[_seam(same=True)]), [],
                               attempt=attempt, policy="always")
    assert kind == "pass"
    assert "(repeat, not refusing again)" in findings


def test_the_shipped_seams_policy_is_never():
    """2026-09-24: over the week before, 72 of 130 review send-backs had every
    clause `met` and were refused only on an unverified seam on attempt 1. The
    seam is recorded on the item as a post-landing check instead. The code
    default stays `first` so `redecide --seams-policy` replays history, and
    the retired `review.policy` key is gone from config."""
    from app.config import CONFIG
    review = (CONFIG.get("automod") or {}).get("review") or {}
    assert review.get("seams_block") == "never"
    assert "policy" not in review
    assert RV.seams_policy() == "never"


def test_under_never_a_testable_seam_on_attempt_one_advises():
    kind, findings = RV.decide(_parsed(clauses=[_clause(1, "met")], seams_unverified=[_seam()]),
                               [], attempt=1, policy="never")
    assert kind == "pass"
    assert "seam unverified (advisory under seams_block=never): loopback POST" in findings
    assert "not refusing again" not in findings
    # The rung-level half — the pass's `advisory_seams` and the item's
    # `post_landing_seams` — is `tests/test_review_transport.py::
    # test_under_the_shipped_never_a_testable_seam_rides_the_pass_to_the_item`.


@pytest.mark.parametrize("attempt,seam_kind", [(1, "retry"), (2, "pass")])
@pytest.mark.parametrize("parsed,pre,expected", [
    (_parsed(), [], "pass"),
    (_parsed(clauses=[_clause(1, "met")]), [], "pass"),
    (_parsed(clauses=[_clause(1, "unmet")]), [], "retry"),
    (_parsed(clauses=[_clause(1, "partial", downgraded=["x"])]), [], "retry"),
    (_parsed(test_honesty=[dict(file="tests/t.py", line=1, severity="blocking", problem="p")]), [],
     "retry"),
    (_parsed(seams_unverified=[dict(seam="s", testable_before_landing=True)]), [], "SEAM"),
    (_parsed(seams_unverified=[dict(seam="s", testable_before_landing=False)]), [], "pass"),
    (_parsed(), [{"file": "tests/t.py", "line": 1, "problem": "`or True`", "severity": "blocking"}],
     "retry"),
    (_parsed(premise="unsound", summary="no"), [], "unsound"),
])
def test_an_object_without_the_fields_decides_as_it_always_did(parsed, pre, expected,
                                                               attempt, seam_kind):
    """Every calibration case and every backfill row predates the two
    judgment fields. Read without them a finding is blocking, actionable and
    new, so under `first` these decide exactly as the retired table did — a
    testable seam refuses on attempt 1 and advises on attempt 2 — and
    `redecide --seams-policy first` replays the past unchanged."""
    import copy
    want = seam_kind if expected == "SEAM" else expected
    assert RV.decide(copy.deepcopy(parsed), list(pre), attempt=attempt,
                     policy="first")[0] == want


# ---------------------------------------------------------------------------
# the grader sees its own history
# ---------------------------------------------------------------------------

def test_the_prior_reviews_block_renders_verdicts_and_findings():
    block = RV._prior_reviews_block([
        {"ok": True, "attempt": 1, "head": "abcdef1234", "blocking": True,
         "clauses": [{"clause": 1, "verdict": "met"}, {"clause": 2, "verdict": "unmet"}],
         "findings": "clause 2 unmet: no test"},
        {"ok": False, "error": "grader down"},
    ])
    assert "<prior_reviews>" in block
    assert "attempt 1 on abcdef12: refused; c1=met, c2=unmet" in block
    assert "clause 2 unmet: no test" in block
    assert "grader down" not in block, "an ungraded attempt is not a review"


def test_the_prior_reviews_block_names_each_reviews_round():
    """The history spans rounds now, so a row that did not say whose review
    it was would read as this round's refusal."""
    block = RV._prior_reviews_block([
        {"ok": True, "round_id": "SM_20260913_173156", "attempt": 2, "head": "a" * 40,
         "blocking": True, "clauses": [{"clause": 4, "verdict": "partial"}], "findings": "c4"},
        {"ok": True, "round_id": "SM_20260913_180142", "attempt": 1, "head": "b" * 40,
         "blocking": False, "clauses": [{"clause": 4, "verdict": "met"}], "findings": ""},
    ])
    assert "- round SM_20260913_173156 attempt 2 on aaaaaaaa: refused; c4=partial" in block
    assert "- round SM_20260913_180142 attempt 1 on bbbbbbbb: passed; c4=met" in block
    assert "Earlier reviews of THIS item" in block


def test_no_prior_reviews_means_no_block():
    assert RV._prior_reviews_block([]) == ""


def test_the_prompt_leads_with_the_prior_reviews():
    text = RV.build_prompt(
        contract={"clauses": ["the flag defaults to off"], "amendments": [], "human_clauses": [], "id": 1,
                  "title": "t", "body": "b"},
        diff="d", diff_truncated=False, changed_tests=[], test_counts={},
        worktree=Path("/wt"), run_tests=Path("/wt/run"),
        prior_reviews=[{"ok": True, "attempt": 1, "head": "abc", "blocking": True,
                        "clauses": [], "findings": "seam unverified: X"}])
    assert text.startswith("<prior_reviews>")
    assert "same_as_prior" in text and "actionable_in_round" in text


# ---------------------------------------------------------------------------
# redecide: the rules measured on recorded grader output
# ---------------------------------------------------------------------------

def _write_ledger(path, events):
    import json
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def test_redecide_replays_recorded_reviews_under_todays_rules(tmp_path, monkeypatch):
    """The acceptance measurement for the landing-pace change: re-decide the
    grader era's refusals on the output the grader actually recorded, with no
    model in the loop."""
    from scripts.automod import review_tools as RT
    ledger = tmp_path / "promotions.jsonl"
    nit = {"file": "tests/t.py", "line": 3, "severity": "advisory", "problem": "docstring number",
           "actionable_in_round": True, "same_as_prior": False}
    _write_ledger(ledger, [
        # too old: outside --since
        {"event": "review", "ok": True, "ts": 100.0, "round_id": "SM_old", "item_id": 1,
         "attempt": 1, "kind": "retry", "premise": "sound", "clauses": [], "test_honesty": [nit]},
        # #484's shape: every clause met, refused on an advisory nit
        {"event": "review", "ok": True, "ts": 1000.0, "round_id": "SM_a", "item_id": 484,
         "attempt": 1, "kind": "retry", "blocking": True, "premise": "sound",
         "clauses": [{"clause": 1, "verdict": "met"}], "test_honesty": [nit],
         "seams_unverified": [], "seams_untestable": []},
        # #860's shape: a suite-level node Python downgraded
        {"event": "review", "ok": True, "ts": 1001.0, "round_id": "SM_b", "item_id": 860,
         "attempt": 1, "kind": "retry", "blocking": True, "premise": "sound",
         "clauses": [{"clause": 8, "verdict": "partial", "test_node_id": "tests/ -k autoresearch",
                      "how_verified": "ran",
                      "downgraded": ["test_node_id not in a test file this diff changed"]}],
         "test_honesty": [], "seams_unverified": [], "seams_untestable": []},
        # an old event whose testable seam still refuses on attempt 1
        {"event": "review", "ok": True, "ts": 1002.0, "round_id": "SM_c", "item_id": 9,
         "attempt": 1, "kind": "retry", "blocking": True, "premise": "sound",
         "clauses": [{"clause": 1, "verdict": "met"}], "test_honesty": [],
         "seams_unverified": ["loopback POST"], "seams_untestable": []},
        # a recorded pass, and an ungraded row that is not a review at all
        {"event": "review", "ok": True, "ts": 1003.0, "round_id": "SM_d", "item_id": 9,
         "attempt": 1, "kind": "pass", "premise": "sound",
         "clauses": [{"clause": 1, "verdict": "met"}], "test_honesty": [], "seams_unverified": []},
        {"event": "review", "ok": False, "ts": 1004.0, "round_id": "SM_e", "error": "grader down"},
    ])
    out = RT.redecide(since_ts=500.0, ledger=ledger, seams_policy="first")
    got = {r["round_id"]: (r["recorded"], r["redecided"]) for r in out["rows"]}
    assert got == {"SM_a": ("retry", "pass"), "SM_b": ("retry", "pass"),
                   "SM_c": ("retry", "retry"), "SM_d": ("pass", "pass")}
    assert (out["refusals"], out["refusals_now_pass"]) == (3, 2)
    assert (out["passes"], out["passes_now_refused"]) == (1, 0)
    assert out["approximated_clauses"] == 1 and "approximated" in out["note"]
    # Without the approximation, the suite-level clause stays what Python recorded.
    strict = RT.redecide(since_ts=500.0, ledger=ledger, seams_policy="first",
                         approximate=False)
    assert {r["round_id"]: r["redecided"] for r in strict["rows"]}["SM_b"] == "retry"
    # The shipped `never` replays the seam-only refusal as a pass, and the CLI
    # flag reaches the same argument.
    never = RT.redecide(since_ts=500.0, ledger=ledger, seams_policy="never")
    assert {r["round_id"]: r["redecided"] for r in never["rows"]}["SM_c"] == "pass"
    seen = {}
    monkeypatch.setattr(RT, "redecide", lambda **kw: seen.update(kw) or {
        "rows": [], "seams_policy": kw["seams_policy"], "refusals": 0, "refusals_now_pass": 0,
        "passes": 0, "passes_now_refused": 0, "approximated_clauses": 0, "note": ""})
    assert RT.main(["redecide", "--since", "2026-09-01", "--seams-policy", "first"]) == 0
    assert seen["seams_policy"] == "first"


def test_redecide_reads_full_seam_judgments_when_the_event_carries_them():
    from scripts.automod import review_tools as RT
    ev = {"premise": "sound", "clauses": [], "seams_unverified": ["s"], "seams_untestable": [],
          "seams": [{"seam": "s", "testable_before_landing": True, "actionable_in_round": False,
                     "same_as_prior": True}]}
    parsed, _ = RT.parsed_from_event(ev)
    assert parsed["seams_unverified"][0]["same_as_prior"] is True
    old = {k: v for k, v in ev.items() if k != "seams"}
    parsed, _ = RT.parsed_from_event({**old, "seams_untestable": ["s"]})
    assert parsed["seams_unverified"] == [{"seam": "s", "testable_before_landing": False,
                                           "actionable_in_round": True, "same_as_prior": False}]


# ── #1868: the vault route now reads the policy too, so pin the code route's ──
# ── verdicts against drift from the other side of the same decision.          ──

@pytest.mark.parametrize("policy,verdicts", [
    ("never", ("pass", "pass")),
    ("first", ("retry", "pass")),
    ("always", ("retry", "retry")),
])
def test_the_seam_matrix_is_one_measurement_for_every_caller(policy, verdicts):
    """The three `seams_block` values at attempts 1 and 2, in one place. The
    vault route used to answer this question with a caller-supplied constant
    (`decide(parsed, [])` → `policy="first"`, `attempt=1`) while the code rung
    read the config, and the two surfaces disagreed about what blocks: 4
    `vault_review` rows carry the blocking spelling after
    2026-09-24 shipped `seams_block: never`. The row that fixes the vault half
    is this matrix, so it has to name all six verdicts and not just the two the
    other tests happen to exercise."""
    got = tuple(RV.decide(_parsed(seams_unverified=[_seam()]), [],
                          attempt=attempt, policy=policy)[0]
                for attempt in (1, 2))
    assert got == verdicts, f"{policy}: {got}"


def test_the_code_rung_threads_the_policy_and_its_own_attempt():
    """#1868's clause 5 is that the code rung is UNTOUCHED, which is only a
    property worth pinning if a reader can see the two arguments the vault route
    was missing. `Gate.rung_review` is the live call; the vault grader now passes
    the same pair. A rung that stopped passing either would decide a seam on the
    default (`first`, attempt 1) and re-create the bug on the surface that was
    already right.

    #1903 renamed the call the rung makes — the decision now comes back with its
    blocking entries as a list, for the second reader — so the needle names the
    call by its NEW spelling. Both arguments it asserts are the same two, and a
    rung that dropped either still fails here exactly as it did before."""
    import inspect

    from scripts.automod.gate import Gate
    src = inspect.getsource(Gate.rung_review)
    at = src.index("RV.decide_with_entries(")
    call = src[at:at + 200]
    assert "attempt=attempt" in call, call
    assert "policy=RV.seams_policy()" in call, call


# ── the fence/rail conflict: the word is Python's, the judgement is not ─────
#
# Item #5246 clause 3 fenced its diff to two paths, architecture/memory.md and
# agent_mcp/fact_improvement.py — the exact shape the pin rail measures in
# scripts/automod/gate.py:3309-3314. No diff satisfied both rails: the round
# that carried the pin the rail demands was refused for carrying it, and the
# round that obeyed the fence was refused by the rail.
#
# Two full gates and two aborts, and the re-offered item met the identical
# refusal at a third head. The grader's word at the three-path head was the one
# the amendment route will not act on, so abort was the only legal move left.
# The grader cannot see the rail at all: git grep for the rung's own name in
# the review module returns zero hits, and its definition of unsatisfiable
# lists a clause that contradicts the tree, another clause, or a fact it
# measured — a gate rail is none of the three. So the re-verdict is made in
# Python, from the clause text, over the same two testpaths functions the rail
# reads.

# The rung harness lives with the review-transport suite. This file's style is
# to import inside the node that needs it, so each of the five nodes below
# carries its own `from tests.test_review_transport import …`.

FENCED = ("The diff touches only architecture/memory.md and agent_mcp/fact_improvement.py "
          "(the figures are parsed, not needle-matched)")
FENCED_WITH_TEST = ("The diff touches only agent_mcp/fact_improvement.py and "
                    "tests/test_architecture_coverage_doc_claims.py")
UNFENCED = "The planner docstring quotes the same scanned/total pair as the page"


def _contract(*clauses):
    return {"id": 7, "title": "t", "body": "b", "clauses": list(clauses), "path": "",
            "amendments": [], "human_clauses": []}


def test_a_fenced_clause_is_re_verdicted_unsatisfiable_and_names_the_rail(monkeypatch, tmp_path):
    """The deadlock clause, graded by the rung rather than by the model."""
    from tests.test_review_transport import UNMET, _Gate, _arm, _grader
    grade = _grader(UNMET)
    events = _arm(monkeypatch, tmp_path, grade=grade, head="c" * 40, contract=_contract(FENCED))
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert ok is False
    clause = data["clauses"][0]
    assert clause["verdict"] == "unsatisfiable", "the rung overrode the grader's word"
    assert RV.PIN_RAIL_SITE in clause["note"], clause["note"]
    assert RV.PIN_RAIL_SITE == "scripts/automod/gate.py:3309", RV.PIN_RAIL_SITE
    assert "unmet" in clause["note"], "the grader's own word stays in the note"
    assert "spends no attempt" in detail and "automod_amend_clause" in detail, detail
    # The marker's own `how_verified` is `inferred`, which by the honesty rule
    # would make the entry NON-blocking — and a non-blocking void clause is a
    # contract a round could be accepted against.
    assert clause["blocking"] is True, clause
    row = [e for e in events if e.get("event") == "review"
           and e.get("source") != "policy_verdict"][-1]
    # ok True is the CALL succeeding; the refusal is kind/blocking. The verdicts
    # are what the next gate's attempt count is read off (scripts/automod/
    # gate.py:6000 replays these rows), so they have to be on the row and not
    # only in the detail string a round reads once.
    assert row["kind"] == "retry" and row["blocking"] is True, row
    assert [c["verdict"] for c in row["clauses"]] == ["unsatisfiable"]
    assert row["blocking_entries"][0]["kind"] == "unsatisfiable", row["blocking_entries"]
    assert "automod_amend_clause" in row["findings"], row["findings"]


def test_the_fence_refusal_charges_the_round_no_attempt(monkeypatch, tmp_path):
    """Amend-and-regate has to be a move the cap still allows."""
    from tests.test_review_transport import UNMET, _Gate, _arm, _grader, _refusal
    prior = [{**_refusal("a" * 40, 1), "clauses": [{"clause": 1, "verdict": "unsatisfiable"}]}]
    _arm(monkeypatch, tmp_path, grade=_grader(UNMET), head="c" * 40, prior=prior,
         contract=_contract(FENCED))
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["review_attempt"] == 1, "the prior fence refusal was never counted as spent"
    assert "0/2 spent" in detail, detail


def test_a_clause_without_a_fence_still_grades_unmet_and_spends_the_attempt(monkeypatch, tmp_path):
    """Clause 3's other half: an incomplete-but-satisfiable clause is `unmet`.

    Nothing about the fence is wrong with a clause that has none — the round
    simply has not done the work yet, and that still costs an attempt.
    """
    from tests.test_review_transport import UNMET, _Gate, _arm, _grader, _refusal
    prior = [_refusal("a" * 40, 1, "clause 1 unmet")]
    _arm(monkeypatch, tmp_path, grade=_grader(UNMET), head="c" * 40, prior=prior,
         contract=_contract(UNFENCED))
    ok, detail, data = _Gate(7, ["app/x.py"], tmp_path).rung_review()
    assert data["clauses"][0]["verdict"] == "unmet"
    assert data["review_attempt"] == 2, "a real refusal of a real diff is still spent"
    assert "spends no attempt" not in detail, detail


def test_a_fence_that_admits_a_test_file_is_graded_unmet(monkeypatch, tmp_path):
    from tests.test_review_transport import UNMET, _Gate, _arm, _grader
    # The rail is satisfiable here (the fence carries a `tests/` path), so the
    # clause is merely unmet and the round still owes an attempt for it.
    _arm(monkeypatch, tmp_path, grade=_grader(UNMET), head="c" * 40,
         contract=_contract(FENCED_WITH_TEST))
    ok, detail, data = _Gate(7, ["app/x.py", "tests/test_x.py"], tmp_path).rung_review()
    assert data["clauses"][0]["verdict"] == "unmet"
    assert "gate.py:3309" not in data["clauses"][0]["note"]
    assert data["review_attempt"] == 1


def test_the_pin_rail_still_refuses_a_code_only_diff(tmp_path, monkeypatch):
    """The rail keeps its teeth: nothing here exempts an unpinned code change.

    Driven through the real rung on a throwaway repo, not against source text —
    the only existing node for this rail,
    `test_preflight_refuses_a_contract_with_no_clauses_or_no_test` in
    tests/test_automod_review.py:2841, asserts two strings from gate.py and
    never enters the branch.
    """
    from scripts.automod import backlog as B, gate as G, state as S
    from tests.test_review_transport import git, write_item
    board = tmp_path / "backlog"
    board.mkdir()
    # This file has no backlog fixture of its own, and `isolated` is a fixture
    # of the transport module — invisible here at collection time.
    monkeypatch.setattr(B, "BACKLOG_DIR", board)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    write_item(board, 7, clauses=[FENCED, UNFENCED])
    live = tmp_path / "live"
    (live / "app").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(live))
    git(live, "config", "user.email", "t@e.com")
    git(live, "config", "user.name", "t")
    (live / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (live / "app" / "m.py").write_text("V = 1\n", encoding="utf-8")
    git(live, "add", "-A")
    git(live, "commit", "-q", "-m", "base")
    base = git(live, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live, "worktree", "add", "-q", "-b", "automod/teeth", str(wt), base)

    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(G.S, "is_halted", lambda: False)
    monkeypatch.setattr(G.S, "is_broken", lambda: False)

    # clause 3's exact fence as a diff: one non-test `.py`, no test file.
    (wt / "app" / "m.py").write_text("V = 2\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "code only")
    ok, reason, _ = G.Gate("SM_T", wt, base, item_id=7, live_root=live).rung_preflight()
    assert ok is False and "nothing pins a clause" in reason, reason

    # The same item with the pin the rail asks for is admitted by that check.
    (wt / "tests").mkdir()
    (wt / "tests" / "test_m.py").write_text("def test_m():\n    assert True\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "and the pin")
    ok, reason, _ = G.Gate("SM_T", wt, base, item_id=7, live_root=live).rung_preflight()
    assert "nothing pins a clause" not in reason, reason
