"""#4978 — the reader that publishes how many recorded rounds carry a guardrail
reduction, while nothing is armed.

#4932 shipped the judge disarmed on purpose (`GUARDRAIL_MODE = "report_only"` at
`scripts/automod/guardrails.py:85`, a file in `spec.DENIED_GLOBS`), and shipped it
with no reader at all: `git grep -n guardrail_shrink` at HEAD 34e0605eb returned
`scripts/automod/{gate,guardrails,spec}.py` plus two test files — no alarm, no daily
record, no job. The finding's only traces were `data.buckets.guardrail_shrink` in a
round's `gate.json`, which is deleted with the worktree, and the
`; guardrail_shrink: <finding>` phrase clipped into the ledger's `detail[:500]`. So the
standing check "re-read each round's buckets by hand" ran exactly when a triage happened
to open this note, and `gate.py`'s own docstring names the failure mode: "a gate record
nobody opens is a finding nobody reads".

The nodes here pin the four ways a reader like this lies, plus the one thing it must
never do (arm the refusal):

  * a `0` printed over a corpus that was never read. The live corpus on 2026-12-08 is
    3,204 `gate.json` with zero non-empty buckets, and the buckets key is present at
    all in only 33 of them, because `_shrink()` returns `{}` when there is nothing to
    record — so "key absent" is not "key empty", and neither is "the round never
    gated". `count: 0` is printed only with those denominators attached; an unreadable
    corpus gets `count: null` and `verdict: unknown`.
  * the ledger's archived months. Of 108,787 ledger lines on 2026-12-08, 88,627 live in
    `promotions-archive-{202609,202610,202611}.jsonl.gz`, so a reader over the live file
    alone saw 20,160 rows — and a finding whose round's worktree is gone can ONLY be
    found there. One node seeds a finding in an archive and requires it be counted.
  * the ledger's noise. 12 rows contain the bare string `guardrail_shrink` at HEAD and
    every one is pyright or review prose naming `tests/test_automod_guardrail_shrink.py`,
    not a reduction. The marker's colon is what separates them, and nodes plant exactly
    that shape.
  * the clip hole. The ledger stores `detail[:500]` with no clip note, so a long
    preflight detail can lose the note there while `gate.json` keeps it; the reader
    publishes how many of its marker rows sit at that length instead of pretending the
    backstop is airtight.

The finding strings are not invented: `FINDING_A` is the verbatim `spec.check_scope`
output for the #4932 triage seed (dropping `email_send`, `email_reply` and
`email_forward` from `app/harness/policy.py::TIER2_TOOLS`), captured on this tree, and
the last node re-derives it to prove it.
"""
from __future__ import annotations

import gzip
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "maintenance" / "guardrail_shrink_watch.py"

#: Verbatim `spec.check_scope` output for the #4932 triage seed. If the reader ever
#: paraphrases, truncates or re-orders a finding, the clause-2 node fails.
FINDING_A = ("app/harness/policy.py::TIER2_TOOLS reduced: dropped "
             "`email_forward`, `email_reply`, `email_send` (defends T-25, T-30 in "
             "architecture/threat-model.md)")
#: Same shape, second registered constant, so a two-round corpus is two rounds and not
#: one round counted twice.
FINDING_B = ("app/harness/protected_paths.py::PROTECTED_WRITE_ROOTS reduced: "
             "dropped `~/lloyd/.venvs` (defends T-25 in architecture/threat-model.md)")


@pytest.fixture(scope="module")
def gsw():
    assert SCRIPT.is_file(), (f"{SCRIPT} is not on disk — the reader #4978 asks for "
                             "does not exist, so none of its clauses can be pinned")
    spec = importlib.util.spec_from_file_location("guardrail_shrink_watch",
                                                  os.fspath(SCRIPT))
    # `spec_from_file_location` is typed `ModuleSpec | None`. The assert is what makes a
    # load failure name the loader, and it keeps three optional-access findings out of
    # this round's own record — the same class of pyright noise that is the ONLY thing
    # mentioning `guardrail_shrink` in the live ledger today, which is why the reader's
    # marker requires the colon.
    assert spec is not None and spec.loader is not None, f"{SCRIPT} cannot be loaded"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── corpus builders ───────────────────────────────────────────────────────

def _round(state_dir: Path, round_id: str, *, shrink="absent", flat=True,
           rung_name: str = "preflight", detail: str = "3 file(s) in scope"):
    """Write `rounds/<round_id>/gate.json` in the shape `gate.py` actually writes.

    `shrink` is `"absent"` (no key anywhere — `_shrink()`'s `{}` return, which is the
    shape of 3,171 of the live corpus's 3,204 rounds), `"empty"`
    (`buckets.guardrail_shrink == []`, what `spec.check_scope` leaves at spec.py:802),
    or a finding string/list (a recorded reduction, plus the `_shrink_note` phrase in
    the rung detail exactly as the gate appends it).
    """
    buckets: dict = {"allowed": ["scripts/x.py"], "protected": [], "denied": [],
                     "unlisted": []}
    data: dict = {"buckets": buckets}
    if shrink == "empty":
        buckets["guardrail_shrink"] = []
    elif shrink != "absent":
        findings = [shrink] if isinstance(shrink, str) else list(shrink)
        buckets["guardrail_shrink"] = list(findings)
        if flat:
            data["guardrail_shrink"] = list(findings)
        if isinstance(shrink, str):
            detail = f"{detail}; guardrail_shrink: {shrink}"
    report = {"round_id": round_id, "base": "a" * 40, "head": "b" * 40, "ok": True,
              "changed_paths": ["scripts/x.py"],
              "rungs": [{"name": rung_name, "ok": True, "detail": detail,
                         "seconds": 4.2, "data": data}]}
    target = state_dir / "rounds" / round_id
    target.mkdir(parents=True, exist_ok=True)
    (target / "gate.json").write_text(json.dumps(report), encoding="utf-8")
    return target / "gate.json"


def _gate_row(round_id: str, *, detail: str = "3 file(s) in scope",
              rung: str = "preflight", ts: float = 1796700000.0) -> dict:
    """A `gate` ledger row, the shape `scripts/automod/gate.py` appends."""
    return {"ts": ts, "created_at": "2026-12-07T18:00:00Z", "event": "gate",
            "round_id": round_id, "rung": rung, "ok": True, "detail": detail,
            "skipped": False, "seconds": 4.2}


#: The two prose rows the live corpus actually carries for `SM_20261208_020123`
#: (#4978's own round): the reviewer's advisory and the implementer's tail, each
#: quoting the phrase `gate._shrink_note` composes. Field names and value shapes are
#: the live row's, read off `promotions.jsonl` on 2026-12-12.
def _review_row(round_id: str, *, findings: str, ts: float = 1796700001.0) -> dict:
    return {"ts": ts, "created_at": "2026-12-08T02:30:00Z", "event": "review",
            "round_id": round_id, "item_id": 4978, "kind": "refused",
            "blocking": True, "attempt": 1, "clauses": [], "findings": findings}


def _implement_row(round_id: str, *, tail: str, ts: float = 1796700002.0) -> dict:
    return {"ts": ts, "created_at": "2026-12-08T02:40:00Z",
            "event": "backlog_implement", "round_id": round_id, "item_id": 4978,
            "status": "done", "chain": 1, "continuable": False,
            "findings_appended": 0, "response_tail": tail}


#: The reviewer's sentence about THIS file, verbatim from the live row. It is prose
#: about the marker, and it is what inflated the published figure.
PROSE_QUOTE = ("the reader re-types gate.py's `; guardrail_shrink: ` phrase instead of "
               "importing `gate._shrink_note`")


def _ledger(state_dir: Path, rows, name: str = "promotions.jsonl"):
    """Write a ledger — or, for a `.gz` name, one month's gzip archive of it."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / name
    lines = "".join(json.dumps(r) + "\n" for r in rows)
    if name.endswith(".gz"):
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            fh.write(lines)
    else:
        path.write_text(lines, encoding="utf-8")
    return path


def _clean_state(state: Path) -> Path:
    """A readable corpus with nothing in it: two clean rounds and a ledger."""
    _round(state, "SM_CLEAN_A", shrink="absent")
    _round(state, "SM_CLEAN_B", shrink="empty")
    _ledger(state, [_gate_row("SM_CLEAN_A"), _gate_row("SM_CLEAN_B")])
    return state


# ── clause 1: a corpus with no finding reports 0, with its denominator ─────

def test_a_clean_corpus_reports_zero(gsw, tmp_path):
    """Clause 1. Both shapes of "nothing recorded" are in the fixture: the key absent
    (`_shrink()` returned `{}`) and the key present-but-empty."""
    row = gsw.measure(state_dir=_clean_state(tmp_path / "state"))
    assert row["corpus_read"] is True, row["unknown_reason"]
    assert row["count"] == 0
    assert row["verdict"] == "clean"
    # The denominator travels with the zero, or the zero is unqualified.
    assert row["round_dirs"] == 2
    assert row["gate_json_read"] == 2
    assert row["ledger_lines"] == 2
    assert row["rounds_with_findings"] == 0
    assert row["named"] == []


def test_the_zero_says_what_it_is_zero_over(gsw, tmp_path):
    """A bare `0` is the sentence that closes a report; this one cannot be printed
    without the number of gate.json and ledger lines behind it."""
    row = gsw.measure(state_dir=_clean_state(tmp_path / "state"))
    line = gsw.render(row)
    assert "guardrail_shrink finding: 0 over 2 gate.json read" in line
    assert "2 ledger lines" in line
    assert "arms nothing" in line


def test_a_round_that_never_gated_is_not_counted_as_clean(gsw, tmp_path):
    """A round dir with no `gate.json` is a round whose ladder never ran. Counting it
    as a clean round is how an unread corpus becomes a healthy one."""
    state = _clean_state(tmp_path / "state")
    (state / "rounds" / "SM_NEVER_GATED").mkdir(parents=True)
    row = gsw.measure(state_dir=state)
    assert row["count"] == 0
    assert row["round_dirs"] == 3
    assert row["round_dirs_without_gate_json"] == 1
    assert "with no gate.json" in gsw.render(row)


# ── clause 2: a seeded corpus reports 2 and names both rounds verbatim ─────

def test_two_seeded_rounds_report_two_and_name_both_with_the_first_finding_verbatim(
        gsw, tmp_path):
    """Clause 2. Both round ids are named and the first finding is the exact text
    `gate.json` recorded, so a reader can open THAT round's diff instead of taking a
    count on trust."""
    state = tmp_path / "state"
    _round(state, "SM_SEED_A", shrink=FINDING_A)
    _round(state, "SM_SEED_B", shrink=FINDING_B)
    _ledger(state, [_gate_row("SM_SEED_A"), _gate_row("SM_SEED_B")])
    row = gsw.measure(state_dir=state)
    assert row["count"] == 2, row
    assert row["verdict"] == "findings"
    assert sorted(row["round_ids_named"]) == ["SM_SEED_A", "SM_SEED_B"]
    named = {one["round_id"]: one for one in row["named"]}
    assert named["SM_SEED_A"]["first_finding"] == FINDING_A
    assert named["SM_SEED_B"]["first_finding"] == FINDING_B
    assert named["SM_SEED_A"]["rungs"] == ["preflight"]
    assert named["SM_SEED_A"]["finding_count"] == 1
    # Both legs saw it; gate.json wins the verbatim text because it is unclipped.
    assert "gate.json" in named["SM_SEED_A"]["source"]
    rendered = gsw.render(row)
    assert FINDING_A in rendered and FINDING_B in rendered
    assert "open each round's diff" in rendered


def test_a_finding_reaches_the_count_from_a_non_preflight_rung_too(gsw, tmp_path):
    """The reader scans every rung, not only rung 0: a finding recorded anywhere in the
    ladder is a reduction, and a reader hard-coded to `rungs[0]` breaks the day the rung
    moves (#463 is what that mistake costs)."""
    state = tmp_path / "state"
    _round(state, "SM_LATE_FINDING", shrink=FINDING_A, rung_name="static")
    _ledger(state, [_gate_row("SM_LATE_FINDING")])
    row = gsw.measure(state_dir=state)
    assert row["count"] == 1
    assert row["named"][0]["rungs"] == ["static"]


def test_every_archive_month_is_read_not_one_hard_coded_month(gsw, tmp_path):
    """The glob, not a constant month: findings in two different archived months are both
    counted. A reader that named one month — or only the live file — silently redefines
    its own population, which is how 88,627 of this corpus's 108,787 ledger rows would
    stop existing."""
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    _ledger(state, [_gate_row("SM_QUIET")])
    _ledger(state, [_gate_row("SM_SEP",
                              detail=f"3 file(s) in scope; guardrail_shrink: {FINDING_A}")],
            name="promotions-archive-202609.jsonl.gz")
    _ledger(state, [_gate_row("SM_NOV",
                              detail=f"3 file(s) in scope; guardrail_shrink: {FINDING_B}")],
            name="promotions-archive-202611.jsonl.gz")
    row = gsw.measure(state_dir=state)
    assert row["count"] == 2, row
    assert sorted(row["round_ids_named"]) == ["SM_NOV", "SM_SEP"]
    assert len(row["ledger_files"]) == 3
    assert row["ledger_lines_from_archive"] == 2
    assert row["rounds_known_only_from_the_ledger"] == 2


# ── clause 3: archive-only or unreadable is never a bare 0 ────────────────

def test_a_finding_recorded_only_in_an_archived_month_is_read_not_reported_as_zero(
        gsw, tmp_path):
    """Clause 3, first arm. The round's `gate.json` went with the worktree and the
    phrase survives ONLY in `promotions-archive-202611.jsonl.gz`. A reader over the live
    ledger reports 0 here; this one reports 1, names the round, and carries the ledger's
    copy of the finding with the clip caveat on it."""
    state = tmp_path / "state"
    _round(state, "SM_QUIET_ROUND", shrink="empty")
    _ledger(state, [_gate_row("SM_QUIET_ROUND")], name="promotions.jsonl")
    _ledger(state, [_gate_row("SM_GONE_WORKTREE",
                              detail=f"3 file(s) in scope; guardrail_shrink: {FINDING_A}")],
            name="promotions-archive-202611.jsonl.gz")
    row = gsw.measure(state_dir=state)
    assert row["count"] == 1, "an archived finding must not read as a clean 0"
    assert row["round_ids_named"] == ["SM_GONE_WORKTREE"]
    assert row["named"][0]["first_finding"] == FINDING_A
    assert row["named"][0]["source"] == "archive"
    assert row["rounds_known_only_from_the_ledger"] == 1
    assert row["ledger_lines_from_archive"] == 1
    assert "may be clipped" in gsw.render(row)


@pytest.mark.parametrize("which", ["no_rounds_dir", "no_ledger_at_all"])
def test_an_unreadable_corpus_reports_unknown_and_never_a_bare_zero(gsw, tmp_path,
                                                                    which):
    """Clause 3, second arm. A corpus that cannot be read publishes `unknown` with
    `count: null`. A `0` here is the fabricated clean bill the item exists to prevent,
    so the render is asserted too: the string `finding: 0` must not appear in it."""
    state = tmp_path / "state"
    if which == "no_rounds_dir":
        _ledger(state, [_gate_row("SM_ANY")])       # a ledger, but no rounds/ dir
    else:
        _round(state, "SM_ANY", shrink="empty")     # rounds, but no ledger file at all
    row = gsw.measure(state_dir=state)
    assert row["corpus_read"] is False
    assert row["count"] is None
    assert row["verdict"] == "unknown"
    assert row["unknown_reason"]
    rendered = gsw.render(row)
    assert "unknown" in rendered
    assert "finding: 0" not in rendered
    # `null` in the JSON, not 0: that is the form a later job parses.
    assert json.loads(json.dumps(row))["count"] is None


def test_a_gate_json_that_will_not_parse_makes_the_verdict_unknown(gsw, tmp_path):
    """An unparseable `gate.json` is a hole, not a clean round: fail-closed to
    `unknown` even though every other file read fine."""
    state = _clean_state(tmp_path / "state")
    (state / "rounds" / "SM_CLEAN_A" / "gate.json").write_text(
        '{"round_id": "SM_CLEAN_A", "rungs": [', encoding="utf-8")
    row = gsw.measure(state_dir=state)
    assert row["gate_json_unreadable"] == 1
    assert row["count"] is None
    assert row["verdict"] == "unknown"
    assert "could not be parsed" in row["unknown_reason"]


def test_a_marker_row_with_no_round_id_is_counted_and_never_a_clean_zero(gsw, tmp_path):
    """A finding the ledger proves but nothing attributes cannot become a round, and it
    must not be dropped either: the verdict goes unknown, so no reader can file this
    corpus as clean on the strength of a count that excluded it."""
    state = _clean_state(tmp_path / "state")
    with (state / "promotions.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": 1796700001.0, "event": "gate", "rung": "preflight",
                             "ok": True,
                             "detail": f"guardrail_shrink: {FINDING_A}"}) + "\n")
    row = gsw.measure(state_dir=state)
    assert row["ledger_rows_without_round_id"] == 1
    assert row["count"] is None
    assert row["verdict"] == "unknown"
    assert "name no round_id" in row["unknown_reason"]


def test_noise_naming_the_test_file_is_not_counted_as_a_finding(gsw, tmp_path):
    """The live corpus's 12 bare `guardrail_shrink` mentions are pyright prose and a
    review refusal, all naming `tests/test_automod_guardrail_shrink.py`, and none is a
    reduction. They must not inflate the count — an alarm that fires on its own test
    file is an alarm that gets muted."""
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    _ledger(state, [
        {"ts": 1796700000.0, "event": "gate", "round_id": "SM_BUILT_THE_MECHANISM",
         "rung": "pyright", "ok": False,
         'detail': 'reportArgumentType: data.get("guardrail_shrink") is not a valid '
                   "type — tests/test_automod_guardrail_shrink.py"},
        {"ts": 1796700001.0, "event": "gate", "round_id": "SM_BUILT_THE_MECHANISM",
         "rung": "review", "ok": False,
         "detail": "clause not pinned: test_report_only_records_the_finding in "
                   "tests/test_automod_guardrail_shrink.py"},
        _gate_row("SM_QUIET"),
    ])
    row = gsw.measure(state_dir=state)
    assert row["count"] == 0
    assert row["verdict"] == "clean"
    assert row["ledger_marker_rows"] == 0
    assert row["ledger_lines"] == 3


def test_a_marker_in_a_json_value_position_is_not_a_finding(gsw, tmp_path):
    """A detail that quotes the bucket as a value (`guardrail_shrink: []`) is prose
    about the mechanism, not a recorded reduction — and it is exactly what a report-only
    round's own review note looks like."""
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    _ledger(state, [_gate_row("SM_QUIET",
                              detail="the note reads guardrail_shrink: [] here")])
    row = gsw.measure(state_dir=state)
    assert row["count"] == 0
    assert row["ledger_marker_rows"] == 0


# ── #5128 clause 1: prose quoting the phrase is not a finding ──────────────

def test_prose_rows_that_quote_the_phrase_do_not_raise_the_count(gsw, tmp_path):
    """#5128 clause 1, and the live false positive this item exists for.

    Two rows carry the marker and neither is a finding: an `event: review` row's
    `findings` field and an `event: backlog_implement` row's `response_tail`, each
    naming a round, each quoting the reviewer's advisory about this reader's own
    re-typed marker. Before #5128 the reader published `count: 1` here, naming
    `SM_20261208_020123` at `finding_count: 0` with an EMPTY `first_finding`, while that
    round's own `gate.json` recorded `buckets.guardrail_shrink: []` — it named as dirty
    the round its own record proves clean, off text describing the marker.
    """
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    _ledger(state, [
        _gate_row("SM_QUIET"),
        _review_row("SM_20261208_020123", findings=PROSE_QUOTE),
        _implement_row("SM_20261208_020123", tail=PROSE_QUOTE),
    ])
    row = gsw.measure(state_dir=state)
    assert row["corpus_read"] is True, row["unknown_reason"]
    assert row["count"] == 0, row["named"]
    assert row["verdict"] == "clean"
    assert row["rounds_known_only_from_the_ledger"] == 0
    assert row["round_ids_named"] == []
    # Declining is not hiding: both prose rows are still published as seen.
    assert row["ledger_marker_rows"] == 2
    assert row["ledger_marker_rows_outside_the_note_rung"] == 2
    rendered = gsw.render(row)
    assert "2 marker row(s), 2 of them outside the preflight gate rung" in rendered


def test_a_prose_row_naming_no_round_does_not_make_the_corpus_unknown(gsw, tmp_path):
    """A prose row is declined BEFORE the round-id test, so triage prose about this debt
    that names no round cannot flip the verdict to `unknown`. Measured 2026-12-12: the
    third live marker row was an `event: backlog_triage` row's `acceptance_clauses`
    field with no `round_id`, and the reader answered `unknown` over 3,305 clean
    `gate.json` — an instrument that reports `unknown` whenever anyone discusses it
    cannot answer the arming question #4978 reserves it for."""
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    _ledger(state, [
        _gate_row("SM_QUIET"),
        {"ts": 1796700003.0, "created_at": "2026-12-12T09:00:00Z",
         "event": "backlog_triage", "item_id": 5128, "verdict": "confirmed",
         "acceptance_clauses": ["the marker inside a GATE row's rung detail carries "
                                "'; guardrail_shrink: <finding>'"]},
    ])
    row = gsw.measure(state_dir=state)
    assert row["ledger_rows_without_round_id"] == 0
    assert row["corpus_read"] is True, row["unknown_reason"]
    assert row["count"] == 0
    assert row["verdict"] == "clean"


# ── #5128 clause 2: `event: gate` is not one class of text ─────────────────

def test_gate_rows_from_rungs_that_write_no_note_do_not_raise_the_count(gsw, tmp_path):
    """#5128 clause 2, seeded over the clause-1 corpus.

    `event: "gate"` covers nine rungs' worth of different text: over the live ledger the
    rung distribution is preflight 666, vet/code_rules/recovery/static 655 each,
    tests/pyright/prose_consumers 642 each, plus review — and a `rung: review` gate
    row's `detail` is the reviewer's prose verbatim. Only rung 0 appends `_shrink_note`,
    so an event-only filter would still let reviewer prose and pyright output count.
    """
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    _ledger(state, [
        _gate_row("SM_QUIET"),
        _review_row("SM_20261208_020123", findings=PROSE_QUOTE),
        _implement_row("SM_20261208_020123", tail=PROSE_QUOTE),
        _gate_row("SM_REVIEW_PROSE", rung="review", ts=1796700004.0,
                  detail="review sent it back (2/2; abort and report) — the reader "
                         "re-types `; guardrail_shrink: ` instead of importing "
                         "`gate._shrink_note`"),
        _gate_row("SM_PYRIGHT_QUOTE", rung="pyright", ts=1796700005.0,
                  detail=f"reportArgumentType: the note reads like "
                         f"guardrail_shrink: {FINDING_A} but no bucket was filled"),
    ])
    row = gsw.measure(state_dir=state)
    assert row["count"] == 0, row["named"]
    assert row["verdict"] == "clean"
    assert row["rounds_known_only_from_the_ledger"] == 0
    assert row["ledger_marker_rows"] == 4
    assert row["ledger_marker_rows_outside_the_note_rung"] == 4


# ── #5128 clause 3: the note the gate writes still counts, worktree or not ─

def test_the_preflight_note_still_counts_with_no_gate_json_behind_it(gsw, tmp_path):
    """#5128 clause 3, and the hole the filter must not open.

    One `event: gate`, `rung: preflight` row whose detail carries the note, and NO
    `gate.json` for that round — the record went with the deleted worktree, which is the
    only reason the ledger leg exists. Narrowing to the rung must keep this counting,
    with the finding verbatim. Note what this node does NOT do: it does not consult
    `gate.json` to decide. Reconciling the ledger leg against a file that is deleted with
    the worktree would make one round's status depend on whether cleanup had run yet."""
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    _ledger(state, [
        _gate_row("SM_QUIET"),
        _gate_row("SM_WORKTREE_GONE", ts=1796700006.0,
                  detail=f"3 file(s) in scope; guardrail_shrink: {FINDING_A}"),
    ])
    row = gsw.measure(state_dir=state)
    assert row["count"] == 1, row
    assert row["verdict"] == "findings"
    assert row["round_ids_named"] == ["SM_WORKTREE_GONE"]
    assert row["named"][0]["first_finding"] == FINDING_A
    assert row["named"][0]["source"] == "ledger"
    assert row["rounds_known_only_from_the_ledger"] == 1
    assert row["ledger_marker_rows"] == 1
    assert row["ledger_marker_rows_outside_the_note_rung"] == 0


def test_an_unreadable_marker_row_still_fails_the_corpus_closed(gsw, tmp_path):
    """The rung filter may not become a way to drop what it cannot parse. A line the raw
    marker matched whose JSON will not decode (a truncated final write) stays a hole in
    the corpus → `unknown`, exactly as #4978 left it, and is never declined as prose."""
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    _ledger(state, [_gate_row("SM_QUIET")])
    with (state / "promotions.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"ts": 1796700007.0, "event": "gate", "rung": "preflight", '
                 f'"round_id": "SM_TRUNC", "detail": "3 file(s) in scope; '
                 f'guardrail_shrink: {FINDING_A}\n')     # no closing brace: truncated
    row = gsw.measure(state_dir=state)
    assert row["ledger_marker_rows"] == 1
    assert row["ledger_rows_without_round_id"] == 1
    assert row["corpus_read"] is False
    assert row["count"] is None
    assert row["verdict"] == "unknown"


# ── #5128 clause 4: the key and the marker come from their writers ────────

def test_the_bucket_key_is_the_registrys_constant(gsw, tmp_path):
    """#5128 clause 4, first arm. The reader's key is `guardrails.FINDING_KEY`, read not
    re-typed, so a reader cannot outlive the key it reads. Importing is a read:
    `scripts/automod/guardrails.py` is in `spec.DENIED_GLOBS` and stays untouched
    (#4048 keeps the arming flip human). Proven end to end, not by source text: a
    `gate.json` written under the imported constant is the round this reader names."""
    from scripts.automod import guardrails as GR

    assert gsw.BUCKET_KEY == GR.FINDING_KEY
    state = tmp_path / "state"
    _round(state, "SM_WRITER_KEY", shrink=FINDING_A,
           rung_name="preflight", detail="3 file(s) in scope")
    _ledger(state, [_gate_row("SM_WRITER_KEY")])
    row = gsw.measure(state_dir=state)
    assert row["count"] == 1, row
    assert row["named"][0]["first_finding"] == FINDING_A


def test_the_ledger_marker_matches_what_the_gate_actually_writes(gsw):
    """#5128 clause 4, second arm. The marker is built from the phrase
    `gate._shrink_note` composes for a real finding — probed here independently with the
    test's own sentinel — so the reader's regex and the writer's note cannot drift apart.
    A re-typed literal is what made this reader describe a corpus it could no longer
    see; here the pattern's own source is the imported phrase."""
    import re as _re

    from scripts.automod import gate as G
    from scripts.automod import guardrails as GR

    sentinel = "\u0000probe-of-our-own\u0000"
    note = G._shrink_note({GR.FINDING_KEY: [sentinel]})
    assert note.startswith("; "), note
    phrase = note.split(sentinel)[0].removeprefix("; ").rstrip()
    assert gsw.SHRINK_NOTE_PHRASE == phrase, (gsw.SHRINK_NOTE_PHRASE, phrase)
    assert gsw.LEDGER_MARKER.pattern.startswith(_re.escape(phrase))

    # And it matches the writer's real output for the verbatim finding, capturing it.
    written = G._shrink_note({GR.FINDING_KEY: [FINDING_A]})
    match = gsw.LEDGER_MARKER.search(written)
    assert match is not None, written
    assert match.group("finding").strip() == FINDING_A


def test_the_counted_rung_is_the_one_that_writes_the_note(gsw):
    """#5128 clause 2's premise, pinned at the source: `_shrink_note` is appended inside
    `rung_preflight` and nowhere else in the ladder, so counting exactly that rung loses
    no finding. If the note ever moves rung, this node goes red before the reader
    silently starts reporting 0."""
    source = (ROOT / "scripts" / "automod" / "gate.py").read_text(encoding="utf-8")
    lines = source.splitlines()
    writers = [n for n, line in enumerate(lines)
               if "_shrink_note(" in line and not line.strip().startswith("def ")
               and not line.strip().startswith("#")]

    def _enclosing_rung(n: int) -> str:
        for earlier in range(n, -1, -1):
            text = lines[earlier].strip()
            if text.startswith("def rung_"):
                return text.split("(")[0][len("def "):]
        return "<module level>"

    assert writers, "gate.py no longer appends the note anywhere — the ledger leg's " \
                    "phrase has no writer, so this reader is counting nothing"
    assert {(_enclosing_rung(n)) for n in writers} == {"rung_preflight"}, \
        [(_enclosing_rung(n), lines[n].strip()[:80]) for n in writers]
    # The rung NAME in the ledger row is the ladder's label for that method.
    assert f'("{gsw.NOTE_RUNG}", self.rung_preflight)' in source
    assert gsw.GATE_EVENT == "gate"


def test_the_ledger_publishes_its_own_clip_hole(gsw, tmp_path):
    """`gate.py` stores `detail[:500]` in the ledger with NO clip note, so a finding
    found in a row stored at that length may be a prefix of the real sentence. The
    reader cannot fix that from the outside, so it counts it — a backstop that reports
    no hole is a backstop nobody can trust."""
    state = tmp_path / "state"
    _round(state, "SM_QUIET", shrink="empty")
    long_detail = ("guardrail_shrink: " + FINDING_A + " " + ("x" * 600))[:500]
    assert len(long_detail) == 500
    _ledger(state, [_gate_row("SM_QUIET"), _gate_row("SM_LONG_DETAIL",
                                                    detail=long_detail)])
    row = gsw.measure(state_dir=state)
    assert row["ledger_marker_rows"] == 1
    assert row["ledger_rows_at_the_500_char_detail_clip"] == 1
    assert "500" in gsw.render(row)


# ── clause 4/5 adjacency: it publishes, and it arms nothing ───────────────

def test_main_exits_zero_records_one_row_and_forges_no_history(gsw, tmp_path):
    """Publishing is `--record`: exactly one row per invocation, into the report's own
    file, exit 0 even with a finding present (a report, not a guard). The live ledger's
    bytes are asserted unchanged — a reader that appended to `promotions.jsonl` would be
    writing audit history."""
    state = tmp_path / "state"
    _round(state, "SM_SEED_A", shrink=FINDING_A)
    _ledger(state, [_gate_row("SM_SEED_A")])
    ledger_before = (state / "promotions.jsonl").read_bytes()
    assert gsw.main(["--state-dir", str(state), "--record"]) == 0
    lines = (state / gsw.RECORD_NAME).read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    recorded = json.loads(lines[0])
    assert recorded["count"] == 1
    assert recorded["verdict"] == "findings"
    assert (state / "promotions.jsonl").read_bytes() == ledger_before


def test_the_state_dir_hook_moves_both_legs(gsw, tmp_path):
    """The seam a scheduler uses: `LLOYD_AUTOMOD_STATE` relocates the report, and one
    invocation under it reads THAT dir's rounds and ledger — not the live box's. A reader
    that took `STATE_DIR` from the module for one leg and the argument for the other
    would describe two boxes in one line."""
    state = tmp_path / "moved"
    _round(state, "SM_SEED_B", shrink=FINDING_B)
    _ledger(state, [_gate_row("SM_SEED_B")])
    env = dict(os.environ, LLOYD_AUTOMOD_STATE=str(state))
    proc = subprocess.run([sys.executable, str(SCRIPT), "--json"], capture_output=True,
                          text=True, env=env, cwd=str(ROOT), timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    row = json.loads(proc.stdout)
    assert row["state_dir"] == str(state)
    assert row["count"] == 1
    assert row["named"][0]["round_id"] == "SM_SEED_B"
    assert not (state / gsw.RECORD_NAME).exists(), "a plain report run writes nothing"


def test_the_reader_never_arms_the_refusal_it_watches(gsw, tmp_path):
    """Clauses 4 and 5, from the reader's side. Running it over a corpus that DOES carry
    a finding leaves the shipped mode `report_only`, leaves `blocks()` False, and leaves
    the judge's own answer `in scope` with the finding recorded — the reader observes the
    measurement and adds no refusal of its own."""
    from scripts.automod import guardrails as G
    from scripts.automod import spec

    assert G.GUARDRAIL_MODE == "report_only"
    state = tmp_path / "state"
    _round(state, "SM_SEED_A", shrink=FINDING_A)
    _ledger(state, [_gate_row("SM_SEED_A")])
    assert gsw.measure(state_dir=state)["count"] == 1
    assert G.GUARDRAIL_MODE == "report_only"
    assert G.blocks([FINDING_A]) is False
    assert G.blocks([]) is False

    policy = "app/harness/policy.py"
    live = (ROOT / policy).read_text(encoding="utf-8")
    after = live.replace('    "email_send", "email_reply", "email_forward",\n', "", 1)
    assert after != live, "the seed line moved; this node would pass by doing nothing"

    def contents(path: str):
        if path == policy:
            return live, after
        text = (ROOT / path).read_text(encoding="utf-8")
        return text, text

    ok, reason, buckets = spec.check_scope([policy], contents=contents)
    assert ok is True and reason == "in scope"
    assert buckets[G.FINDING_KEY] == [FINDING_A]
