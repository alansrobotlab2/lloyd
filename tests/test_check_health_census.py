"""The per-check health census (#3418): `scripts/maintenance/check_health_census.py`.

The gate and the eval tree together are ~90 checks, and until this module nothing in the tree
could answer, for any one of them, how often it ran, how often it actually failed, when it last
failed and what it cost. The measurements this item was opened on — `vet` 0 fails of 2,466,
`pyright` 0 of 1,160, against `review` 871 of 2,909 — were computed by hand over the ledger in
triage, which is the same evidence #2378 left in a `--record` flag with no caller.

What is pinned here, clause by clause:

1. `test_the_rung_rows_are_enumerated_from_the_ledgers_own_rung_values` — one row per distinct
   `rung` value on the `event:"gate"` rows the reader actually read, each carrying
   passes/fails over n, `days_since_last_fail`, mean and median seconds, and the window's first
   and last stamps. Invented rung names prove enumeration is data-driven, not a constant.
2. `test_a_rung_present_only_in_an_archive_is_counted_from_the_archive` — the population is the
   live `promotions.jsonl` UNION every `promotions-archive-YYYYMM.jsonl.gz` beside it, two
   archives deep.
3. `test_the_degenerate_prints_never_execute_never_fail_or_a_zero_second_pass` — `0/0 (never
   executed)`, `below floor (n=…)`, and the zero-second share on every row.
4. `test_every_eval_file_prints_one_class_beside_the_command_that_established_it` — over a
   throwaway git tree: the fixed vocabulary, the command, the standing/one-off boundary rule
   printed before any health figure, and the no-caller list printed when empty.
5. `test_every_never_failed_check_carries_an_injection_verdict_and_the_blinded_control_is_vacuous`
   and `test_record_appends_exactly_one_dated_row_to_the_state_dir_it_was_given`.
6. #3777, the caller half. `test_record_never_journals_to_the_default_when_a_state_dir_was_given`
   — a `--record --state-dir /tmp/x` run writes into `/tmp/x` and nowhere near the default
   journal. `test_the_shipped_command_of_autonomy_task_105_parses_and_exits_zero` and
   `test_autonomy_task_105_names_the_journal_this_module_actually_writes` — the two lines of
   `~/obsidian/autonomy/105-check-health-census-weekly.md` a run is built from must agree with
   THIS module: no flag its parser rejects, and the journal name it is told is the name
   `JOURNAL_NAME` carries.

Hermetic except for #3777's two caller nodes: every ledger row is a fixture, every
classification runs over a throwaway git tree this file builds and deletes, and no node reads or
writes the live automod state dir. Those two nodes read the CONTENTS of one tracked vault file
(the autonomy task whose `command:` invokes this module) and write nothing; like
`tests/test_archived_skill_artifacts.py`, they are structural agreements between a shipped
document and shipped code, so a nightly rewrite of either that breaks the agreement is meant to
redden the tests rung rather than be skipped by it. The one older assertion against the live
filesystem (`test_the_journal_path_sits_beside_landed_outcomes_and_outside_the_checkout`) names a
PATH and never its contents.

The shape of the fixture ledger — a live `promotions.jsonl`, monthly
`promotions-archive-YYYYMM.jsonl.gz` files beside it, and non-gate rows like
`event:"round_aborted"` mixed in — is the live automod state dir's own, restated here rather
than imported from `tests/test_gate_to_land_lag.py`: that file's `_store` helper builds rows for
a JOIN on `round_id` and carries no per-rung population, so borrowing it would import its
fixture shape and not its ledger format.
"""
from __future__ import annotations

import ast
import gzip
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.maintenance import check_health_census as CHC  # noqa: E402
NOW = datetime(2026, 10, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp()


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(days_ago: int, hour: int) -> float:
    """A ledger `ts` (epoch seconds) a whole number of days before NOW at `hour`."""
    return NOW - (days_ago * 86400 + hour * 3600)

#: Every rung the fixture ledger carries, including one invented name. `probe_rung_zzz` exists
#: nowhere in Lloyd's source, so printing it at all is the proof the rung list came from rows.
LEDGER_ROWS = [
    # A zero-fail rung with real seconds: the flag needs a floor, not a verdict.
    *({"event": "gate", "round_id": f"SM_A_{i:02d}", "rung": "vet", "ok": True,
       "ts": _stamp(20, 4), "seconds": 0.5, "data": {}} for i in range(30)),
    # A zero-fail rung whose rows are ALL zero-second: skips, not 554 healthy passes.
    *({"event": "gate", "round_id": f"SM_B_{i:02d}", "rung": "frontend", "ok": True,
       "ts": _stamp(20, 4), "seconds": 0.0, "data": {}} for i in range(25)),
    # A failing rung, so the census is not a wall of greens.
    *({"event": "gate", "round_id": f"SM_C_{i:02d}", "rung": "tests",
       "ok": (i % 3 != 0), "ts": _stamp(10 + i, 6), "seconds": 300.0 + i, "data": {}}
      for i in range(12)),
    # Invented: enumeration must follow the data.
    *({"event": "gate", "round_id": f"SM_D_{i:02d}", "rung": "probe_rung_zzz", "ok": True,
       "ts": _stamp(5, 3), "seconds": 1.0, "data": {}} for i in range(6)),
]

#: Archive-only rungs, in a second monthly file. `venv` is the live case: 0 rows in
#: `promotions.jsonl`, 554 in `promotions-archive-202609.jsonl.gz`, every one `seconds: 0.0`.
ARCHIVE_ROWS = [
    *({"event": "gate", "round_id": f"SM_E_{i:02d}", "rung": "venv", "ok": True,
       "ts": _stamp(50, 2), "seconds": 0.0, "data": {}} for i in range(22)),
    *({"event": "gate", "round_id": f"SM_F_{i:02d}", "rung": "old_rung_yyy", "ok": True,
       "ts": _stamp(80, 2), "seconds": 2.0, "data": {}} for i in range(5)),
]


@pytest.fixture
def census_dir(tmp_path):
    """A state dir holding a swept live ledger and TWO monthly archives.

    Two, not one: clause 2 says "union every archive", and a fixture with a single archive
    cannot tell that from a reader that stopped after the first.
    """
    dirn = tmp_path / "automod-state"
    dirn.mkdir()
    live = dirn / "promotions.jsonl"
    with live.open("w", encoding="utf-8") as fh:
        for row in LEDGER_ROWS:
            fh.write(json.dumps(row) + "\n")
        # A non-gate row carrying none of the fields the census keys on. A reader that
        # filtered on `rung` alone would count it; one that filters on the event will not.
        fh.write(json.dumps({"ts": _stamp(30, 1), "created_at": _utc(_stamp(30, 1)),
                             "event": "round_aborted", "round_id": "SM_Z_00",
                             "reason": "operator"}) + "\n")
    for name, rows in (("promotions-archive-202609.jsonl.gz", ARCHIVE_ROWS),
                       ("promotions-archive-202608.jsonl.gz", [])):
        with gzip.open(dirn / name, "wt", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
    return dirn


def run_census(census_dir, root, vault, baseline_dir, **kw):
    return CHC.build_census(dirn=census_dir, root=root, vault=vault,
                            baseline_dir=baseline_dir, now_ts=NOW, **kw)


def flag_of_row(census, name):
    return row_for(census, name)["flag"]


def lines(census):
    return CHC.render(census, now_ts=NOW)


def row_for(census, name):
    hits = [c for c in census["checks"] if c["name"] == name]
    assert len(hits) == 1, f"{name} printed {len(hits)} times: " \
                           f"{[c['name'] for c in census['checks']]}"
    return hits[0]


# --------------------------------------------------------------------------- clauses 1-3
def test_the_rung_rows_are_enumerated_from_the_ledgers_own_rung_values(census_dir, tmp_path):
    """One row per rung the ledger NAMES, with the figures clause 1 lists and both stamps.

    `probe_rung_zzz` is the load-bearing half: it appears in no source file, in no rung list,
    and in nothing but the fixture rows — so printing it is what proves the census enumerates
    the window's distinct `rung` values instead of iterating a constant someone maintains.
    """
    empty = tmp_path / "empty"
    empty.mkdir()
    census = run_census(census_dir, REPO_ROOT, empty, empty)
    printed = {c["name"] for c in census["checks"]}
    assert {"vet", "frontend", "tests", "probe_rung_zzz"} <= printed, sorted(printed)
    assert "probe_rung_zzz" not in (REPO_ROOT / "scripts/automod/gate.py").read_text(), (
        "the invented rung name stopped being invented, and with it the proof that the rung "
        "list is data-driven rather than a constant")

    out = "\n".join(lines(census))
    for name in ("vet", "frontend", "tests", "probe_rung_zzz", "venv", "old_rung_yyy"):
        assert f"gate_rung {name}:" in out, f"{name} printed no row:\n{out[:400]}"

    # The row's own figures, checked against the fixture arithmetic rather than re-derived
    # from the same code path: 12 `tests` rows, every third one a fail (i%3==0 → 4 fails).
    tests = row_for(census, "tests")
    assert (tests["passes"], tests["fails"], tests["n"]) == (8, 4, 12), tests
    assert tests["class"] == "gate_rung", tests
    assert tests["mean_seconds"] == pytest.approx(305.5)
    assert tests["median_seconds"] == pytest.approx(305.5)
    assert tests["window_stamps"] == (_utc(_stamp(21, 6)), _utc(_stamp(10, 6))), tests
    head = CHC.render_check_row(tests, floor=CHC.FLOORS["gate_rung"], now_ts=NOW)
    assert "8 pass / 4 fail over n=12" in head, head
    assert "mean=305.5s" in head and "median=305.5s" in head, head
    assert "days_since_last_fail=10.25d" in head, head

    # The window the reader actually saw, printed with both stamps.
    assert (f"window {census['window']['first_ts']} .. {census['window']['last_ts']}" in out), out[:600]


def test_a_rung_present_only_in_an_archive_is_counted_from_the_archive(census_dir, tmp_path):
    """`venv` has zero live rows and lives only in a gzip archive: it must print its archived n.

    This is the live box's own trap, measured in triage: 0 rows in `promotions.jsonl` and 554
    in `promotions-archive-202609.jsonl.gz`, and #2758/#2759 each shipped a reader that saw
    only one file and printed an `n=` that was quietly half the population.
    """
    empty = tmp_path / "empty"
    empty.mkdir()
    census = run_census(census_dir, REPO_ROOT, empty, empty)
    venv = row_for(census, "venv")
    assert venv["n"] == 22 and venv["archived_n"] == 22, (
        f"the archive was not read into the denominator: {venv}")
    out = "\n".join(lines(census))
    assert "0/0 (never executed)" not in out.split("gate_rung venv")[1].split("\n")[0], out
    assert census["population"]["archived_rows"] == 27, census["population"]
    assert census["window"]["files"] == ["promotions.jsonl",
                                        "promotions-archive-202608.jsonl.gz",
                                        "promotions-archive-202609.jsonl.gz"], census["window"]
    assert row_for(census, "old_rung_yyy")["n"] == 5, (
        "the SECOND archive went unread: the union is with every file beside the live one, "
        "not with the newest")


def test_the_degenerate_prints_never_execute_never_fail_or_a_zero_second_pass(census_dir,
                                                                              tmp_path):
    """Three lies a census can tell by accident, each pinned in its printed form.

    A dash or a silent omission for a check with no rows reads as "nothing to report" rather
    than "this check has never run here", which is the #2378 `landed_outcomes` finding in
    typographic form. A confident `0 fails` over two runs reads as health. And a rung whose
    rows are all `seconds: 0.0` reads as 554 cheap passes when they are skips — the rung was
    never run and never recorded why, which is exactly what #2758 was opened on.
    """
    empty = tmp_path / "empty"
    empty.mkdir()
    census = run_census(census_dir, REPO_ROOT, empty, empty)
    out = "\n".join(lines(census))

    # (a) no rows at all, for a check that was named.
    ghost = CHC.check_stats("named_nowhere", "gate_rung", [])
    assert "0/0 (never executed)" in CHC.render_check_row(ghost, floor=20, now_ts=NOW)
    assert ghost["flag"] == CHC.NEVER_EXECUTED, ghost

    # (b) zero fails BELOW the floor: no never-failed claim, and the n is printed.
    thin = CHC.check_stats("thin_check", "eval_check",
                           [{"event": "gate", "rung": "thin_check", "ok": True,
                             "ts": _stamp(2, 3), "seconds": 1.0}] * 3)
    assert CHC.flag_of(thin, CHC.FLOORS["eval_check"]) == "below floor (n=3)", thin
    head = CHC.render_check_row(thin, floor=CHC.FLOORS["eval_check"], now_ts=NOW)
    assert "below floor (n=3)" in head and "never_failed" not in head, head

    # (c) zero-second rows surface as a share on EVERY row, and 100% is said so.
    venv = row_for(census, "venv")
    assert (venv["zero_second"], venv["n"], venv["zero_second_share"]) == (22, 22, 1.0), venv
    assert "zero-second=22/22 (100%: rung never ran)" in out, out
    assert "zero-second=0/22" not in out
    assert all("zero-second=" in ln for ln in out.splitlines()
               if ln.lstrip().startswith("gate_rung ")) , (
        "a health row printed without its skip share")
    assert CHC.ADDABLE_FIELDS == ("seconds",), (
        "a field joined this sum without the nesting check that `review.rung_wait_s` (queue "
        "wait, rung ran concurrently) and `review.waited_s` (a retry sleep inside `seconds`) "
        "and `restart_flushed.waited_s` (no round_id) each failed")


def test_the_addable_seconds_sum_is_smaller_than_the_naive_one():
    """The denominator trap, tested rather than commented.

    `ADDABLE_FIELDS` could be widened by anyone who wants a bigger number, and every figure
    the census prints would move with it. What is pinned is the RELATIONSHIP: summing every
    numeric field in the data block is strictly larger than the addable sum, so the smaller
    one is a choice and not an accident.
    """
    rows = [{"event": "gate", "rung": "review", "ok": False, "ts": _stamp(1, 3),
             "seconds": 500.0,
             "data": {"rung_wait_s": 120.0, "waited_s": 60.0, "turns": 9}},
            {"event": "gate", "rung": "review", "ok": True, "ts": _stamp(2, 3),
             "seconds": 400.0, "data": {"rung_wait_s": 30.0}}]
    addable = sum(CHC.addable_seconds(r) for r in rows)
    naive = sum(CHC.naive_seconds(r) for r in rows)
    assert addable == 900.0, addable
    assert naive > addable, f"the naive sum ({naive}) must exceed the addable one ({addable})"


# --------------------------------------------------------------------------- clause 4
@pytest.fixture
def eval_tree(tmp_path):
    """A throwaway git tree with four `eval/*.py` files, one per classification path.

    A real `git init` + `git add`, because the classifier's evidence is `git grep` and a
    fixture that faked the grep would also fake the orphans.
    """
    root = tmp_path / "repo"
    (root / "eval").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "agent-services" / "bin").mkdir(parents=True)
    src = {
        "eval/alpha_check.py": "print('alpha')\n",
        "eval/beta_check.py": "print('beta')\n",
        "eval/gamma_probe.py": "print('gamma')\n",
        "eval/lonely_thing.py": "print('lonely')\n",
    }
    for rel, text in src.items():
        (root / rel).write_text(text, encoding="utf-8")
    # alpha: asserted on by a test node that imports it -> test, standing.
    (root / "tests/test_alpha.py").write_text(
        "from eval import alpha_check\n", encoding="utf-8")
    # beta: driven by a shell line -> scheduled job, standing.
    (root / "agent-services/bin/beta-step.sh").write_text(
        "#!/bin/sh\npython eval/beta_check.py --record\n", encoding="utf-8")
    (root / ".gitignore").write_text("", encoding="utf-8")
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"],
                 ["config", "user.name", "fixture"], ["add", "-A"],
                 ["commit", "-q", "-m", "fixture"]):
        subprocess.run(["git", *args], cwd=str(root), check=True,
                       capture_output=True, text=True)
    vault = tmp_path / "vault"
    (vault / "autonomy").mkdir(parents=True)
    (vault / "autonomy/105-beta-check-weekly.md").write_text("---\n---\nbody\n",
                                                             encoding="utf-8")
    baselines = tmp_path / "baselines"
    baselines.mkdir()
    (baselines / "gamma_probe-20260101-000000.json").write_text("{}", encoding="utf-8")
    return root, vault, baselines


def test_every_eval_file_prints_one_class_beside_the_command_that_established_it(eval_tree):
    """Vocabulary, evidence, the boundary rule BEFORE any figure, and an orphan list that
    prints even when empty.

    The item's own scope hazard is the thing pinned here: the eval tree is ~72 top-level
    scripts and some are one-off measurement scripts, so a file classified `no caller found`
    has to arrive with the search that established it. An evidence string that cannot be
    copied into a terminal and re-run is not evidence.
    """
    root, vault, baselines = eval_tree
    census = run_census(root / "state", root, vault, baselines)
    by_name = {e["file"]: e for e in census["eval_files"]}
    assert {"eval/alpha_check.py", "eval/beta_check.py", "eval/gamma_probe.py",
            "eval/lonely_thing.py"} <= set(by_name), sorted(by_name)
    assert by_name["eval/alpha_check.py"]["class"] == "test", by_name["eval/alpha_check.py"]
    assert by_name["eval/beta_check.py"]["class"] == "scheduled job", by_name["eval/beta_check.py"]
    assert by_name["eval/gamma_probe.py"]["class"] == "nightly", by_name["eval/gamma_probe.py"]
    assert by_name["eval/lonely_thing.py"]["class"] == "no caller found", \
        by_name["eval/lonely_thing.py"]
    assert set(CHC.CALLER_CLASSES) == {"gate rung", "scheduled job", "nightly", "test",
                                       "no caller found"}, CHC.CALLER_CLASSES
    for c in by_name.values():
        assert c["class"] in CHC.CALLER_CLASSES, c
        assert isinstance(c["standing"], bool), c
        assert any("git grep" in e or "ls " in e for e in c["evidence"]), c

    out = lines(census)
    body = "\n".join(out)
    # The boundary is printed as a rule, and printed BEFORE the first health figure.
    rule_at = next(i for i, ln in enumerate(out) if ln.startswith("standing boundary:"))
    first_row = next(i for i, ln in enumerate(out) if ln.startswith("eval tree:"))
    assert rule_at < first_row, "the standing/one-off boundary came after a health figure"
    assert "STANDING CHECK" in out[rule_at] and "ONE-OFF PROBE" in out[rule_at], out[rule_at]
    assert "no caller found: 1 file(s): eval/lonely_thing.py" in body, body[body.find("no caller"):]
    assert any("zero rows in the window" in ln for ln in out), (
        "a classified file printed with no row of its own — classification and health figure "
        "went missing together")

    # An empty orphan list still prints: silence and "no orphans" are different claims.
    (root / "eval/lonely_thing.py").write_text("print('now called')\n", encoding="utf-8")
    (root / "tests/test_lonely.py").write_text("from eval import lonely_thing\n",
                                               encoding="utf-8")
    for args in (["add", "-A"], ["commit", "-q", "-m", "a caller appeared"]):
        subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True,
                       text=True)
    out2 = "\n".join(lines(run_census(root / "state", root, vault, baselines)))
    assert "no caller found: 0 file(s) (list empty, printed anyway)" in out2, out2[-400:]


def test_a_file_named_only_inside_eval_is_not_a_caller(eval_tree):
    """An eval script importing another is a cross-reference, not a cadence — and the report
    says that out loud instead of printing `-> nothing` about a search that matched.

    The first version of `_grep_found` dropped `eval/` hits and then printed `nothing`, so the
    evidence line was false whenever the only hits were inside eval/. The claim was the bug.
    """
    root, vault, baselines = eval_tree
    (root / "eval/alpha_check.py").write_text("import eval.lonely_thing\n", encoding="utf-8")
    for args in (["add", "-A"], ["commit", "-q", "-m", "a cross-reference"]):
        subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True,
                       text=True)
    census = run_census(root / "state", root, vault, baselines)
    lonely = [e for e in census["eval_files"] if e["file"].endswith("lonely_thing.py")][0]
    assert lonely["class"] == "no caller found", lonely
    assert any("only inside eval/" in e for e in lonely["evidence"]), lonely["evidence"]


# --------------------------------------------------------------------------- clause 5
def test_every_never_failed_check_carries_an_injection_verdict(eval_tree, census_dir):
    """A green row with no injection recorded is an acceptance failure, so the census makes
    the pairing structural: `required: True` for every check it flags `never_failed`.

    `frontend` in the fixture is the interesting case — zero fails, 25 rows, and every row
    `seconds: 0.0`. It gets the flag AND a verdict, because a rung that records zero seconds
    and zero fails is precisely the shape that must not go unprobed.
    """
    root, vault, baselines = eval_tree
    inj = [CHC.Injection(name="vet", fault="injected fault A", probe=lambda: True, blind=False),
           CHC.Injection(name="frontend", fault="injected fault B", probe=lambda: False,
                         blind=False),
           CHC.Injection(name="probe_rung_zzz", fault="injected fault C",
                         probe=lambda: True, blind=False)]
    census = CHC.build_census(dirn=census_dir, root=root, vault=vault,
                              baseline_dir=baselines, now_ts=NOW, injections=inj)
    flaggable = {c["name"] for c in census["checks"] if c["flag"] == "never_failed"}
    # `vet` (30 rows) and `frontend` (25) clear the 20-row gate-rung floor; `venv` does too at
    # 22, and MUST — a rung whose every archived row is `seconds: 0.0` and whose every row is a
    # pass is the exact shape that must not go unprobed, which is what #2758 was opened on.
    # `probe_rung_zzz` is the opposite case and is asserted below: 6 rows is under the floor, so
    # the census refuses the never-failed claim instead of printing "0 fails in 6".
    assert {"vet", "frontend", "venv"} == flaggable, sorted(flaggable)
    assert row_for(census, "probe_rung_zzz")["flag"] == "below floor", census["checks"]
    required = {v["check"] for v in census["injections"] if v["required"]}
    assert required == flaggable, (
        f"flagged {sorted(flaggable)} but carried verdicts for {sorted(required)}")
    verdicts = {v["check"]: v["verdict"] for v in census["injections"]}
    assert verdicts["vet"] == "alive (injected fault A caught)", verdicts
    assert verdicts["frontend"].startswith("vacuous (injected fault B not caught)"), verdicts
    out = "\n".join(lines(census))
    assert "VACUOUS" in out and "alive (injected fault A caught)" in out, out
    # A never-failed check the harness did NOT probe is a hole, and the census prints it.
    census2 = CHC.build_census(dirn=census_dir, root=root, vault=vault,
                               baseline_dir=baselines, now_ts=NOW, injections=[])
    assert "not injectable (no probe registered)" in "\n".join(lines(census2))


def test_the_blinded_control_check_comes_out_vacuous(census_dir, tmp_path):
    """The meta-check, and the reason the other verdicts mean anything.

    `flag_of` is handed stats built from rows stripped of everything but a name: it cannot
    tell a check that failed from one that never did, and it reports `never_failed` anyway.
    That is `vacuous`, and it must be REPORTED as vacuous. A harness whose probes could not
    distinguish "the fault was caught" from "the probe was never told" would print `alive` for
    all fifteen rungs and read as a clean bill of health — which is the failure this whole
    item exists to catch, one level up.
    """
    assert CHC._inject_blinded_rung_reader() is False, (
        "the blinded control came out non-vacuous, so the flag no longer depends on the rows")
    stripped = {"n": 30, "fails": 0}
    assert stripped["fails"] == 0 and stripped["n"] == 30, stripped
    assert CHC.flag_of(stripped, CHC.FLOORS["gate_rung"]).startswith("never_failed"), stripped

    # And the harness REPORTS it as vacuous: a probe that correctly finds itself blind but is
    # printed as `alive`, or dropped from the row set, is the same failure one level up.
    def _control(census):
        return [v for v in census["injections"] if v["check"] == "BLINDED-CONTROL"]

    with_control = run_census(census_dir, REPO_ROOT, tmp_path, tmp_path)
    hits = _control(with_control)
    assert len(hits) == 1, f"the control printed {len(hits)} times: {census_injections(with_control)}"
    assert hits[0]["blind"] is True and hits[0]["verdict"].startswith("vacuous"), hits[0]
    assert hits[0]["required"] is True and hits[0]["tried"] is True, hits[0]
    body = "\n".join(lines(with_control))
    assert "injection control BLINDED-CONTROL: vacuous" in body, body[:600]
    # The default registry's real probes all catch their faults on this box, so the only
    # VACUOUS line the live report can carry is the control's — and the summary says so rather
    # than listing the control as if it were a rung.
    assert "VACUOUS checks (fault seeded, check did not catch it): no vacuous check found" in body
    # No probe registered at all: no control line invented, and the flagged checks show the hole.
    without = CHC.build_census(dirn=census_dir, root=REPO_ROOT, vault=tmp_path,
                               baseline_dir=tmp_path, now_ts=NOW, injections=[])
    assert _control(without) == [], "a control verdict was reported for a probe that never ran"


def census_injections(census):
    return sorted(v["check"] for v in census["injections"])


def test_the_shipped_rung_probes_really_catch_their_faults():
    """The two real injections call PRODUCTION detectors, so both are checkable here.

    `code_rules.naive_now_in_artifact_name` must fire on a no-arg `datetime.now()` inside a
    `Path(...)` AND stay silent on the same expression with `timezone.utc` — a probe that only
    demanded the first half would pass on a rule that flags every `Path` call whatsoever.
    The `static` rung is proven against a file that does not compile, not a file with a style
    complaint.
    """
    from scripts.automod import code_rules as CR
    assert CHC._inject_code_rules_naive_now() is True
    assert len(CR.naive_now_in_artifact_name(CHC._ctx(CHC.NAIVE_NOW_BENIGN))) == 0
    assert CHC._inject_static_does_not_compile() is True


def test_record_appends_exactly_one_dated_row_to_the_state_dir_it_was_given(
        eval_tree, census_dir, capsys):
    """One row, in the directory the run was pointed at, carrying every printed figure.

    The journal's existence is the acceptance clause: #3418 names "a verdict that is only
    printed" as a standing failure mode, and #2378 shipped a `--record` flag with no caller so
    its own journal never existed. The assertion here is that the printed lines and the stored
    row are the SAME numbers, because a journal that drifts from the print is a second
    instrument nobody reads.

    Where the row lands is #3777's half: it goes into `census_dir`, the same directory the
    ledger it just summarised was read from. It used to land wherever the default resolution
    pointed, which is what `test_record_never_journals_to_the_default_when_a_state_dir_was_given`
    pins as forbidden.
    """
    root, vault, baselines = eval_tree
    journal = census_dir / CHC.JOURNAL_NAME
    rc = CHC.main(["--record", "--state-dir", str(census_dir), "--repo-root", str(root),
                   "--vault", str(vault), "--baselines", str(baselines)])
    assert rc == 0, rc
    printed = capsys.readouterr().out.splitlines()
    assert journal.exists(), (
        f"--record wrote no {CHC.JOURNAL_NAME} inside the --state-dir it was given "
        f"({census_dir}); the report printed and journaled elsewhere")
    rows = [json.loads(ln) for ln in journal.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1, f"--record appended {len(rows)} rows, expected exactly 1"
    row = rows[0]
    assert row["kind"] == "check_health_census" and row["schema"] == 1, sorted(row)
    assert row["generated_at"].endswith("Z"), row["generated_at"]
    # Every journaled check row has a printed twin and the counts match: the census prints BOTH
    # classes (`gate_rung …` and `eval_check …`), so comparing the journal's length against the
    # gate-rung lines alone would compare a 20-item list to a 6-item filter and pass only by
    # leaving the eval arms unjournaled.
    check_lines = [ln for ln in printed
                   if ln.startswith("  gate_rung ") or ln.startswith("  eval_check ")]
    assert len(row["checks"]) == len(check_lines), (len(row["checks"]), len(check_lines))
    for check in row["checks"]:
        line = [ln for ln in check_lines
                if ln.startswith(f"  {check['class']} {check['name']}: ")]
        assert line, (check["name"], "journaled but printed nowhere")
        if check["n"] == 0:
            # Clause 3(a): a check with no rows prints `0/0 (never executed)` and NOT a fake
            # "0 pass / 0 fail", which would read as two runs that went fine.
            assert CHC.NEVER_EXECUTED in line[0], (check["name"], line)
            continue
        assert (f"{check['passes']} pass / {check['fails']} fail over n={check['n']}"
                in line[0]), (check, line)
    for key in ("window", "floors", "addable_fields", "injections", "counts", "files",
                "ledger"):
        assert key in row, f"{key} is printed but not journaled"
    assert row["addable_fields"] == list(CHC.ADDABLE_FIELDS)
    assert row["floors"] == CHC.FLOORS


def test_the_journal_path_sits_beside_landed_outcomes_and_outside_the_checkout():
    """The path is the clause. #1667's ruling is that runtime data in the tree makes the
    guardian alert hourly, so the journal must sit beside `landed_outcomes.jsonl`."""
    from scripts.automod import landed_outcomes as LO
    assert CHC.census_path().parent == LO.landed_outcomes_path().parent, (
        f"{CHC.census_path()} is not beside {LO.landed_outcomes_path()}")
    assert CHC.census_path().name == "check_health_census.jsonl"
    assert not str(CHC.census_path()).startswith(str(REPO_ROOT)), (
        "the journal resolves inside the checkout, where the guardian alerts on runtime data")


def test_record_never_journals_to_the_default_when_a_state_dir_was_given(
        eval_tree, census_dir, tmp_path, monkeypatch):
    """#3777 clause 5: `--record --state-dir /tmp/x` writes into `/tmp/x` and nowhere else.

    The bug is the one this census exists to catch in other checks, aimed at itself. `main`
    resolved `--state-dir` for READING the ledger and then called `record(census)` with
    nothing, so the write went to the default resolution — the live journal. Measured on
    2026-11-05 before the fix, twice: the triage run left a newest row on
    `~/.local/state/lloyd-automod/check_health_census.jsonl` whose `window` was the scratch
    fixtures (`first_ts: null`, `population.files: []`) while the scratch directory it was
    given stayed empty, and the same shape reproduces in-suite against a redirected
    `STATE_DIR`, which is what this node does. A reader that takes the LAST row of a journal
    — the shape every other reader in this repo uses — read `never executed` over a ledger
    with thousands of rows, and every `days_since_last_fail` in that row is relative to a
    stamp no run produced.

    The default resolution is reached here for real (no stub of `census_path`): this is the
    node that would go red if the write ever drifts back to it while a state dir is in hand.
    """
    from scripts.automod import state as S

    root, vault, baselines = eval_tree
    default_journal_dir = tmp_path / "default-state"
    default_journal_dir.mkdir()
    monkeypatch.setattr(S, "STATE_DIR", default_journal_dir)
    rc = CHC.main(["--record", "--state-dir", str(census_dir), "--repo-root", str(root),
                   "--vault", str(vault), "--baselines", str(baselines)])
    assert rc == 0, rc
    assert (census_dir / CHC.JOURNAL_NAME).is_file(), (
        f"the row went neither to the --state-dir it was given ({census_dir}) nor, by "
        "design, anywhere else — so where did it go?")
    assert not (default_journal_dir / CHC.JOURNAL_NAME).exists(), (
        f"--record wrote {CHC.JOURNAL_NAME} into the DEFAULT state dir "
        f"({default_journal_dir}) while a --state-dir was in hand: the #3777 leak is back, "
        "and a fixture-windowed row is now newest in a live journal")


#: The autonomy task whose front-matter `command:` is this module's only caller (#3777).
TASK_105 = "autonomy/105-check-health-census-weekly.md"

#: The automod state dir spelled as the tail a description can name without knowing whose
#: home it is in — the three segments `scripts/automod/state.py:45-47` joins onto
#: `Path.home()` for its default. The BASENAME is never spelled here: it is `CHC.JOURNAL_NAME`.
STATE_DIR_TAIL = ".local/state/lloyd-automod"


def _task_105_text() -> str:
    """The live text of autonomy task 105, through the resolver that can move the vault.

    `app.data_root.vault_root()` honours `LLOYD_VAULT_ROOT`, which is how a vault-land probe
    child grades a mirror instead of the live vault (`tests/test_research_doc_claims.py:29-46`
    is the precedent for reading it this way). Absent is a FAILURE, never a skip: a node that
    grades a file it did not read is the vacuous pass this module's own control check exists
    to name.
    """
    from app.data_root import vault_root

    path = vault_root() / TASK_105
    assert path.is_file(), (
        f"{path} cannot be read, so neither the command nor the journal name a run is "
        "built from has been checked — this is an unanswered question, not a clean result")
    return path.read_text(encoding="utf-8")


def _task_105_field(field: str) -> str:
    """One front-matter field of task 105, parsed by the scheduler's own recovery parser."""
    from app.harness.policy import front_matter_map

    fields = front_matter_map(_task_105_text()) or {}
    value = fields.get(field)
    assert value, f"{TASK_105} carries no usable `{field}` front matter"
    return " ".join(str(value).split())


def test_the_shipped_command_of_autonomy_task_105_parses_and_exits_zero(eval_tree,
                                                                        census_dir):
    """#3777 clause 1: the `command:` that dispatches this module has to run.

    It did not. The line shipped as `… scripts.maintenance.check_health_census --days 90
    --record`, and this module's parser has never accepted a `--days` flag — the window is
    `WINDOW_DAYS` and the flag only had to look like it was setting it. Every dispatch of
    the shipped line therefore dies in argparse with `unrecognized arguments: --days 90`,
    exit 2, before reading a single ledger row, and no census of gate rungs can see that
    happening, because the check that died is this task and a task that dies in argparse
    writes no row anywhere. The task is `draft` and has never dispatched, so the two rows
    the live journal held when this node was written both came from a hand-run of the
    module — the newest one carrying the empty `window` of the scratch fixtures it was
    pointed at, which is the damage
    `test_record_never_journals_to_the_default_when_a_state_dir_was_given` forecloses.

    The flag list is taken from the FILE and handed to `main`, so the parser is the thing
    being asked: an unknown flag raises `SystemExit(2)` out of argparse and reddens this node
    rather than being filtered out first. `--json` is added because the clause's own check is
    a read-only one — `--record` would journal a fixture-windowed row, which is exactly what
    the node above exists to keep out of a real journal.
    """
    command = _task_105_field("command")
    assert command.endswith("scripts.maintenance.check_health_census --record"), (
        f"{TASK_105}'s command: is `{command}`, which no longer ends in the runnable form "
        "`…scripts.maintenance.check_health_census --record`")
    flags = command.rsplit("check_health_census", 1)[1].split()
    assert "--days" not in flags, (
        f"{TASK_105}'s command: names `--days`, which this module's parser rejects; the "
        "window is WINDOW_DAYS and needs no flag")
    root, vault, baselines = eval_tree
    rc = CHC.main(flags + ["--state-dir", str(census_dir), "--repo-root", str(root),
                           "--vault", str(vault), "--baselines", str(baselines), "--json"])
    assert rc == 0, f"the shipped flag list exited {rc}, not 0"
    assert not (census_dir / CHC.JOURNAL_NAME).exists(), (
        "--json journalled a row; the flag's contract is print-and-write-nothing")


def test_autonomy_task_105_names_the_journal_this_module_actually_writes():
    """#3777 clause 2: the description a run is built from names a file that exists.

    `description` is one of the two channels `_build_task_prompt` delivers, and until #3777 it
    named the journal with every underscore turned into a hyphen, while `JOURNAL_NAME` and the
    file on disk are `check_health_census.jsonl`. A run reading its own prompt was therefore
    told the name of a journal that has never existed on this box, and sent to look for its
    own output in the wrong place.

    The basename is never hard-coded here: the expected name IS `CHC.JOURNAL_NAME`, so the
    module renaming its journal moves this pin with it, and a description that lags one
    character behind is what reddens the node. The directory half is the tail of the default
    `STATE_DIR`, which a description can spell without knowing whose home it is in.
    """
    text = _task_105_text()
    description = _task_105_field("description")
    assert CHC.JOURNAL_NAME in description, (
        f"the description names no journal this module writes: expected {CHC.JOURNAL_NAME} "
        f"in `{description[:120]}…`")
    assert f"{STATE_DIR_TAIL}/{CHC.JOURNAL_NAME}" in description, (
        f"the description's journal path is not the default state dir plus JOURNAL_NAME "
        f"(`{STATE_DIR_TAIL}/{CHC.JOURNAL_NAME}`)")
    hyphenated = CHC.JOURNAL_NAME.replace("_", "-")
    assert hyphenated not in text, (
        f"{TASK_105} still carries the hyphenated spelling `{hyphenated}` somewhere, which "
        "is the name of no file this module writes")


NEAR_FLAG_NEGATIONS = ("never", "no such", "does not", "used to name", "not a flag",
                       "no flag", "has no", "instead of")

#: The binding wording #3777 struck from the task file's body, kept as the file once had it:
#: `git show 303af3a05^:autonomy/105-check-health-census-weekly.md` in ~/obsidian prints it.
#: Control 2 seeds it verbatim, so that control is a revival rather than an invention, and
#: control 2b asserts its OWN seed contains it nowhere — which is how that control proves the
#: guard is a shape and not this literal. One string, not two: the sentence this item shipped
#: with contained a shorter one (`cadence is `frequency: daily``) as a substring, so listing
#: both would have made control 2b's absence check one test wearing two names.
_BODY_105_HISTORICAL_LITERALS = ("cadence is `frequency: daily`",)

#: The claim, as a shape: some cadence said to BE/READ/SAY/STATE daily. #4097's review found
#: the guard here was three literals — the two above plus one added to match its own seeded
#: control — so it caught that control's sentence and nothing else, which is a guard on one
#: past mistake's phrasing rather than on the mistake: "the cadence this module ships is
#: daily, taken from its field" states the identical falsehood, reproduces none of the three,
#: and passed. So the shape is the sentence instead: `cadence`, then a span that cannot cross
#: a full stop, then a copula, then `daily`. The lookbehinds hold a sentence NEGATING the word
#: ("is not daily", "never daily") out of a match, because the body names the retired daily
#: cadence in order to bury it and a guard that fires on that paragraph is a guard someone
#: switches off — control 2c below is the sentence that keeps the lookbehinds honest.
_BODY_105_DAILY_SHAPE = re.compile(
    r"\bcadence\b[^.\n]{0,60}?\b(?:is|reads|says|states)\b[^.\n]{0,20}?"
    r"(?<!not )(?<!never )\bdaily\b")

_BODY_105_RETIRED_READINGS = ("the slug is the stale name", "field is the schedule")

#: …and the two sentences #4097 clause 4 removed from the SAME paragraph. Split for a different
#: reason than the two constants beside it: the guard below scans the VAULT body, so typing
#: these here would not trip it — what they would trip is #4097's own acceptance check, a
#: `git grep` over `tests/` for the second of them spelled whole, which is how an item that
#: forbids a phrase can be filed against the file that forbids it.
#:
#: These are not #3777's readings and are not reported as such: the field was called the
#: OUTLIER and a person's move was called OWED, and both were false the day the paragraph was
#: last read. Clause 4 asks that the removal stay removed, and the vault is landed through a
#: different route than the code, so nothing but a guard here would notice the paragraph slide
#: back — a grep in an acceptance check runs once, whoever runs it, and not again.
_BODY_105_RETIRED_OUTLIER = (("the field is the ", "outlier"),
                             ("owed as #", "3782"))

#: What #3777's failure message used to say about the field, and what #4097 clause 5 asked be
#: removed from it. Held as a head and a tail for the same reason
#: `tests/test_autonomy_jobs_doc_claims.py` holds its ban-list that way: the node below reads
#: THIS file's own source, so a ban-list that spelled out what it forbids would fail the first
#: assertion it makes. Joined at the comma they are the words to look for; split across a
#: literal boundary they cannot be seen by the scan that hunts them.
_BODY_105_RETIRED_MESSAGE = (("the field it cannot ", "move"),
                             ("known and ", "owed"))


def _assertion_prose(text: str) -> str:
    """This file's source as prose: comment openers and quotes gone, whitespace collapsed.

    `test_no_body_assertion_calls_the_field_something_it_cannot_move` needs to recognise a
    retired phrase revived the way an assert message is actually written — a comment line
    wrapped on to the next, or one string piece joined to another — and neither a raw
    substring test nor the line-based `git grep` #4097's acceptance check runs can see across
    that join, so a revival in the file's own layout would sit there unread by anything. The
    body-side guards above need no such helper: they look for words that appear whole on one
    line of markdown. Quotes are the noise here because they are what stands between the two
    halves of a wrapped message.
    """
    opened = re.sub(r"(?m)^[ \t]*#[ \t]?", " ", text)
    return re.sub(r"\s+", " ", opened.replace('f"', " ").replace('"', " ").replace("'", " "))


def _body_105_cadence_findings(text: str, shipped: str) -> list[str]:
    """What #105's body says wrong about its own cadence. An empty list means correct.

    A function rather than inline asserts because the node below has to run the same three
    guards against seeded revivals, and a control that re-implements the check it is testing
    proves nothing — it would pass on a body the live asserts had simply failed to look at.
    The failure texts live here so the live assert and the controls report the same reason.
    """
    body = text[text.index("## Why this exists"):]
    para = [ln for ln in body.splitlines() if "cadence" in ln.lower()]
    if not para:
        return ["the body never mentions its cadence at all"]
    joined = " ".join(para).lower()
    found: list[str] = []
    if shipped not in joined:
        found.append(
            f"the body never states {shipped!r} as the cadence it ships; what it says "
            f"about cadence is: {joined[:220]!r}")
    # The two claim-checks scan the whole body, not the cadence lines. Filtering by the word
    # "cadence" is right for "is the shipped cadence stated" and wrong for "is this claim
    # present": the argument #3777 struck out was `the field is the schedule and the slug is
    # the stale name`, and that sentence never uses the word cadence — the line that held it
    # (303af3a05^:autonomy/105-check-health-census-weekly.md:62) would have passed a
    # cadence-line filter untouched. Control 3 below is that sentence, and it is what caught
    # this: a guard that cannot see the mistake it was written for is a guard on a word.
    whole = body.lower()
    if _BODY_105_DAILY_SHAPE.search(whole):
        found.append(
            "the body states daily as the shipped cadence again — the claim #3777 removed")
    for retired in _BODY_105_RETIRED_READINGS:
        if retired in whole:
            found.append(
                f"the body revives the retired reading (`{retired}`), which rested on "
                "tests/test_check_health_census_schedule_claims.py — a test that is not on "
                "main — and argues the file out of its own module's cadence")
    for head, tail in _BODY_105_RETIRED_OUTLIER:
        if head + tail in whole:
            found.append(
                f"the body revives {head + tail!r}, the wording #4097 clause 4 removed: the "
                "field is not the outlier when it agrees, and a move a person already made is "
                "not owed — a reader of this file is an autonomy run, and either sentence tells "
                "it the disagreement is still open")
    if "#3782" not in body:
        found.append(
            "the body no longer names #3782, the item that records who moved the "
            "`frequency:` field and when, so a reader of the file cannot tell that the "
            "cadence it reads was settled deliberately rather than left to drift")
    return found


def test_autonomy_task_105s_body_states_the_cadence_the_module_ships():
    """#3777 clause 3, the half the review rung found unpinned: the body's own cadence
    paragraph. The first round retyped it and nothing pinned the result, so the review rung's
    finding was that retyping it back would redden no node — which is the same hole #1102 was
    written for on the cadence cells.

    It asserts three things about the paragraph, all of them about what the body SAYS the
    cadence is: weekly is stated as the shipped cadence; daily is never stated as the shipped
    cadence; and the retired argument — that the field is the schedule and the slug the stale
    name — stays retired. That argument is what this file shipped with, and it is what a
    future editor would restore, so it is named by its own words rather than by a paraphrase.

    Plus the id: the body must still name #3782. #3777 wrote this node when the field still
    read `daily` and the paragraph was overruling it, so the message that fires if the id goes
    missing explained the id as a debt on a field the body had no way to move — a statement
    about the field, not about the body. Neither half of that is true any more: a person moved
    `frequency:` `daily` → `weekly` and #3782 closed on 2026-11-09. So the message is retyped
    to what the id is actually for on this surface — provenance for an agreement that now
    holds, which is why a body that drops it loses its only record of the change being
    deliberate. The requirement itself is unchanged, and so is the rule the task file's
    paragraph keeps: moving `frequency:` is a #724 dispatch-affecting write, so no unattended
    route may move it. What changed is that the message no longer tells the next reader the
    field is stuck, which is the same mis-instruction #4097 was filed against on the code side
    (see `test_no_watch_105_rationale_says_the_field_is_frozen_or_owed`).

    Six controls revive each guard in turn, in the historical wording where one exists, and
    require the finding to name it. Without them the node is three `not in` tests whose
    negative could be satisfied by a body that says nothing about cadence at all. Two of the
    six point at the guard rather than at the body: 2b seeds a daily sentence containing none
    of the wording #3777 struck, which is what proves the guard is a shape and not a literal,
    and 2c seeds the same word DENIED, which is what proves the shape has not swallowed the
    paragraph that exists to keep the retired reading retired. Control 4 is clause 4's: the two
    sentences this item deleted from the paragraph, seeded back one at a time, because that
    paragraph is vault prose and reaches HEAD by a route that runs no test in this repository.
    """
    from scripts.maintenance import check_health_census as CHC

    text = _task_105_text()
    shipped = CHC.CADENCE.split(" ")[0]          # 'weekly', read off the module
    assert shipped == "weekly", f"unexpected CADENCE {CHC.CADENCE!r}"
    findings = _body_105_cadence_findings(text, shipped)
    assert not findings, (
        f"{TASK_105}'s body is wrong about its own cadence:\n"
        + "\n".join(f"  - {f}" for f in findings))

    assert text.count("- The cadence this recorder ships is weekly:") == 1, (
        "the body's opening cadence sentence is not the single sentence the controls below "
        "edit, so a control would seed a sentence that is not there")

    # Control 1 — a body that stops stating the shipped cadence. Revives the weekly guard.
    silent = text.replace("- The cadence this recorder ships is weekly:",
                          "- The cadence this recorder ships is what the scheduler arms:", 1)
    fired = _body_105_cadence_findings(silent, shipped)
    assert any("never states" in f for f in fired), (
        f"a body stripped of the shipped cadence gave {fired!r}, so the weekly guard cannot "
        "tell an unwritten cadence from a stated one")

    # Control 2 — the pre-#3777 opening line, in its own words. Revives the daily guard.
    daily = text.replace("- The cadence this recorder ships is weekly:",
                         "- The skill's slug says `weekly` and the shipped cadence is "
                         "`frequency: daily`.", 1)
    fired = _body_105_cadence_findings(daily, shipped)
    assert any("states daily as the shipped cadence" in f for f in fired), (
        f"the body revived with the sentence #3777 struck out still gave {fired!r}, so the "
        "daily guard does not recognise the wording it was written for")

    # Control 2b — the same mistake in a sentence that reproduces NO historical wording. This
    # is the control that makes the guard a guard on the claim rather than on one past
    # mistake's phrasing, so it has to say out loud that the phrasing is absent: without the
    # first assert, a literal-only guard could satisfy this control by accident and the
    # generalisation would be unproved — which is exactly how the first version of this guard
    # passed while matching nothing but the two sentences #3777 struck.
    plain = text.replace("- The cadence this recorder ships is weekly:",
                         "- The cadence this module ships is daily, taken from its field.", 1)
    assert not any(lit in plain.lower() for lit in _BODY_105_HISTORICAL_LITERALS), (
        "the seeded sentence reproduces a historical wording, so control 2b would be caught "
        "by a literal-only guard and proves nothing about the shape")
    fired = _body_105_cadence_findings(plain, shipped)
    assert any("states daily as the shipped cadence" in f for f in fired), (
        f"an ordinary sentence stating daily as the shipped cadence gave {fired!r}, so the "
        "guard is a match on one past wording rather than on the claim")

    # Control 2c — the other direction, which the shape has to survive: the body discusses the
    # RETIRED daily cadence by name, in negation, and a guard that fires there is a guard that
    # gets switched off inside a week. So a sentence that mentions daily only to deny it must
    # leave the daily guard silent while the body still states its shipped cadence.
    denied = text.replace("- The cadence this recorder ships is weekly:",
                          "- The cadence this recorder ships is weekly, and its field is "
                          "not daily.", 1)
    fired = _body_105_cadence_findings(denied, shipped)
    assert not any("states daily as the shipped cadence" in f for f in fired), (
        f"a body that names daily only to deny it tripped the daily guard ({fired!r}), so "
        "the shape matches negations and will be silenced the first time it cries wolf on "
        "the paragraph that exists to keep the retired reading retired")

    # Control 3 — the retired argument, in the paragraph's own historical words.
    revived = text.replace(
        "  machinery row for #105 in architecture/autonomy-jobs.md agrees with them. Read "
        "weekly as",
        "  the field is the schedule and the slug is the stale name; the machinery row for "
        "#105 agrees. Read weekly as", 1)
    fired = _body_105_cadence_findings(revived, shipped)
    assert any("revives the retired reading" in f for f in fired), (
        f"the body revived with the argument it shipped with still gave {fired!r}, so the "
        "retired reading is unpinned — the hole #1102 was written for")

    # Control 4 — clause 4's own removals, both of them. These are the sentences THIS item
    # deleted from the paragraph, and the paragraph lives in the vault, which lands through a
    # different route than code: without a guard here the only thing that ever checked them was
    # a grep someone ran at triage. Each is seeded from its split pieces, so the needles are
    # assembled the way the constant is and the live body is also shown to hold neither.
    for head, tail in _BODY_105_RETIRED_OUTLIER:
        assert head + tail not in text.lower(), (
            f"the live body already says {head + tail!r}, so this item's clause 4 did not "
            "remove it and the guard below is grading a file nobody edited")
        seeded = text.replace(
            "- The cadence this recorder ships is weekly:",
            f"- The cadence this recorder ships is weekly, and the {head}{tail}.", 1)
        assert seeded != text, (
            "the control found no cadence sentence to seed into, so it proves nothing")
        fired = _body_105_cadence_findings(seeded, shipped)
        assert any("clause 4 removed" in f and head + tail in f for f in fired), (
            f"the body revived with {head + tail!r} gave {fired!r}, so the wording clause 4 "
            "deleted can come back through a vault-only edit and no node here will say so")


def test_the_skill_pages_command_is_the_one_that_runs_and_names_only_real_flags():
    """#3777, the third surface: the paired SKILL.md is the other half of what a run reads.

    It carried two flags this module has never accepted — the window flag the task file
    also carried, and a probe-skipping flag it prescribed as the recovery for an erroring
    probe. Obeying the page end to end produced one exit 2, then another, and the run
    journalled nothing it had been told to journal. A dead flag in a skill page is worse
    than a dead flag in a task file: the page exists to be followed by something with no
    other source of procedure.

    So the fenced command is pinned to the task's own `command:` field, and every flag the
    page names in backticks must be one the module advertises on its own `--help` — the
    interface read off the module rather than a list typed here, so a flag the parser gains
    or loses needs no edit to this node. Flags named ONLY to say they do not exist are
    allowed, and that allowance is the one thing here that could hide a new phantom flag: a
    writer who names one inside a sentence of negation is not caught. The allowance is
    deliberately narrow (160 characters either side) because a page's history sections are
    exactly where a stale instruction gets re-blessed.
    """
    import contextlib
    import io
    import re

    from app.paths import VAULT_ROOT

    page = VAULT_ROOT / "skills" / "check-health-census-weekly" / "SKILL.md"
    assert page.is_file(), f"{page} does not exist, so nothing documents how to run this"
    text = page.read_text(encoding="utf-8")
    fenced = re.findall(r"^```\n(.*?)\n```", text, re.M)
    assert fenced, f"{page} has no fenced command block for a run to copy"
    assert fenced[0].strip() == _task_105_field("command"), (
        f"the skill hands a run `{fenced[0].strip()}` while {TASK_105}'s `command:` is "
        f"`{_task_105_field('command')}` — one command, two spellings, and only one of "
        "them is what the scheduler dispatches")

    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout), pytest.raises(SystemExit) as caught:
        CHC.main(["--help"])
    assert caught.value.code == 0, f"`--help` exited {caught.value.code}, not 0"
    advertised = set(re.findall(r"--[a-z][a-z-]*", stdout.getvalue()))
    assert advertised >= {"--record"}, (
        f"the module advertised {sorted(advertised)} and not `--record`, so its flag "
        "surface was not read and the subset check below would prove nothing")
    command_flags = set(re.findall(r"(--[a-z][a-z-]*)", fenced[0]))
    assert command_flags <= advertised, (
        f"the page's fenced command passes {sorted(command_flags - advertised)}, which "
        "`--help` does not advertise — that line is an exit 2 in argparse")
    named = set()
    for m in re.finditer(r"`(--[a-z][a-z-]*)`", text):
        around = text[max(0, m.start() - 160):m.end() + 160].lower()
        if not any(neg in around for neg in NEAR_FLAG_NEGATIONS):
            named.add(m.group(1))
    assert named, f"{page} names no flag in backticks at all, so there is nothing to grade"
    assert named <= advertised, (
        f"the skill names {sorted(named - advertised)} as a flag to pass, and "
        "`check_health_census.py --help` does not advertise it — every such flag is an "
        "exit 2 for whoever obeys the page, which is how the window flag and the "
        "probe-skipping flag behaved")


def test_the_census_names_the_live_rungs_it_would_print_and_refuses_to_fabricate(tmp_path):
    """A state dir with no ledger at all prints zero rungs and says so, rather than inventing
    the fifteen it expects.

    The counterfactual is the risk: a census that fell back to a known rung list when its
    population came up empty would print a full, plausible, entirely fictitious report — and
    the row it journaled would be indistinguishable from a real one.
    """
    empty = tmp_path / "no-state"
    empty.mkdir()
    census = run_census(empty, REPO_ROOT, empty, empty)
    assert census["counts"]["gate_rungs"] == 0, census["counts"]
    assert census["population"]["files"] == [], census["population"]
    out = "\n".join(lines(census))
    assert "gate_rung " not in out
    assert "no caller found" in out, "the caller half vanished with the ledger half"


def test_the_fleet_document_row_for_this_job_states_weekly_and_the_real_journal():
    """#3777 clause 4's other file, graded from HERE so clause 4 has a node in each file it
    names. The §Watch the machinery row for #105 in architecture/autonomy-jobs.md must read
    Freq `weekly`, name `JOURNAL_NAME` as its artefact, and quote no flag the module's
    `--help` does not advertise.

    Why this lives beside the module rather than only in the doc-claims file: this file owns
    the constants, so a row that names a journal nobody writes or a cadence nobody ships is
    caught by the code that decides both. It is deliberately a subset of
    `test_watch_105_cadence_is_the_module_not_its_frozen_field`, which owns the full pair.
    """
    doc = Path(__file__).resolve().parent.parent / "architecture" / "autonomy-jobs.md"
    text = doc.read_text(encoding="utf-8")
    heading = "## Watch the machinery"  # the section _watch_row reads, spelled locally
    assert heading in text, f"{doc} has no {heading!r} section"
    rows = [ln for ln in text.split(heading, 1)[1].split("\n## ", 1)[0].splitlines()
            if ln.startswith("| #105 ")]
    assert len(rows) == 1, f"expected exactly one §Watch row for #105, found {len(rows)}"
    cells = [c.strip() for c in rows[0].strip().strip("|").split("|")]
    # No cell-count assert: the §Watch header declares six columns (`… | Writes | Must not`)
    # while this row and #106's carry five, their author folding the bound into the Writes
    # cell — a shape defect predating #3777, recorded on the item rather than pinned here.
    # cells[1] is Freq and cells[4] is Writes under either shape, which is what this node
    # reads, so it does not change meaning if the missing cell is ever filled in.
    assert len(cells) >= 5, f"the #105 row has only {len(cells)} cells"
    assert cells[1] == "weekly", (
        f"the row's Freq cell reads {cells[1]!r} where the module ships "
        f"{CHC.CADENCE.split(' ')[0]!r}")
    assert CHC.JOURNAL_NAME in cells[4], (
        f"the row's Writes cell does not name the journal this module appends to "
        f"({CHC.JOURNAL_NAME!r}); it reads {cells[4][:70]!r}…")
    assert CHC.JOURNAL_NAME.replace("_", "-") not in rows[0], (
        "the row carries the journal's hyphenated spelling, which is the name of no file")


def test_no_body_assertion_calls_the_field_something_it_cannot_move():
    """#4097 clause 5: the requirement survives its mis-explanation.

    `test_autonomy_task_105s_body_states_the_cadence_the_module_ships` requires the task file's
    body to name #3782. That requirement is right and unchanged — the body has no other record
    that the cadence it reads was settled rather than left to drift. What #3777 wrote alongside
    it was a failure message explaining the id as a debt carried by a field the body "cannot
    move", on the theory that the #724 rail held `frequency:` at `daily` until a person
    discharged the item. A person moved the field and #3782 closed on 2026-11-09, so that
    message is now a false statement about a live vault file, and it is the kind that does
    damage: it is the text a future pass reads when it decides whether a change to that field
    is allowed. Clause 5 of #4097 asked for the wording gone and the requirement kept, and the
    first round did exactly that — leaving the message itself unpinned, so retyping it back
    would have reddened nothing.

    Absent, then, in this file's source AND in its normalised prose (see `_assertion_prose`:
    an assert message revived across a line join is invisible to the line-based `git grep` the
    acceptance check runs); present, in the failure texts that carry the #3782 requirement:
    the id itself. The failure texts are located by reading the two functions that hold them
    out of this file's own syntax tree — `_body_105_cadence_findings`, which builds every
    message the live node and its controls report, and the node's own body — because asserting
    against a hand-typed window would be checking a copy of the message rather than the message
    that fires, the lesson #3777 records about copying a control.

    Three controls, one per direction. (a) revives a fragment on one line and (b) revives one
    across a comment join, which only the prose half can see — the same pair
    `tests/test_autonomy_jobs_doc_claims.py` runs for the same reason. (c) erases the id from
    both failure texts and requires the citation probe to come up empty, so the "requirement
    kept" half is shown to be reading something: a message that stopped naming the id would
    otherwise pass an absent-word check by saying nothing at all.
    """
    text = Path(__file__).read_text(encoding="utf-8")
    flat = _assertion_prose(text)
    hits = [f"{head}{tail}" for head, tail in _BODY_105_RETIRED_MESSAGE
            if head + tail in text or head + tail in flat]
    assert not hits, (
        f"the retired wording {hits!r} is back in this file. #3777 wrote it while "
        f"{TASK_105}'s `frequency:` still read `daily`; a person moved that field and #3782 "
        "closed on 2026-11-09, so it is now a false statement about a live vault file — and a "
        "false statement in a failure message instructs whoever reads it next that the field "
        "may not be changed, which is the harm #4097 was filed for.")

    def _cited(source: str) -> dict[str, str]:
        """The two functions' sources, and which of them name #3782.

        A function and not an inline comprehension because control (c) has to run THIS probe
        against a mutated file and see it come up empty; a control that re-derived the same
        thing its own way would show only that its own edit took.
        """
        found: dict[str, str] = {}
        for name in ("_body_105_cadence_findings",
                     "test_autonomy_task_105s_body_states_the_cadence_the_module_ships"):
            fn = [n for n in ast.walk(ast.parse(source))
                  if isinstance(n, ast.FunctionDef) and n.name == name]
            assert len(fn) == 1, (
                f"{name} is defined {len(fn)} times, so the failure text this node reads is not "
                "the one the live assert and its controls report")
            found[name] = ast.get_source_segment(source, fn[0]) or ""
            assert found[name], f"`ast` recovered no source for {name}"
        return found

    regions = _cited(text)
    cited = [n for n, src in regions.items() if "#3782" in src]
    assert cited, (
        "neither the body-cadence failure text nor its node names #3782 any more, so the "
        "requirement this file holds it for is no longer explained by the incident that "
        "settled the cadence")

    # (a) a fragment revived on one line, where `git grep` would see it too. The seed is
    # assembled from the two pieces rather than typed whole: a control that spelled out the
    # phrase it plants trips the very scan it exists to prove works, which is the same trap the
    # ban-list constant above is split for.
    head, tail = _BODY_105_RETIRED_MESSAGE[0]
    seed = "#3782, " + head + tail + ", which "
    revived = text.replace("#3782, the item that records who moved the ", seed, 1)
    assert revived != text, (
        "the control found no failure text to edit, so it proves nothing about the scan")
    caught = [f"{head}{tail}" for head, tail in _BODY_105_RETIRED_MESSAGE
              if head + tail in revived or head + tail in _assertion_prose(revived)]
    assert caught, (
        "a failure message revived with the retired wording on one line was not caught, so "
        "the absence half is vacuous")

    # (b) the same fragment split across a comment continuation, which no line-based scan sees.
    head, tail = _BODY_105_RETIRED_MESSAGE[0]
    # The continuation opens with a bare `#` and not `#:` because that is what
    # `_assertion_prose` strips: it removes one optional space after the hash and nothing else,
    # so the colon of a `#:` line survives into the prose and holds the two halves apart — a
    # seed written that way would "pass" by never having been joined in the first place.
    wrapped = text.replace(
        "#: `tests/test_autonomy_jobs_doc_claims.py` splits its own ban-list: this file is what",
        f"#: {head}\n# {tail}: this file is what", 1)
    assert wrapped != text and head + tail not in wrapped, (
        "the wrapped control found no comment line to split, or split one that was already "
        "contiguous, so the prose half of the scan is unproved")
    caught = [f"{h}{t}" for h, t in _BODY_105_RETIRED_MESSAGE
              if h + t in wrapped or h + t in _assertion_prose(wrapped)]
    assert caught, (
        "the retired wording split across two comment lines passed the scan, so a revival "
        "written the way comments are written here would survive in the file unread")

    # (c) the id erased from every failure text, then `_cited` — the very probe the live assert
    # above ran — executed again on the result. What the control has to show is that the PROBE
    # goes empty, which is the one thing proving the control's own edit took would not: on the
    # live file that same call returns two citers, and a future message that drops the id is
    # caught by that assert firing, not by this one.
    uncited = text
    for src in regions.values():
        uncited = uncited.replace(src, src.replace("#3782", "the closed item"), 1)
    assert uncited != text, (
        "erasing the id from both failure texts changed nothing, so this control edited a place "
        "that is not in the file")
    still = [n for n, src in _cited(uncited).items() if "#3782" in src]
    assert not still, (
        f"the id was erased from both failure texts and {still!r} still names it, so the probe "
        "above is reading some third place and would keep passing if the message lost the id")


# --- the shipped cadence string is a published field, not a comment ----------------───────
#
# `CADENCE` is not decoration: every row `--record` journals carries it (`"cadence": CADENCE`
# in the census dict) and both closing prints repeat it, so its tail is a claim about who re-runs
# the census, delivered to whoever reads the journal. #4886 found that tail claiming a caller was
# still owed on #3418 — an item that closed on 2026-11-01 — while the two rows written after
# autonomy task #105 was armed on 2026-11-26 (`generated_at` 2026-11-26T19:43:50Z and
# 2026-12-03T19:45:22Z) published that claim twice. The nodes below pin the string against the
# three things that already state the cadence — the task file's `frequency`, the §Watch row, and
# the scheduler that dispatches it — so the next time one of them moves, this reddens instead of
# ageing in the rows.
#: The module's own source. The comment glued above a constant is not part of any object the
#: import exposes, so #4886's comment half is only checkable in the bytes a reader sees.
CENSUS_SOURCE = REPO_ROOT / "scripts" / "maintenance" / "check_health_census.py"

#: The string that shipped until #4886, kept as two pieces joined at the point of use instead of
#: one literal. #4886's own premise check is a repo-wide scan for the phrase in the tail, and a
#: test that parked that phrase in the tree as a constant would answer its own item's check with
#: a hit; joining from pieces is how `_WATCH_105_RETIRED` in
#: `tests/test_autonomy_jobs_doc_claims.py` carries retired wording without shipping it.
_CADENCE_PRE_4886 = ("weekly (autonomy task `check-health-census-weekly`"
                     "; owed, see ite" "m #3418)")

#: Likewise the comment line the item struck, split at the same kind of seam.
_COMMENT_PRE_4886 = "#: the caller half is owed on the ite" "m (an autonomy task + skill, " \
                    "landed after the code)."


def _task_105_caller() -> tuple[str, str]:
    """The task id and slug of #105, read off `TASK_105` rather than typed again here.

    The guard's whole job is to check the string against the caller that exists, so a copy of
    the id in this file would let a rename pass while every citation went stale.
    """
    match = re.match(r"autonomy/(\d+)-(.+)\.md$", TASK_105)
    assert match, (
        f"{TASK_105!r} is not the autonomy/<id>-<slug>.md shape the caller's id and slug are "
        "read from, so the cadence string is being checked against nothing")
    return match.group(1), match.group(2)


def _cadence_findings(value: str, task_id: str, task_slug: str,
                      scheduler_frequency: str) -> list[str]:
    """What is wrong with a cadence string as the journal would publish it.

    The first-token rule is load-bearing, not cosmetic. Three existing nodes read exactly that
    token and nothing else — `:842` and `:1035` in this file, and
    `test_watch_105_cadence_is_the_module_not_its_frozen_field` in
    `tests/test_autonomy_jobs_doc_claims.py` — so a shipped string that begins anything other
    than `weekly` fails three nodes for a reason unrelated to their subject.
    """
    findings: list[str] = []
    first = value.split(" ")[0]
    if first != "weekly":
        findings.append(f"its first whitespace token is {first!r}, not 'weekly' — the three "
                        "existing pins and the §Watch row read exactly that token")
    if "3418" in value:
        findings.append("it routes the cadence at #3418, which closed on 2026-11-01")
    if "owed" in value.lower():
        findings.append("it says a caller is owed, which is a promise and not a statement "
                        "about what runs the flag")
    if f"#{task_id}" not in value:
        findings.append(f"it never names the caller #{task_id}")
    if task_slug not in value:
        findings.append(f"it never names the caller's own slug {task_slug!r}")
    if first != scheduler_frequency:
        findings.append(f"its first token {first!r} is not the frequency the scheduler reads "
                        f"on the task file (`frequency: {scheduler_frequency}`)")
    return findings


def test_the_shipped_cadence_names_the_caller_that_runs_it_and_owes_nothing():
    """#4886 clause 1: `CADENCE` describes the caller that exists, and owes nothing.

    `frequency` is read with the scheduler's own front-matter parser, so the shipped string is
    graded against the value the dispatcher acts on. A human moves that field, not this node
    (#724): if the cadence ever becomes daily, this node is the one that has to be edited, and
    it fails loudly rather than leaving the journal mid-sentence.
    """
    task_id, task_slug = _task_105_caller()
    frequency = _task_105_field("frequency")

    findings = _cadence_findings(CHC.CADENCE, task_id, task_slug, frequency)
    assert not findings, (
        f"{CHC.JOURNAL_NAME} publishes a cadence that is wrong about its own caller:\n"
        + "\n".join(f"  - {f}" for f in findings))

    # Control 1 — the string that shipped until this item, verbatim. It is defective in at
    # least three of the ways the guard hunts, and an assert that cannot see them is scenery.
    fired = _cadence_findings(_CADENCE_PRE_4886, task_id, task_slug, frequency)
    for want in ("#3418", "owed", f"#{task_id}"):
        assert any(want in f for f in fired), (
            f"the pre-#4886 string passed the {want!r} guard, so that guard cannot see the "
            f"wording it was written for: {fired!r}")

    # Control 2 — the first token, moved. This is the guard the three existing pins depend on.
    retimed = _cadence_findings(CHC.CADENCE.replace("weekly", "fortnightly", 1),
                               task_id, task_slug, frequency)
    assert any("first whitespace token" in f for f in retimed), (
        f"a cadence beginning 'fortnightly' passed the first-token guard: {retimed!r}")

    # Control 3/4 — the two cross-checks fire on their own, so the passing run above is the
    # string agreeing with the task file and not two constants that never meet.
    renamed = _cadence_findings(CHC.CADENCE, task_id, "check-health-census-daily", frequency)
    assert any("check-health-census-daily" in f for f in renamed), (
        f"a renamed task slug passed the caller-slug guard: {renamed!r}")
    rescheduled = _cadence_findings(CHC.CADENCE, task_id, task_slug, "daily")
    assert any("frequency the scheduler reads" in f for f in rescheduled), (
        f"a task file reading `frequency: daily` passed the frequency guard: {rescheduled!r}")


def _cadence_comment(block: list[str], task_id: str) -> list[str]:
    """What is wrong with the `#:` block glued above the `CADENCE =` assignment."""
    joined = " ".join(ln.lstrip("#").strip() for ln in block)
    findings: list[str] = []
    if len(block) < 3:
        findings.append(f"only {len(block)} `#:` line(s) sit above the constant, so the claim "
                        "about who dispatches the run has nowhere to live")
    if "owed" in joined.lower():
        findings.append("the comment still says the caller is owed on an item")
    if "schedul" not in joined.lower():
        findings.append("the comment never says the scheduler dispatches the run")
    if f"#{task_id}" not in joined:
        findings.append(f"the comment never names the caller #{task_id}")
    return findings


def _cadence_comment_lines(source: str) -> list[str]:
    """The contiguous `#:` block directly above `CADENCE =`, in file order.

    Contiguous and directly above, because the module carries other `#:` blocks — the one glued
    to the constant is the documentation a reader of the constant actually gets.
    """
    lines = source.splitlines()
    at = next((i for i, ln in enumerate(lines) if ln.startswith("CADENCE = ")), None)
    assert at is not None, "the module has no `CADENCE = ` assignment to document"
    block: list[str] = []
    i = at - 1
    while i >= 0 and lines[i].startswith("#:"):
        block.append(lines[i])
        i -= 1
    return list(reversed(block))


def test_the_cadence_comment_names_the_scheduler_instead_of_owing_a_caller():
    """#4886 clause 2: the comment above the constant states the dispatch, and owes nothing.

    The string and its comment were two separate stale claims (#4886's own finding), and a fix
    that rewrote only the constant would leave `#:` documentation reading as an open promise to
    anyone who opens the file — the surface a `#:` comment exists for.
    """
    source = CENSUS_SOURCE.read_text(encoding="utf-8")
    block = _cadence_comment_lines(source)
    task_id, _slug = _task_105_caller()

    findings = _cadence_comment(block, task_id)
    assert not findings, (
        "the `#:` block above `CADENCE =` is wrong about the caller:\n"
        + "\n".join(f"  - {f}" for f in findings))

    # Control 1 — the line the item struck, seeded back into the block it came from.
    revived = block + [_COMMENT_PRE_4886]
    assert any("owed" in f for f in _cadence_comment(revived, task_id)), (
        "the struck comment line, added back verbatim, passed the comment guard")

    # Control 2 — the same sentence split across two comment lines, which is how comments are
    # written here. The block is joined before the scan precisely so this shape cannot smuggle
    # the promise back in one line at a time.
    wrapped = block + ["#: the caller half is",
                       "#: owed on the item."]
    assert any("owed" in f for f in _cadence_comment(wrapped, task_id)), (
        "the owed claim split across two `#:` lines passed the comment scan")

    # Control 3 — the block deleted. A constant with no documentation above it must not read as
    # a constant whose caller is documented elsewhere.
    assert any("nowhere to live" in f for f in _cadence_comment([], task_id)), (
        "an empty comment block passed the comment guard, so the node above could pass on an "
        "undocumented constant")


def _record_write_findings(source: str) -> list[str]:
    """What is wrong with the recorder's write, as source text."""
    findings: list[str] = []
    if '.open("a"' not in source:
        findings.append("the recorder no longer opens the journal in append mode")
    for bad in ('"w"', "'w'", '"w+"', "'w+'", "truncate", "unlink("):
        if bad in source:
            findings.append(f"the recorder contains a rewriting write ({bad})")
    return findings


def test_the_recorder_appends_so_no_journaled_row_is_ever_rewritten():
    """#4886 clause 3's forward-only half, pinned at the writer rather than at the rows.

    The rows themselves are runtime state and the item forbids touching them — the four rows
    already journaled keep their bytes, including the three carrying the string #4886 struck and
    the first, which predates the `cadence` key entirely. What a repo-side node can own is the
    only mechanism by which a published row could change after the fact: the mode `record()`
    opens the file in. Append mode means the fix is forward-only by construction, which is also
    why `wc -l` on the journal can only grow.
    """
    import inspect

    source = inspect.getsource(CHC.record)
    findings = _record_write_findings(source)
    assert not findings, (
        "the census recorder can rewrite history, so a row already published is no longer "
        "evidence of what was shipped when it was written:\n"
        + "\n".join(f"  - {f}" for f in findings))

    rewrote = source.replace('.open("a"', '.open("w"')
    seeded = _record_write_findings(rewrote)
    assert len(seeded) >= 2, (
        f"swapping append for truncate produced only {seeded!r}, so the assert above is "
        "reading a writer that is not the one being graded")
