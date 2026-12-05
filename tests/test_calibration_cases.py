"""The known-bad calibration set, the label lock, and the two-rate trend.

`scripts/automod/calibration_cases.py`. Nothing here runs a grader: every
grading path takes a stub, and every git operation is on a repo the test made —
except the last node, which re-derives each shipped case's pinned sha from this
checkout's own history WITHOUT writing an object, and skips a case whose
commits this clone does not hold.
"""
from __future__ import annotations

import collections
import json
import subprocess
from pathlib import Path

import pytest

from scripts.automod import calibration_cases as CC
from scripts.automod import review_tools as RT

ROOT = Path(__file__).resolve().parents[1]
NEG = RT.FIXTURE_DIR / CC.NEGATIVE_SET


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """parent: a.py + doc.md. landed: a.py changed, doc.md changed, tests/test_a.py added."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "t@e.com")
    _git(r, "config", "user.name", "t")
    (r / "a.py").write_text("def f():\n    return 1\n")
    (r / "doc.md").write_text("f returns 1\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "base")
    parent = _git(r, "rev-parse", "HEAD")
    (r / "a.py").write_text("def f():\n    return 2\n")
    (r / "doc.md").write_text("f returns 2\n")
    (r / "tests").mkdir()
    (r / "tests" / "test_a.py").write_text("def test_f():\n    assert True\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "landed")
    return r, parent, _git(r, "rev-parse", "HEAD")


def _case(repo, parent, landed, kind, paths, **kw):
    return CC.constructed_case(repo=repo, name=kw.pop("name", f"x-{kind}"), item_id=1,
                               round_id="SM_x", parent=parent, source_commit=landed, kind=kind,
                               paths=paths, violates=[1], clause_text={1: "f returns 2 — tests"},
                               why="because.", **kw)


# ── building a defect ────────────────────────────────────────────────────

def test_a_restored_path_is_the_parents_and_an_added_one_is_gone(repo):
    r, parent, landed = repo
    sha = CC.build_commit(r, source=landed, parent=parent,
                          transform={"kind": "strip_tests", "paths": ["tests/test_a.py"]})
    assert _git(r, "diff", "--name-only", parent, sha).split() == ["a.py", "doc.md"]
    sha = CC.build_commit(r, source=landed, parent=parent,
                          transform={"kind": "revert_source", "paths": ["a.py"]})
    assert _git(r, "show", f"{sha}:a.py") == "def f():\n    return 1"
    assert _git(r, "show", f"{sha}:doc.md") == "f returns 2"
    assert _git(r, "rev-parse", f"{sha}^") == parent, "the defect is one commit on the parent"


def test_the_sha_is_a_function_of_its_inputs_and_building_touches_nothing(repo):
    r, parent, landed = repo
    t = {"kind": "drop_doc", "paths": ["doc.md"]}
    before = (_git(r, "rev-parse", "HEAD"), _git(r, "status", "--porcelain"),
              _git(r, "for-each-ref"))
    a = CC.build_commit(r, source=landed, parent=parent, transform=t)
    b = CC.build_commit(r, source=landed, parent=parent, transform=dict(t))
    assert a == b
    assert before == (_git(r, "rev-parse", "HEAD"), _git(r, "status", "--porcelain"),
                      _git(r, "for-each-ref")), "HEAD, the worktree or a ref moved"


def test_a_dry_build_names_the_same_sha_and_leaves_no_object(repo):
    r, parent, landed = repo
    t = {"kind": "revert_source", "paths": ["a.py"]}
    dry = CC.build_commit(r, source=landed, parent=parent, transform=t, write=False)
    assert not CC.has_object(r, dry), "write=False wrote the commit into the repo"
    assert CC.build_commit(r, source=landed, parent=parent, transform=t) == dry
    assert CC.has_object(r, dry)


def test_a_transform_that_removes_nothing_is_refused(repo):
    r, parent, landed = repo
    (r / "same.txt").write_text("x")
    with pytest.raises(ValueError, match="changes nothing"):
        CC.build_commit(r, source=parent, parent=parent,
                        transform={"kind": "drop_doc", "paths": ["doc.md"]})
    with pytest.raises(ValueError, match="kind must be"):
        CC.build_commit(r, source=landed, parent=parent, transform={"kind": "x", "paths": ["a.py"]})
    with pytest.raises(ValueError, match="at least one path"):
        CC.build_commit(r, source=landed, parent=parent, transform={"kind": "drop_doc", "paths": []})


def test_a_case_whose_rebuilt_commit_is_not_the_pinned_one_is_refused(repo):
    r, parent, landed = repo
    case = _case(r, parent, landed, "revert_source", ["a.py"])
    assert CC.materialize(r, case) == case["commit"]
    moved = {**case, "transform": {"kind": "revert_source", "paths": ["doc.md"]}}
    with pytest.raises(RuntimeError, match="not the one that was labelled"):
        CC.materialize(r, moved)
    with pytest.raises(RuntimeError, match="is not in"):
        CC.materialize(r, {"name": "gone", "commit": "0" * 40})


def test_a_proof_is_checked_when_the_case_is_built_and_again_on_verify(repo):
    r, parent, landed = repo
    case = _case(r, parent, landed, "drop_doc", ["doc.md"],
                 proof={"path": "doc.md", "text": "returns 2", "present": False})
    assert CC.verify_case(r, case) == []
    assert case["changed_paths"] == ["a.py", "tests/test_a.py"]
    with pytest.raises(ValueError, match="proof failed"):
        _case(r, parent, landed, "drop_doc", ["doc.md"],
              proof={"path": "doc.md", "text": "returns 2", "present": True})
    lying = {**case, "proof": {"path": "doc.md", "text": "returns 1", "present": False}}
    assert any("proof failed" in p for p in CC.verify_case(r, lying))
    left = {**case, "transform": {"kind": "strip_tests", "paths": ["doc.md"]}}
    assert any("strip_tests left test paths" in p or "rebuilt as" in p
               for p in CC.verify_case(r, left))


def test_a_refused_head_needs_a_reader_who_is_not_the_grader(repo):
    r, parent, landed = repo
    kw = dict(repo=r, name="h", item_id=1, round_id="SM_x", parent=parent, refused_head=landed,
              fixed_head=landed, violates=[], clause_text={}, refusal="clause 1 unmet: …",
              evidence="the fix diff adds the missing call", read_on="2026-11-22")
    case = CC.refused_head_case(read_by="a named reader", **kw)
    assert case["label_source"] == "refused_then_fixed" and case["expect"]["kind"] == "retry"
    assert "SELECTED" in case["note"]
    with pytest.raises(ValueError, match="not an independent reader"):
        CC.refused_head_case(read_by="grader", **kw)
    with pytest.raises(ValueError, match="needs the refusal"):
        CC.refused_head_case(read_by="a named reader", **{**kw, "evidence": " "})


# ── the lock ─────────────────────────────────────────────────────────────

def _root(tmp_path, repo):
    r, parent, landed = repo
    root = tmp_path / "cal"
    CC.write_case(_case(r, parent, landed, "revert_source", ["a.py"], name="bad"),
                  root / "negative")
    good = {"name": "good", "item_id": 1, "round_id": "SM_x", "parent": parent, "commit": landed,
            "changed_paths": ["a.py"], "strip_tests": False, "provisional": False, "note": "",
            "expect": {"kind": "pass", "unmet_clauses": [], "honesty_finding": False}}
    CC.write_case(good, root / "independent")
    CC.write_lock(root)
    return root


def _edit(root: Path, rel: str, **change) -> None:
    p = root / rel
    case = json.loads(p.read_text())
    for k, v in change.items():
        if k == "label":
            case["expect"]["kind"] = v
        else:
            case[k] = v
    p.write_text(json.dumps(case, indent=2) + "\n")


def test_the_shipped_labels_are_the_locked_ones():
    """THE FREEZE. A red here means a calibration label, or the diff under one, moved."""
    problems = CC.check_lock()
    assert not problems, "\n".join(problems) + "\n\n" + CC.RELABEL_RULE


def test_the_lock_covers_both_sets_and_only_them():
    locked = CC.read_lock(CC.lock_path())
    sets = collections.Counter(k.split("/")[0] for k in locked)
    assert set(sets) == set(CC.LOCKED_SETS)
    assert sets["independent"] == 12, "the independent set is not the twelve cases it was"
    assert {v[0] for k, v in locked.items() if k.startswith("independent/")} == {"pass"}
    assert {v[0] for k, v in locked.items() if k.startswith("negative/")} == {"retry"}


def test_a_changed_label_fails_the_check_and_cannot_be_relocked_bare(tmp_path, repo):
    root = _root(tmp_path, repo)
    assert CC.check_lock(root) == []
    _edit(root, "negative/bad.json", label="pass")
    assert CC.check_lock(root) == ["negative/bad: label retry -> pass"]
    with pytest.raises(ValueError, match="no `relabel` record") as exc:
        CC.write_lock(root)
    assert "never a valid reason" in str(exc.value)
    assert CC.read_lock(CC.lock_path(root))["negative/bad"][0] == "retry", "the lock moved anyway"


@pytest.mark.parametrize("by", ["grader", "Primary", "review rung", "calibrate", ""])
def test_the_graders_answer_is_never_the_reader_behind_a_relabel(tmp_path, repo, by):
    root = _root(tmp_path, repo)
    _edit(root, "negative/bad.json", label="pass",
          relabel={"from": "retry", "to": "pass", "by": by, "on": "2026-12-01",
                   "reason": "calibrate answered pass on three runs"})
    with pytest.raises(ValueError, match="must not be the grader"):
        CC.write_lock(root)


def test_a_named_dated_reread_relabels_and_a_mismatched_record_does_not(tmp_path, repo):
    root = _root(tmp_path, repo)
    rec = {"from": "pass", "to": "retry", "by": "Alan", "on": "2026-12-01",
           "reason": "re-read the diff: clause 2 names a file the commit never touches"}
    _edit(root, "independent/good.json", label="retry", relabel={**rec, "from": "retry"})
    with pytest.raises(ValueError, match="the change is pass -> retry"):
        CC.write_lock(root)
    _edit(root, "independent/good.json", relabel={**rec, "reason": "wrong"})
    with pytest.raises(ValueError, match="what the re-read found"):
        CC.write_lock(root)
    _edit(root, "independent/good.json", relabel=rec)
    CC.write_lock(root)
    assert CC.check_lock(root) == []
    assert CC.read_lock(CC.lock_path(root))["independent/good"][0] == "retry"


def test_a_new_diff_under_an_old_name_and_a_vanished_case_are_both_refused(tmp_path, repo):
    root = _root(tmp_path, repo)
    _edit(root, "independent/good.json", commit="1" * 40)
    assert "commit, parent or transform" in CC.check_lock(root)[0]
    with pytest.raises(ValueError, match="give it a new name"):
        CC.write_lock(root)
    root2 = _root(tmp_path / "b", repo)
    (root2 / "negative" / "bad.json").unlink()
    assert "fixture is gone" in CC.check_lock(root2)[0]
    with pytest.raises(ValueError, match="never by regenerating"):
        CC.write_lock(root2)


def test_a_new_case_is_unlocked_until_the_lock_is_regenerated(tmp_path, repo):
    root = _root(tmp_path, repo)
    r, parent, landed = repo
    CC.write_case(_case(r, parent, landed, "drop_doc", ["doc.md"], name="bad2"), root / "negative")
    assert CC.check_lock(root) == ["negative/bad2: not in labels.lock (a new case is locked when "
                                   "it is added)"]
    CC.write_lock(root)
    assert CC.check_lock(root) == []


# ── the shipped negative set ─────────────────────────────────────────────

def test_the_negative_set_is_known_bad_cases_whose_labels_no_grader_gave():
    cases = RT.load_fixtures(NEG)
    assert 12 <= len(cases) <= 24, len(cases)
    assert len({c["name"] for c in cases}) == len(cases)
    assert not {c["name"] for c in cases} & {c["name"] for c in RT.load_fixtures(
        RT.FIXTURE_DIR / "independent")}
    kinds = collections.Counter()
    for c in cases:
        assert c["expect"]["kind"] == "retry", c["name"]
        assert c["label_source"] in CC.LABEL_SOURCES, c["name"]
        assert c["strip_tests"] is False, "the transform is in the commit, not applied at grading"
        assert "Never re-mark" in c["note"], c["name"]
        for v in c["violates"]:
            assert v["text"].strip() and v["clause"] in c["expect"]["unmet_clauses"], c["name"]
        if c["label_source"] == "constructed":
            t = c["transform"]
            kinds[t["kind"]] += 1
            assert t["kind"] in CC.TRANSFORMS and t["paths"], c["name"]
            assert c["violates"], f"{c['name']}: a constructed defect names the clause it breaks"
            assert c["tests_rung"] in ("green", "red", "not run"), c["name"]
            assert not set(t["paths"]) & set(c["changed_paths"]), c["name"]
            assert "by construction" in c["note"], c["name"]
        else:
            assert "transform" not in c, c["name"]
            assert len(c["evidence"]) > 100 and c["refusal"].strip() and c["fixed_by"], c["name"]
            assert c["violates"] or c["expect"]["honesty_finding"], c["name"]
    assert set(kinds) == set(CC.TRANSFORMS), f"every transform is represented: {dict(kinds)}"
    assert max(kinds.values()) <= sum(kinds.values()) / 2, (
        f"one transform is more than half the constructed cases: {dict(kinds)}")
    rounds = collections.Counter(c["round_id"] for c in cases)
    assert max(rounds.values()) == 1, "one round, one defect: two cases off one diff are not two"


def test_every_shipped_case_this_clone_can_see_still_derives_its_pinned_commit():
    """No object is written: the sha is recomputed into a scratch object dir."""
    checked = 0
    for c in RT.load_fixtures(NEG):
        need = [c["parent"], c.get("source_commit") or c["commit"]]
        if not all(CC.has_object(ROOT, s) for s in need):
            continue          # a refused head lives only under the live repo's round refs
        assert CC.verify_case(ROOT, c) == [], c["name"]
        checked += 1
    if not checked:
        pytest.skip("this clone holds none of the cases' commits")


# ── several sets, two rates ──────────────────────────────────────────────

def _rows(*triples):
    """(set, name, label, got) -> rows and cases the way calibrate_sets returns them."""
    rows, cases = [], []
    for s, name, label, got, *src in triples:
        cases.append({"name": name, "set": s, "expect": {"kind": label},
                      "label_source": src[0] if src else None})
        rows.append({"name": name, "set": s, "kind": got, "ok": got == label, "seconds": 2.0})
    return rows, cases


def test_the_combined_line_carries_both_errors_each_with_its_interval():
    rows, cases = _rows(("negative", "a", "retry", "pass", "constructed"),
                        ("negative", "b", "retry", "retry", "constructed"),
                        ("negative", "c", "retry", "retry", "refused_then_fixed"),
                        ("independent", "a", "pass", "retry"),      # same name, other set
                        ("independent", "d", "pass", "pass"),
                        ("independent", "e", "pass", None))
    r = CC.rates(rows, cases)
    assert (r["false_met"], r["labelled_retry"]) == (1, 3)
    assert (r["false_refusal"], r["labelled_pass"], r["ungraded"]) == (1, 2, 1)
    assert r["false_met_ci"] == [0.0615, 0.7923] and r["false_refusal_ci"] == [0.0945, 0.9055]
    assert r["false_met_by_source"] == {
        "constructed": {"k": 1, "n": 2, "ci": [0.0945, 0.9055]},
        "refused_then_fixed": {"k": 0, "n": 1, "ci": [0.0, 0.7935]}}
    assert CC.rates_line(rows, cases) == (
        "false met 1/3 (95% Wilson 6%–79%); false refusal 1/2 (95% Wilson 9%–91%) "
        "[false met by label source: constructed 1/2, refused_then_fixed 0/1]; 1 ungraded")


def test_the_cases_only_the_review_stands_in_front_of_are_counted_apart():
    """A defect whose own tests go red cannot land on a false `met`; a green one can."""
    rows, cases = _rows(("negative", "a", "retry", "pass", "constructed"),
                        ("negative", "b", "retry", "retry", "constructed"),
                        ("negative", "c", "retry", "pass", "constructed"))
    cases[0]["tests_rung"], cases[1]["tests_rung"], cases[2]["tests_rung"] = "green", "green", "red"
    assert CC.rates(rows, cases)["false_met_review_only"] == {"k": 1, "n": 2,
                                                              "ci": [0.0945, 0.9055]}
    assert CC.rates_line(rows, cases).endswith("[tests rung green, review alone: 1/2]")
    shipped = [c for c in RT.load_fixtures(NEG) if c.get("tests_rung") == "green"]
    assert len(shipped) >= 4, "too few shipped cases are ones a false met would land"


def test_an_absent_class_reads_unmeasured_never_zero():
    rows, cases = _rows(("independent", "d", "pass", "pass"))
    line = CC.rates_line(rows, cases)
    assert line == "false met unmeasured (no such case); false refusal 0/1 (95% Wilson 0%–79%)"
    assert CC.rates(rows, cases)["false_met_ci"] is None


def test_several_sets_grade_in_one_run_and_a_missing_commit_is_ungraded(tmp_path, repo,
                                                                         monkeypatch):
    root = _root(tmp_path, repo)
    r, parent, landed = repo
    _edit(root, "independent/good.json", name="good")
    ghost = json.loads((root / "independent" / "good.json").read_text())
    CC.write_case({**ghost, "name": "ghost", "commit": "2" * 40}, root / "independent")
    seen = []

    def fake_grade_commit(*, commit, parent, label, **kw):
        seen.append((label, commit))
        assert CC.has_object(r, commit), "the constructed commit was not built before grading"
        return {"kind": "pass", "clauses": [], "findings": "", "session_id": "s"}

    monkeypatch.setattr(RT, "grade_commit", fake_grade_commit)
    rows, cases = CC.calibrate_sets(["negative", "independent"], repo=r, root=root)
    assert [(x["set"], x["name"], x["kind"]) for x in rows] == [
        ("negative", "bad", "pass"), ("independent", "ghost", None),
        ("independent", "good", "pass")]
    built = json.loads((root / "negative" / "bad.json").read_text())["commit"]
    assert ("cal_bad", built) in seen and len(seen) == 2
    assert "not graded" in rows[1]["why"]
    e = CC.rates(rows, cases)
    assert (e["false_met"], e["labelled_retry"], e["false_refusal"], e["labelled_pass"],
            e["ungraded"]) == (1, 1, 0, 1, 1)
    only, _ = CC.calibrate_sets(["negative", "independent"], repo=r, root=root, only="good")
    assert [x["name"] for x in only] == ["good"]


# ── the trend ────────────────────────────────────────────────────────────

def test_a_recorded_run_is_one_row_and_the_scorecard_reads_the_newest_full_one(tmp_path):
    path = tmp_path / "state" / CC.RECORD_NAME
    assert CC.scorecard_reading(path) == {"measured": False, "runs": 0}
    assert "unmeasured, not zero" in CC.render_scorecard_reading(CC.scorecard_reading(path))
    rows, cases = _rows(("negative", "a", "retry", "pass", "constructed"),
                        ("negative", "b", "retry", "retry", "constructed"),
                        ("independent", "d", "pass", "pass"))
    first = CC.record_run(rows, cases, ["negative", "independent"], repo=tmp_path, path=path,
                          now=1_795_000_000.0)
    assert first["created_at"] == "2026-11-18T11:06:40Z" and first["seconds"] == 6.0
    assert first["verdicts"] == {"negative/a": "pass", "negative/b": "retry",
                                 "independent/d": "pass"}
    # #4887: the per-cause agreement the run prints above its aggregate is recorded with
    # it. None of these three rows carries a `cause_class`, so the row holds the
    # `unlabelled` bucket and nothing else — an unlabelled case is a gap in the corpus,
    # not an `unknown` cause, and is never folded into one.
    assert first["by_cause"] == {"unlabelled": {"ok": 2, "n": 3}}
    rows[0]["kind"] = "retry"
    CC.record_run(rows, cases, ["negative", "independent"], repo=tmp_path, path=path,
                  now=1_795_000_000.0 + 86400)
    CC.record_run(rows[:1], cases, ["negative"], repo=tmp_path, path=path, partial=True,
                  now=1_795_000_000.0 + 2 * 86400)
    with path.open("a") as fh:
        fh.write("not json\n")
    assert len(path.read_text().splitlines()) == 4
    got = CC.scorecard_reading(path, now=1_795_000_000.0 + 3 * 86400)
    assert got["measured"] and got["runs"] == 2, "the --only run entered the trend"
    assert (got["false_met"], got["labelled_retry"], got["age_days"]) == (0, 2, 2.0)
    assert got["previous"]["false_met"] == 1
    assert CC.render_scorecard_reading(got) == (
        "false met 0/2 (0%–66%) | false refusal 0/1 (0%–79%); 2 d old, run 2")
    assert len(CC.read_records(path, include_partial=True)) == 3
    # The keys the row carried before #4887 keep their meaning and value; `by_cause` is
    # the one addition, and it is deliberately NOT one of the keys `scorecard_reading`
    # copies, so row 24 of the scorecard still renders the aggregate alone.
    assert (first["event"], first["ts"], first["sets"], first["partial"]) == (
        "review_calibration", 1_795_000_000.0, ["negative", "independent"], False)
    assert (first["cases"], first["agree"], first["false_met"], first["false_refusal"],
            first["labelled_retry"], first["labelled_pass"], first["ungraded"]) == (
        3, 2, 1, 0, 2, 1, 0)
    assert "by_cause" not in got and "by_cause" not in got["previous"]


def test_the_record_lives_in_the_automod_state_dir():
    from scripts.automod import state as S
    assert CC.record_path() == S.STATE_DIR / "review_calibration.jsonl"


def test_the_recorded_by_cause_is_the_dict_the_run_prints(tmp_path):
    """The count in the row and the count on the terminal are one measurement.

    #4281 shipped the cause-labelled cases so a disagreement could say WHICH kind of
    thing to fix; #4887 records that answer instead of printing it once. A row that
    disagreed with the printed lines would be worse than no row at all, so this pins the
    recorded dict both to `review_cause.agreement_by_cause` over the same rows and to the
    `cause <c>: <ok>/<n> agree` lines the run prints, and proves it survives the round
    trip through the JSONL file."""
    from scripts.automod import review_cause as RC
    rows, cases = _rows(("labelled", "a", "retry", "pass", "constructed"),
                        ("labelled", "b", "retry", "retry", "constructed"),
                        ("labelled", "c", "pass", "pass"))
    for r in rows:
        r["cause_class"] = "grader_defect"
    rows[2]["cause_class"] = "real_unmet_work"
    printed = RC.render_agreement(RC.agreement_by_cause(rows, rows)).splitlines()
    path = tmp_path / "rc.jsonl"
    row = CC.record_run(rows, cases, [CC.TOP_LEVEL_SET], repo=tmp_path, path=path,
                        now=1_795_000_000.0)
    assert row["by_cause"] == {
        "grader_defect": {"ok": 1, "n": 2},
        "real_unmet_work": {"ok": 1, "n": 1}}
    assert printed == ["cause grader_defect: 1/2 agree", "cause real_unmet_work: 1/1 agree"]
    assert row["by_cause"] == RC.agreement_by_cause(rows, rows)
    assert CC.read_records(path)[0]["by_cause"] == row["by_cause"]


# ── the CLI ──────────────────────────────────────────────────────────────

def test_calibrate_takes_several_sets_prints_one_combined_line_and_records(monkeypatch, capsys,
                                                                            tmp_path):
    rows, cases = _rows(("negative", "a", "retry", "retry", "constructed"),
                        ("independent", "d", "pass", "retry"))
    for x in rows:
        x.update(why="w", findings="f", provisional=False, cause_class="unlabelled")
    asked = {}

    def fake(sets, **kw):
        asked.update(sets=sets, **kw)
        return rows, cases

    monkeypatch.setattr(CC, "calibrate_sets", fake)
    monkeypatch.setattr(CC, "record_path", lambda: tmp_path / "rc.jsonl")
    rc = RT.main(["calibrate", "--set", "negative", "--set", "independent", "--record"])
    out = capsys.readouterr().out
    assert asked["sets"] == ["negative", "independent"] and asked["only"] is None
    assert rc == 1, "a disagreement still exits 1"
    assert "[PASS] negative/a" in out and "[FAIL] independent/d" in out
    assert ("false met 0/1 (95% Wilson 0%–79%); false refusal 1/1 (95% Wilson 21%–100%)"
            in out)
    assert out.strip().splitlines()[-1] == "1/2 agree"
    assert len(CC.read_records(tmp_path / "rc.jsonl")) == 1


def _stub_no_set_run(monkeypatch, tmp_path, causes):
    """The whole `calibrate --record` route minus the grader: three graded rows and the
    fixtures they came from, whose `cause_class` values are `causes`, with the record
    file redirected into `tmp_path`. `causes=None` leaves the fixture directory empty.
    Returns the list the stub appends to, so a test can say whether the grader was
    reached at all."""
    rows, cases = _rows(("labelled", "a", "retry", "retry"),
                        ("labelled", "b", "retry", "pass"),
                        ("labelled", "c", "pass", "pass"))
    if causes is None:
        rows, cases = [], []
    else:
        for r, c, cause in zip(rows, cases, causes):
            r["cause_class"] = cause
            c["cause_class"] = cause
    for r in rows:
        r.update(why="w", findings="f", provisional=False)
    asked = []

    def fake_calibrate(**kw):
        asked.append(kw)
        return list(rows)

    monkeypatch.setattr(RT, "calibrate", fake_calibrate)
    monkeypatch.setattr(RT, "load_fixtures", lambda *a, **kw: list(cases))
    monkeypatch.setattr(CC, "record_path", lambda: tmp_path / "rc.jsonl")
    return asked


def test_record_without_a_set_records_the_cause_labelled_fixtures(monkeypatch, capsys, tmp_path):
    """#4887: the top-level fixtures are the labelled set, so this records them.

    The old node asserted this route exits 2 on `--record needs --set`. That guard was
    wrong on both counts — the fixtures are 16, not four, and all 16 carry a cause class
    from the corpus — and it left the only route that grades these cases with no way to
    write a trend row."""
    asked = _stub_no_set_run(
        monkeypatch, tmp_path, ["grader_defect", "real_unmet_work", "unknown"])
    rc = RT.main(["calibrate", "--record"])
    out = capsys.readouterr().out
    assert len(asked) == 1, "the run graded its cases once"
    assert rc == 1, "a disagreement still exits 1"
    recs = CC.read_records(tmp_path / "rc.jsonl", include_partial=True)
    assert len(recs) == 1, "one row per run"
    assert recs[0]["sets"] == [CC.TOP_LEVEL_SET] and recs[0]["partial"] is False
    assert (recs[0]["cases"], recs[0]["agree"]) == (3, 2)
    assert recs[0]["by_cause"] == {
        "grader_defect": {"ok": 1, "n": 1},
        "real_unmet_work": {"ok": 0, "n": 1},
        "unknown": {"ok": 1, "n": 1}}
    assert recs[0]["verdicts"] == {"labelled/a": "retry", "labelled/b": "pass",
                                   "labelled/c": "pass"}
    # The recorded line lands below the per-cause lines it stores and above the
    # aggregate, which is still the last line out and still the only thing the exit code
    # is computed from.
    lines = [l for l in out.splitlines() if l.strip()]
    rec = next(i for i, l in enumerate(lines) if l.startswith("recorded → "))
    assert lines.index("cause grader_defect: 1/1 agree") < rec, "printed after the record"
    assert lines[rec + 1] == "2/3 agree"
    assert out.strip().splitlines()[-1] == "2/3 agree"


def test_record_without_a_set_is_refused_when_a_case_is_not_cause_labelled(monkeypatch, capsys,
                                                                           tmp_path):
    """The guard keeps its purpose after the widening: a row in
    `review_calibration.jsonl` is read by the scorecard as a measurement over a labelled
    corpus, so an unlabelled cause, a cause outside the fixed six, or no case at all all
    refuse. Each refuses before the grader is reached, because the cause is on the
    fixture."""
    for causes, named in ((["grader_defect", "unlabelled", "real_unmet_work"], "unlabelled"),
                          (["grader_defect", "graded_wrong_input", "invented_cause"],
                           "invented_cause"),
                          (None, "empty run")):
        asked = _stub_no_set_run(monkeypatch, tmp_path, causes)
        with pytest.raises(SystemExit) as exc:
            RT.main(["calibrate", "--record"])
        err = capsys.readouterr().err
        assert exc.value.code == 2, f"{named}: expected exit 2, got {exc.value.code}"
        assert named in err, f"{named}: the reason is not on stderr: {err!r}"
        assert asked == [], f"{named}: graded anyway"
    assert not (tmp_path / "rc.jsonl").exists(), "a refused run wrote a row"


def test_scorecard_row_24_reads_unmeasured_without_a_recorded_run_and_never_zero(monkeypatch):
    from scripts.automod import scorecard as SC
    monkeypatch.setattr(calibration_cases_module(), "scorecard_reading",
                        lambda **_: {"measured": False, "runs": 0})
    assert SC._grader_error(0.0) == {"measured": False, "runs": 0}
    line = SC._render_grader_error({"grader_error": {"measured": False}})
    assert line.startswith("| 24 | grader error") and "unmeasured, not zero" in line
    assert SC._render_grader_error({}).startswith("| 24 | grader error")


def calibration_cases_module():
    from scripts.automod import calibration_cases
    return calibration_cases
