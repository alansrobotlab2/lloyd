"""Gate mechanics: the ladder, its short-circuit, and its fail-closed rule.

The property worth the most here is `test_a_rung_that_errors_is_a_failed_rung`.
With no human review tier, a rung that raises and is read as "didn't fail"
would silently remove a check from the only thing standing between a proposal
and production.
"""

from __future__ import annotations

import os
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.automod import frontend_layout as FL
from scripts.automod import gate as G
from scripts.automod.layout_fixture import API_STUB


# ---------------------------------------------------------------------------
# pytest summary parsing — table-driven on real lines
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("line,expect", [
    ("1247 passed, 3 xfailed, 16 warnings in 33.41s",
     {"passed": 1247, "xfailed": 3, "failed": 0, "errors": 0}),
    ("5 failed, 1105 passed in 29.60s",
     {"passed": 1105, "failed": 5}),
    ("collected 1250 items\n\n1247 passed, 3 xfailed in 30.20s",
     {"collected": 1250, "passed": 1247}),
    ("2 errors in 1.20s", {"errors": 2}),
    ("no tests ran in 0.01s", {"passed": 0, "collected": 0}),
])
def test_pytest_summary_parsing(line, expect):
    got = G._parse_pytest_summary(line)
    for k, v in expect.items():
        assert got[k] == v, f"{k}: {got}"


def test_collected_falls_back_to_the_sum_when_absent():
    got = G._parse_pytest_summary("1247 passed, 3 xfailed in 30s")
    assert got["collected"] == 1250


# ---------------------------------------------------------------------------
# Ladder mechanics
# ---------------------------------------------------------------------------

class _StubGate(G.Gate):
    """Gate with the rungs replaced by scripted outcomes."""

    def __init__(self, outcomes):
        self.round_id = "SM_TEST"
        self.report = G.GateReport(round_id="SM_TEST", base="a" * 40, head="b" * 40)
        self.outcomes = outcomes
        self.called: list[str] = []
        self.skip_smoke = False
        self._canary = None

    def _make(self, name):
        def rung():
            self.called.append(name)
            outcome = self.outcomes[name]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return rung

    def run(self):
        for name in RUNGS:
            if not self._rung(name, self._make(name)):
                self.report.ok = False
                return self.report
        self.report.ok = True
        return self.report


# The ladder, in order. `review` sits after `tests` (it trusts a green tree)
# and before `venv` (a refusal saves the build, the boot, the smoke).
# `prompt_surface` sits after `tests` and before `review`: after, so a broken
# tree fails first and cheaply; before, because a behavioural regression in
# what the model is TOLD is a fact the reviewer should be able to see.
# `vet` sits immediately behind `preflight`: it reads the same two things the
# scope check just enumerated (the resolved base, the changed-path list), costs
# about as much, and is the only rung that judges the change set itself instead
# of the behaviour it produces — so it runs before anything executes the
# candidate. It is observe-only (#679): it records, it never fails.
# `prose_consumers` sits immediately behind `pyright` (#3538): it asks the same
# two trees the same question — what did this round retire — and gets the answer
# pyright cannot, because the consumers it looks for are prose outside the code
# tree. It is observe-only like the three rungs beside it.
# `recovery` sits immediately behind `code_rules` (#3930) for the reason `vet` is
# there: it reads what preflight resolved (the changed-path list) plus a read-only
# witness of the live state that list reaches, costs about as much, and is the
# fifth observe-only rung — it records whether the round is undoable and refuses
# nothing, because its honest verdict until the apply-and-unwind rehearsal exists
# is `unevaluated`.
RUNGS = ("preflight", "vet", "code_rules", "recovery", "static", "pyright",
         "prose_consumers", "frontend", "tests", "prompt_surface",
         "review", "venv", "judgment_replay", "canary_boot", "canary_smoke", "drill")
ALL_PASS = {n: (True, "ok", {}) for n in RUNGS}


def test_all_rungs_passing_is_a_pass(monkeypatch, tmp_path):
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    g = _StubGate(dict(ALL_PASS))
    assert g.run().ok
    assert len(g.called) == len(RUNGS)


def test_the_stub_ladder_is_the_real_ladder(monkeypatch):
    """The stub above is only a test of the gate while it lists the rungs the
    gate actually runs, in the order it runs them."""
    names: list[str] = []
    g = G.Gate("SM_TEST_LADDER", Path(__file__).resolve().parent.parent, "HEAD")
    monkeypatch.setattr(g, "_rung", lambda name, fn: names.append(name) or True)
    g.run()
    assert tuple(names) == RUNGS


def test_a_failing_rung_short_circuits_the_expensive_ones(monkeypatch):
    """An import error must cost 3 seconds, not a full canary boot.

    `vet` is in the called list because #679's clause 5 puts it on every round
    immediately behind `preflight`, which is before anything executes the
    candidate: an emptied file or a stray blob is reported even on a tree that
    then fails `static`. `recovery` is there for the same reason (#3930): a round
    that cannot be undone is worth knowing about even when its build is broken,
    and it reads nothing the failing `static` rung had to run first.
    """
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    outcomes = dict(ALL_PASS)
    outcomes["static"] = (False, "import smoke failed", {})
    g = _StubGate(outcomes)
    report = g.run()
    assert not report.ok
    assert g.called == ["preflight", "vet", "code_rules", "recovery", "static"]
    assert "canary_boot" not in g.called


def test_a_rung_that_errors_is_a_failed_rung(monkeypatch):
    """Fail closed. A raising rung must never read as 'didn't fail'."""
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    outcomes = dict(ALL_PASS)
    outcomes["tests"] = RuntimeError("subprocess exploded")
    g = _StubGate(outcomes)
    report = g.run()
    assert not report.ok
    failed = [r for r in report.rungs if not r.ok]
    assert failed[0].name == "tests"
    assert "RuntimeError" in failed[0].detail
    assert "venv" not in g.called


def test_every_rung_result_is_recorded_even_on_success(monkeypatch):
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    g = _StubGate(dict(ALL_PASS))
    report = g.run()
    assert [r.name for r in report.rungs] == list(RUNGS)
    assert all(r.seconds >= 0 for r in report.rungs)


def test_the_report_serializes_for_the_round_log(monkeypatch):
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    g = _StubGate(dict(ALL_PASS))
    d = g.run().to_dict()
    assert d["ok"] is True and len(d["rungs"]) == len(RUNGS)
    assert set(d) >= {"round_id", "base", "head", "ok", "rungs", "changed_paths"}


def test_a_tests_pass_carries_its_pre_existing_failures_onto_the_ledger(monkeypatch):
    """The event, not only `gate.json`: the scorecard counts red-tree passes
    and the next round is told which ids are not its own, long after the round
    dir is gone. Lists are capped; `external_blocker` is not written."""
    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, *a, **k: events.append(e))
    ids = [f"tests/test_x.py::t{i}" for i in range(60)]
    outcomes = dict(ALL_PASS)
    outcomes["tests"] = (True, "tests pass on this diff", {
        "pre_existing_failures": ids, "flaky_node_ids": ["tests/test_y.py::f"],
        "red_tree_item": 1500})
    assert _StubGate(outcomes).run().ok
    ev = next(e for e in events if e["rung"] == "tests")
    assert ev["pre_existing_failures"] == ids[:50]
    assert ev["flaky_node_ids"] == ["tests/test_y.py::f"]
    assert ev["red_tree_item"] == 1500
    assert "external_blocker" not in ev


def test_a_failing_tests_rung_puts_the_blamed_ids_on_the_ledger_event(monkeypatch):
    """#2726: the event is the half that outlives the round dir — `gate.json` is
    copied by the landing and deleted with the worktree, which is the reason the
    runner copies these keys at all — and for a FAILING `tests` rung it copied
    only the ids the rung does NOT blame. Both `event=gate`/`rung=tests` rows for
    round SM_20261014_233144 in `promotions.jsonl` are exactly 500 characters,
    carry neither the attribution phrase nor either of the two nodes that round
    broke, and one of them carries no node-list key at all.

    The counterfactual to `test_a_tests_pass_carries_its_pre_existing_failures_onto_the_ledger`
    above, which is the same mechanism on the pass side.
    """
    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, *a, **k: events.append(e))
    blamed = ["tests/test_architecture_coverage_doc_claims.py::test_a_route_is_listed",
              "tests/test_architecture_coverage_doc_claims.py::test_a_tool_is_listed"]
    outcomes = dict(ALL_PASS)
    outcomes["tests"] = (False, f"all 2 failure(s) are new in this round ({', '.join(blamed)})", {
        "new_failures": blamed,
        "failed_node_ids": blamed + ["tests/test_pre.py::test_already_broken"],
        "pre_existing_failures": ["tests/test_pre.py::test_already_broken"],
        "parallel_only_failures": [f"tests/test_x.py::t{i}" for i in range(60)]})
    assert not _StubGate(outcomes).run().ok
    ev = next(e for e in events if e["rung"] == "tests")
    assert ev["ok"] is False
    assert ev["new_failures"] == blamed, "the blamed ids ride the event, not just gate.json"
    assert ev["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"]
    # `parallel_only_failures` is a load fact, not a blame, and 60 ids do not
    # belong in the ledger: it stays in the report's `data`.
    assert "parallel_only_failures" not in ev


def test_a_skipped_optional_rung_writes_no_ledger_row_but_stays_in_the_report(monkeypatch):
    """~1,900 zero-second rows a week said only "not this round". `gate.json`
    keeps every rung; the ledger keeps what something reads — and `drill` is
    always written, skipped or not, because a full pass is keyed on it
    (`backlog._last_gate_per_round`, `gate_passed_unlanded_rounds`)."""
    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, *a, **k: events.append(e))
    outcomes = dict(ALL_PASS)
    for name in ("frontend", "prompt_surface", "venv", "canary_smoke", "drill", "review"):
        outcomes[name] = (True, "skipped", {"skipped": True})
    report = _StubGate(outcomes).run()
    assert report.ok and [r.name for r in report.rungs] == list(RUNGS)
    written = [e["rung"] for e in events]
    for quiet in ("frontend", "prompt_surface", "venv", "canary_smoke"):
        assert quiet not in written, quiet
    assert "drill" in written and next(e for e in events if e["rung"] == "drill")["skipped"] is True
    assert "review" in written, "only the four optional rungs go quiet"
    # A rung that RAN is written as always.
    outcomes["frontend"] = (True, "tsc delta 0, vite build ok", {})
    events.clear()
    _StubGate(outcomes).run()
    assert "frontend" in [e["rung"] for e in events]


# ---------------------------------------------------------------------------
# Preflight guards against a real repo
# ---------------------------------------------------------------------------

def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=False)


@pytest.fixture()
def live_repo(tmp_path):
    r = tmp_path / "live"
    (r / "app").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "app" / "m.py").write_text("V = 1\n", encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r


@pytest.fixture(autouse=True)
def _private_red_set(tmp_path, monkeypatch):
    """Each test its own per-base red set. Two throwaway repos committed in the
    same second by the same author have the same base sha, and a red set one
    test recorded would skip another's base probe."""
    monkeypatch.setattr(G.S, "RED_SET_PATH", tmp_path / "red_set.json")


def _small_floors(monkeypatch):
    """The whole-suite floors, scaled to a two-test throwaway repo. A pass
    with pre-existing failures goes through the same floors as a green one;
    these tests are about attribution, so the floors are lowered, not
    skipped (`test_a_pass_over_pre_existing_failures_still_meets_the_floors`
    is the one that leaves them at production values)."""
    monkeypatch.setattr(G, "PYTEST_MIN_COLLECTED", 1)
    monkeypatch.setattr(G, "PYTEST_MIN_PASSED", 1)


def _gate_for(live, worktree, base, monkeypatch):
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(G.S, "is_halted", lambda: False)
    monkeypatch.setattr(G.S, "is_broken", lambda: False)
    g = G.Gate("SM_T", worktree, base, live_root=live)
    return g


def test_preflight_refuses_when_halted(live_repo, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    g = _gate_for(live_repo, live_repo, base, monkeypatch)
    monkeypatch.setattr(G.S, "is_halted", lambda: True)
    ok, reason, _ = g.rung_preflight()
    assert not ok and "halted" in reason


def test_preflight_refuses_when_the_guardian_is_broken(live_repo, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    g = _gate_for(live_repo, live_repo, base, monkeypatch)
    monkeypatch.setattr(G.S, "is_broken", lambda: True)
    ok, reason, _ = g.rung_preflight()
    assert not ok and "BROKEN" in reason


def test_preflight_refuses_a_no_op_diff(live_repo, tmp_path, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/y", str(wt), base)
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, _ = g.rung_preflight()
    assert not ok and "no changes" in reason


def test_preflight_refuses_a_denied_path(live_repo, tmp_path, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/z", str(wt), base)
    (wt / "config.yaml").write_text("agent: {}\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "touch config")
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, _ = g.rung_preflight()
    assert not ok and "denied" in reason


@pytest.mark.parametrize("edit, bucket", [
    (("# the cap is <= 162 lines", "# the cap is one review's diff"), "comment_only"),
    # 2026-10-05: a value under an allowed key lands in the value lane, and
    # arms the drill the way a protected path does.
    (("cap: 400", "cap: 401"), "config_value"),
    # The loop's own switch stays denied, by key.
    (("enabled: true", "enabled: false"), None),
])
def test_preflight_lands_a_comment_only_config_edit_and_no_other(live_repo, tmp_path,
                                                                 monkeypatch, edit, bucket):
    """Both sides are read from git — the base commit and the round's HEAD."""
    (live_repo / "config.yaml").write_text(
        "arch:\n  # the cap is <= 162 lines\n  cap: 400\nautomod:\n  enabled: true\n",
        encoding="utf-8")
    git(live_repo, "add", "-A")
    git(live_repo, "commit", "-q", "-m", "config")
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/cfg", str(wt), base)
    cfg = wt / "config.yaml"
    cfg.write_text(cfg.read_text().replace(*edit), encoding="utf-8")
    git(wt, "commit", "-q", "-am", "reword")
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, data = g.rung_preflight()
    assert ok is (bucket is not None), reason
    if bucket is None:
        assert "denied" in reason and "not only comments" in reason
        assert "`automod.enabled` is under the denied key `automod.enabled`" in reason
        return
    assert data["buckets"][bucket] == ["config.yaml"]
    # What the drill rung reads back: the recorded preflight buckets, so the
    # value lane buys a drill and the comment lane does not.
    g.report.rungs.append(G.RungResult("preflight", True, reason, 0.0, data))
    armed = G.spec.requires_drill(g.report.changed_paths, buckets=g._preflight_buckets())
    assert armed is (bucket == "config_value"), (bucket, data["buckets"])
    if bucket == "config_value":
        assert "config value change → drill required" in reason, reason


@pytest.mark.parametrize("added, refused", [
    # A block denied WHOLE at the top level, introduced one level down. The path
    # is `automod.guardian`, which sits under no denied prefix — `guardian` is not
    # a dotted prefix of it and neither is `automod.landing` — so before #3472 this
    # came back a value change inside the fence and took the lane that ships it to
    # `main` with a drill as its only witness.
    ("  guardian:\n    enabled: true\n    auto_rollback: true\n", True),
    # The same shape with no denied key in it: the value lane stays open, so the
    # widened fence has not frozen an ordinary config edit.
    ("  observe:\n    sample_rate: 0.1\n", False),
])
def test_preflight_judges_the_keys_inside_an_added_config_block(
    live_repo, tmp_path, monkeypatch, added, refused,
):
    """#3472 clause 3, across the boundary the GATE itself crosses.

    Preflight hands `check_scope` a `contents` callable that reads `config.yaml`
    out of two git revs — `git show <base>:config.yaml` and `git show HEAD:…` in
    `_both_sides` — and that route is what decides whether a denied subtree reaches
    `main`. The differ's own tests reach `check_scope` through a lambda over two
    strings, which proves the rule but not the reading of a real committed pair, so
    this builds a base commit and a round commit in a throwaway repo and stubs
    nothing but the ledger and the halt flags."""
    (live_repo / "config.yaml").write_text(
        "automod:\n  enabled: true\n  gate:\n    floor_lines: 162\n", encoding="utf-8")
    git(live_repo, "add", "-A")
    git(live_repo, "commit", "-q", "-m", "config")
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/added", str(wt), base)
    cfg = wt / "config.yaml"
    cfg.write_text(cfg.read_text() + added, encoding="utf-8")
    git(wt, "commit", "-q", "-am", "add a nested block")
    g = _gate_for(live_repo, wt, base, monkeypatch)

    ok, reason, data = g.rung_preflight()

    buckets = data["buckets"]
    assert ok is not refused, reason
    if refused:
        assert "denied" in reason, reason
        assert "`automod.guardian` is a denied block name (`guardian`)" in reason, reason
        # Not one path of it reaches the value lane: no ship, and no drill armed in
        # its place — the diff is refused outright.
        assert buckets["config_value"] == [] and buckets["comment_only"] == [], buckets
    else:
        assert buckets["config_value"] == ["config.yaml"], buckets


@pytest.mark.parametrize("dirt", ["untracked", "modified"])
def test_preflight_refuses_a_worktree_the_commit_does_not_describe(
        live_repo, tmp_path, monkeypatch, dirt):
    """The gate records `head` and the promoter lands that sha; every rung between
    runs in the working directory. With live HEAD unmoved nothing asked whether
    the two agree, so a module the round wrote and never `git add`ed passed
    `static` and `tests` from disk and was absent from what landed. Base is
    deliberately unmoved here: the rebase path already refused dirt."""
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", f"automod/{dirt}", str(wt), base)
    (wt / "app" / "m.py").write_text("V = 2\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "the committed half")
    if dirt == "untracked":
        (wt / "app" / "helper.py").write_text("H = 1\n", encoding="utf-8")
        named = "app/helper.py"
    else:
        (wt / "app" / "m.py").write_text("V = 3\n", encoding="utf-8")
        named = "app/m.py"
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, data = g.rung_preflight()
    assert not ok and "uncommitted" in reason and named in reason, reason
    assert data["uncommitted"] == [named]
    assert not data.get("external_blocker"), "the round's own state is no exemption"


def test_preflight_does_not_count_an_ignored_file_as_uncommitted(live_repo, tmp_path, monkeypatch):
    (live_repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    git(live_repo, "add", "-A")
    git(live_repo, "commit", "-q", "-m", "ignore caches")
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/ign", str(wt), base)
    (wt / "app" / "m.py").write_text("V = 2\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "ordinary change")
    (wt / "app" / "__pycache__").mkdir()
    (wt / "app" / "__pycache__" / "m.pyc").write_bytes(b"x")
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, _ = g.rung_preflight()
    assert ok, reason


def test_preflight_reads_the_worktree_status_without_taking_the_index_lock(
        live_repo, tmp_path, monkeypatch):
    """The round's own turn may be committing in that worktree while the gate
    reads it: a plain `git status` refreshes the index under `index.lock`, and a
    `git commit` that meets the lock fails. Read-only, it leaves the index as is."""
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/nolock", str(wt), base)
    (wt / "app" / "m.py").write_text("V = 2\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "ordinary change")
    index = Path(git(wt, "rev-parse", "--git-path", "index").stdout.strip())
    index = index if index.is_absolute() else wt / index
    # Same bytes, new stat: a status that may refresh the index rewrites it.
    old = time.time() - 120
    os.utime(wt / "app" / "m.py", (old, old))
    before = index.stat().st_mtime_ns, index.read_bytes()
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, _ = g.rung_preflight()
    assert ok, reason
    assert (index.stat().st_mtime_ns, index.read_bytes()) == before, \
        "preflight rewrote the worktree's index, so it held index.lock"


def test_preflight_accepts_an_in_scope_diff(live_repo, tmp_path, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/ok", str(wt), base)
    (wt / "app" / "m.py").write_text("V = 2\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "ordinary change")
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, data = g.rung_preflight()
    assert ok, reason
    assert g.report.changed_paths == ["app/m.py"]
    assert not data["buckets"]["protected"]


def test_preflight_flags_the_drill_for_a_protected_path(live_repo, tmp_path, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/p", str(wt), base)
    d = wt / "agent-services" / "guardian"
    d.mkdir(parents=True)
    (d / "detect.py").write_text("X = 1\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "touch the guardian")
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, data = g.rung_preflight()
    assert ok and "drill required" in reason
    assert data["buckets"]["protected"]


def test_preflight_refuses_a_merge_commit(live_repo, tmp_path, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    git(live_repo, "checkout", "-q", "-b", "side")
    (live_repo / "app" / "s.py").write_text("S = 1\n", encoding="utf-8")
    git(live_repo, "add", "-A"); git(live_repo, "commit", "-q", "-m", "side")
    git(live_repo, "checkout", "-q", "main")
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/m", str(wt), base)
    (wt / "app" / "m.py").write_text("V = 3\n", encoding="utf-8")
    git(wt, "add", "-A"); git(wt, "commit", "-q", "-m", "wt change")
    git(wt, "merge", "--no-ff", "-q", "-m", "merge side", "side")
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, _ = g.rung_preflight()
    assert not ok and "merge commits" in reason


# ---------------------------------------------------------------------------
# Test-deletion guard
# ---------------------------------------------------------------------------

def test_the_collected_floor_is_a_real_constant():
    """`pytest -q` exits 0 if a round deletes the test that was failing, so the
    floor is not decoration."""
    assert G.PYTEST_MIN_COLLECTED >= 1000


# ---------------------------------------------------------------------------
# Rung `frontend`: tsc as a delta, vite build as a bar
# ---------------------------------------------------------------------------

from collections import Counter


def _frontend_gate(live_repo, tmp_path, monkeypatch, *, changed, head, base, build=(True, "")):
    """A gate over a real worktree with the node tooling replaced: `head` and
    `base` are the tsc findings for the worktree and the live tree."""
    base_sha = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/fe", str(wt), base_sha)
    (live_repo / "web" / "node_modules" / ".bin").mkdir(parents=True, exist_ok=True)
    (live_repo / "web" / "node_modules" / ".bin" / "vite").write_text("#!/bin/sh\n")
    (wt / "web").mkdir(exist_ok=True)
    g = _gate_for(live_repo, wt, base_sha, monkeypatch)
    g.report.changed_paths = list(changed)
    monkeypatch.setattr(G, "_tsc_findings",
                        lambda web, timeout=300: Counter(head if "wt" in str(web) else base))
    monkeypatch.setattr(G, "_vite_build", lambda web, out_dir, timeout=600: build)
    return g, wt


def test_parse_tsc_normalises_positions_and_counts_duplicates():
    text = ("src/a.tsx(10,2): error TS6133: 'x' is declared but its value is never read.\n"
            "src/a.tsx(40,2): error TS6133: 'x' is declared but its value is never read.\n"
            "Found 2 errors in the same file.\n")
    assert G._parse_tsc(text) == Counter({
        "src/a.tsx: error TS6133: 'x' is declared but its value is never read.": 2})


def test_frontend_rung_is_skipped_when_no_frontend_changed(live_repo, tmp_path, monkeypatch):
    g, _ = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["app/m.py"],
                          head={"boom": 1}, base={})
    ok, reason, _ = g.rung_frontend()
    assert ok and "no frontend changed" in reason


def test_frontend_rung_tolerates_pre_existing_tsc_errors(live_repo, tmp_path, monkeypatch):
    """The tree carried three tsc errors the day this rung was written. An
    absolute bar would have been switched off within the hour."""
    old = {"src/EntityGraph.tsx: error TS2322: bad type": 1}
    g, _ = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/x.tsx"],
                          head=old, base=old)
    ok, reason, _ = g.rung_frontend()
    assert ok and "no new errors (1 pre-existing)" in reason and "vite build ok" in reason


def test_frontend_rung_fails_on_a_new_tsc_error(live_repo, tmp_path, monkeypatch):
    old = {"src/EntityGraph.tsx: error TS2322: bad type": 1}
    new = dict(old, **{"src/x.tsx: error TS2304: Cannot find name 'foo'.": 1})
    g, _ = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/x.tsx"],
                          head=new, base=old)
    ok, reason, detail = g.rung_frontend()
    assert not ok and "1 new tsc error" in reason and "TS2304" in reason
    assert detail["new"] == ["src/x.tsx: error TS2304: Cannot find name 'foo'."]


def test_a_second_copy_of_an_existing_error_is_a_new_error(live_repo, tmp_path, monkeypatch):
    key = "src/a.tsx: error TS6133: 'x' is declared but its value is never read."
    g, _ = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/a.tsx"],
                          head={key: 2}, base={key: 1})
    ok, reason, _ = g.rung_frontend()
    assert not ok and "1 new tsc error" in reason


def test_frontend_rung_fails_when_the_build_fails(live_repo, tmp_path, monkeypatch):
    g, _ = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/x.tsx"],
                          head={}, base={}, build=(False, "Could not resolve './missing'"))
    ok, reason, _ = g.rung_frontend()
    assert not ok and "vite build failed" in reason and "missing" in reason


def test_frontend_rung_links_the_live_node_modules_into_the_worktree(live_repo, tmp_path, monkeypatch):
    """636 MB, gitignored, and identical by construction because package.json
    and the lockfile are denied — so the live install is the candidate's."""
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/x.tsx"],
                           head={}, base={})
    assert not (wt / "web" / "node_modules").exists()
    ok, _, _ = g.rung_frontend()
    assert ok
    link = wt / "web" / "node_modules"
    assert link.is_symlink() and link.resolve() == (live_repo / "web" / "node_modules").resolve()


def test_frontend_rung_refuses_when_the_live_tree_has_no_install(live_repo, tmp_path, monkeypatch):
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/x.tsx"],
                           head={}, base={})
    import shutil
    shutil.rmtree(live_repo / "web" / "node_modules")
    ok, reason, _ = g.rung_frontend()
    assert not ok and "npm install" in reason


# ── the runtime probe (#1601): observe-only, and silent about nothing ───────
# `vite build` proves the app COMPILES; it cannot see a component that throws on
# mount, because a production bundle turns that into a browser-side error. The
# rung now loads the build output it just made in a headless browser and RECORDS
# what happened. Three properties these nodes pin, and the middle one is the
# whole point of this increment:
#   - the probe is handed the directory the build just wrote, not `:5173`, whose
#     dev server serves the live tree the diff is not in;
#   - a failing verdict never fails the rung, because the false-block rate is
#     still unmeasured (`vet`'s observe-only precedent, and #623's grade-only one);
#   - anything that stops the probe being OBSERVED is named in the detail, since
#     a check whose absence reads as silence teaches the next reader to trust the
#     absence — the ledger shape #1028 is full of.
# The probe's own detection is tested with a real chromium in
# tests/test_automod_frontend_probe.py; what is stubbed here is the rung's wiring
# around a verdict, plus the two skip paths, which run through the real
# `frontend_probe.run()` and need no browser to be described.

def _probe_verdict(ok=True, checks=(), **extra):
    v = {"ok": ok, "checks": list(checks), "metrics": {"root_children": 2,
                                                       "body_text_length": 412}}
    v.update(extra)
    return v


def _fake_build(marker="<html>built</html>"):
    """A `_vite_build` stand-in that writes into the outDir it is handed, so a
    test can see WHICH directory the rung considers the build output. It writes a
    script as well as the shell, because `frontend_probe` refuses to probe an
    output with neither — that check is the build lying about its output, and a
    test that tripped it would be measuring the wrong skip reason."""
    def build(web, out_dir, timeout=600):
        (out_dir / "index.html").write_text(marker)
        (out_dir / "bundle.js").write_text("console.log('built')\n")
        return True, ""
    return build


def test_the_rung_probes_the_build_it_just_made_and_records_a_failing_verdict_without_failing(
        live_repo, tmp_path, monkeypatch):
    """Clause 4: with a `web/` path changed the rung probes the build output,
    puts the verdict in the detail and the audit record, and still PASSES — an
    unmeasured false-block rate is not worth a stalled landing. The recorded
    directory is the one the fake build wrote into, which is the assertion that
    rules out a probe pointed at something else."""
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/App.tsx"],
                           head={}, base={})
    monkeypatch.setattr(G, "_vite_build", _fake_build())
    # What the probe could see AT CALL TIME. The rung `rmtree`s the build dir in
    # its own `finally`, so an assertion on the path AFTER `rung_frontend()`
    # returns can only ever prove a string was passed; the substance of clause 4 is
    # that the probe runs while that directory still holds the build. An outDir
    # handed over empty is a probe silently checking nothing, and it reads exactly
    # like a pass — which is the shape this round was most likely to introduce.
    seen: list = []

    def fake_probe(built_dir):
        d = Path(built_dir)
        seen.append({"had_index": (d / "index.html").exists(),
                     "had_asset": any(x.suffix in (".js", ".css")
                                      for x in d.rglob("*") if x.is_file())})
        return _probe_verdict(ok=False, checks=[{
            "check": "console-error",
            "problem": "a console error was logged: TypeError: boom in App",
            "screenshot": "/tmp/state/frontend_probe/broken.png"}])
    monkeypatch.setattr(g, "_frontend_probe",
                        lambda d, changed_web=None: fake_probe(d))
    ok, detail, res = g.rung_frontend()
    assert ok, "observe-only: a failing probe must never refuse the round"
    assert len(seen) == 1, seen
    assert seen[0]["had_index"] and seen[0]["had_asset"], (
        "the probe must receive the build output the rung just produced, while it "
        "still exists — not a path to a directory already cleaned up", seen)
    assert "probe FAILED: 1 check(s) [console-error]" in detail, detail
    assert "boom in App" in detail, "the evidence text belongs in the rung detail too"
    assert res["probe"]["ok"] is False and res["probe"]["checks"][0]["check"] == "console-error"


# ── the layout leg (#2130): the same observe-only contract, one level down ───
# `frontend_probe` proves the build RUNS. It watches load status, the DOM, the
# console and pageerrors, so a stylesheet that is served with a 200 and whose rule
# no longer matches the node it used to style passes it cleanly — the canary's own
# artifact records that seed as `blind` with `"checks": []`. The layout leg is the
# channel for that class, and it inherits the rung's contract in full. What these
# nodes stub is the two heavy modules (`frontend_probe.run`, `frontend_layout.run`)
# around the rung's REAL `_frontend_probe`, because the property under test is what
# the rung does with a verdict, not how a browser measures a box.

def _layout_report(*, checks=(), captured=True, baseline="absent",
                 round_id="SM_T", **extra):
    """A `frontend_layout.run` report: enough shape for the rung's own logic.

    Built through `FL.fingerprint`/`fingerprint_of` rather than written as a dict
    literal, because the rung reads keys off it (`fingerprint`, `checks`,
    `skipped`): a literal that drifted from the real return shape would let the
    rung's baseline call pass on a document the leg never produces.
    """
    view = FL.fingerprint_of(
        {"width": 1280, "sections": [{"head": h, "cw": 728, "sw": 728,
                                      "overflow": 0, "tag": "panel",
                                      "tags": ["panel"], "kidsTotal": 2,
                                      "panels": [["p", 340, 340]], "pills": [],
                                      "clipped": []}
                                     for h in ("System", "Services", "Tokens",
                                               "vLLM engines", "Lloyd agent",
                                               "Subagents & background tasks",
                                               "Automation & work")]},
        width=1280)
    report = {"captured": captured, "widths": [1280], "sections_compared": 7,
              "baseline": baseline, "checks": list(checks), "skipped": "",
              "no_verdict": [], "fingerprint": None if not captured else
              FL.fingerprint({"1280": view}, round_id=round_id)}
    report.update(extra)
    return report


def _layout_check(section="Tokens", attribution="UNTOUCHED"):
    return {"check": f"layout-changed:{section}", "ok": False,
            "section": section, "attribution": attribution,
            "detail": f"layout-changed:{section}: MOVED at 1280px "
                      f"(fields: cw) — section NOT in the round's diff",
            "delta": {"1280": {"cw": {"was": 728, "now": 700}}}}


def _layout_rung(live_repo, tmp_path, monkeypatch, *, probe_verdict, layout):
    """A frontend rung over a fake build, with the two browsers stubbed out and the
    state dir redirected so the leg's artifacts land somewhere throwaway."""
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=["web/src/App.tsx"], head={}, base={})
    monkeypatch.setattr(G, "_vite_build", _fake_build())
    monkeypatch.setattr(G.S, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(G._fe_probe, "run", lambda *a, **k: probe_verdict)
    monkeypatch.setattr(G._fe_layout, "run", lambda *a, **k: layout)
    return g, wt


def test_a_failing_layout_check_is_reported_in_the_detail_and_never_refuses_the_rung(
        live_repo, tmp_path, monkeypatch):
    """Clause 5 of #2130, in both directions it has to hold.

    A layout check that fires is *reported* — named, with its section and its
    attribution, in the rung's own detail line and in the verdict the ledger row
    carries — and the rung stays green. "Whatever the diff" is the half that is easy
    to get wrong by accident: an exception escaping the leg would land in the
    rung-level `except`, which returns `False`, so a broken layout TOOL would block
    a landing on layout through the back door while the checks themselves were
    correctly advisory. That is a separate node below.
    """
    layout = _layout_report(checks=[_layout_check("Tokens")], baseline="compared")
    g, wt = _layout_rung(live_repo, tmp_path, monkeypatch,
                         probe_verdict=_probe_verdict(), layout=layout)
    ok, detail, res = g.rung_frontend()
    assert ok, "record-only: a moved section is a finding, not a refusal"
    assert "LAYOUT MOVED 1 section(s) [Tokens UNTOUCHED" in detail, detail
    assert "1 UNTOUCHED" in detail, "the ripple count is the line's point\n" + detail
    laid = res["probe"]["layout"]["checks"][0]
    assert laid["attribution"] == "UNTOUCHED" and laid["section"] == "Tokens", laid
    assert "probe ok" in detail, "the load probe's own line is not displaced"


def test_a_layout_leg_that_raises_is_a_named_no_capture_and_never_refuses_the_rung(
        live_repo, tmp_path, monkeypatch):
    """The leg crashing is an OBSERVATION that did not happen, named as such.

    The rung's outer `except` returns False, so without the leg's own guard a
    playwright bug, a font that failed to load, or a bad baseline file would fail a
    landing whose diff is fine — an instrument blocking on its own health. And the
    skip has to be *in the detail*: a rung that says "frontend ok" over a leg that
    never ran is the silence #1028's ledger is full of.
    """
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=["web/src/App.tsx"], head={}, base={})
    monkeypatch.setattr(G, "_vite_build", _fake_build())
    monkeypatch.setattr(G.S, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(G._fe_probe, "run", lambda *a, **k: _probe_verdict())

    def explode(*a, **k):
        raise RuntimeError("chromium vanished")
    monkeypatch.setattr(G._fe_layout, "run", explode)
    ok, detail, res = g.rung_frontend()
    assert ok, "a broken instrument is not a broken frontend"
    assert "LAYOUT SKIPPED" in detail, detail
    assert "chromium vanished" in detail, "the reason belongs in the line"
    assert res["probe"]["layout"]["captured"] is False
    assert res["probe"]["layout"]["checks"] == [], (
        "a leg that did not run reports no verdicts, neither good nor bad")


def test_a_clean_landing_blesses_the_fingerprint_it_just_measured(
        live_repo, tmp_path, monkeypatch):
    """The pass edge of the bless rule, taken from the rung rather than from
    `maybe_advance` in isolation.

    This is the seam the whole design turns on: `maybe_advance` refuses on a failed
    report on its own, but the authority to bless is the rung's, because the rung is
    the only place that knows the load probe passed as well. Get that wiring backwards
    and the first broken landing re-blesses the baseline to its own broken layout,
    which erases the leg silently: every later round then compares against the break
    and reports the page clean.
    """
    g, wt = _layout_rung(live_repo, tmp_path, monkeypatch,
                         probe_verdict=_probe_verdict(), layout=_layout_report())
    ok, detail, res = g.rung_frontend()
    assert ok
    assert res["probe"]["layout"]["baseline_held"] == "", (
        "an empty hold reason is the one outcome that means it stored", res)
    stored = tmp_path / "state" / "frontend_layout" / "baseline.json"
    assert stored.exists(), "a clean landing blesses the baseline it just measured"
    assert json.loads(stored.read_text())["round_id"] == "SM_T"
    assert (tmp_path / "state" / "frontend_layout" / "SM_T.json").exists(), (
        "and the verdict itself is in the state dir, beside the probe's own records")
    assert not list(wt.rglob("*.layout.json")) and not list(wt.rglob("baseline.json")), (
        "no artifact of the leg lands in the tree under review")


def test_a_landing_whose_load_probe_failed_holds_the_baseline_and_says_so(
        live_repo, tmp_path, monkeypatch):
    """The fail edge, and the reason the rung's own green is not the trigger.

    The load probe is observe-only, so this rung PASSES while its probe reports a
    console error — which is precisely why the bless cannot key off the rung's `ok`.
    A landing that failed a frontend check must not advance the truth the next round
    is compared against, and the hold has to be a stated reason in the ledger row: an
    absent file proves nothing about intent.
    """
    g, wt = _layout_rung(live_repo, tmp_path, monkeypatch,
                         probe_verdict=_probe_verdict(ok=False, checks=[
                             {"check": "console-error",
                              "problem": "a console error was logged: boom"}]),
                         layout=_layout_report())
    ok, detail, res = g.rung_frontend()
    assert ok, "observe-only all the way down: a failing probe is not a refusal"
    assert "probe FAILED: 1 check(s)" in detail, detail
    assert res["probe"]["layout"]["baseline_held"].startswith("held:"), res
    assert "other checks did not pass" in res["probe"]["layout"]["baseline_held"]
    assert not (tmp_path / "state" / "frontend_layout" / "baseline.json").exists(), (
        "the failed landing stored nothing, so the previous baseline still stands")


# ── #2327: the rung's probe has to load the same document the leg fingerprints ─
#
# `maybe_advance` holds the baseline whenever the load probe did not pass
# (`advanced=bool(verdict.get("ok"))`), and the probe as wired until now was
# handed no API stub — so it loaded `Dashboard unavailable:` and reported
# `ok: false` on a build with nothing wrong with it. The six artifacts under
# `frontend_layout/` all read `baseline: "absent"`, and
# `SM_20261006_161018.json` says why: `baseline_held: "held: the frontend rung's
# other checks did not pass"` with `checks: []` and `captured: true`. The leg was
# measuring a populated dashboard two lines away (`FP.serve_build(out_dir,
# api_stub=API_STUB)`) while the probe beside it measured a hollow one. These two
# nodes pin the two halves of that: the same frozen fixture going into the probe,
# and the bless edge that only opens when the probe comes back green.

def test_the_rungs_load_probe_is_handed_the_legs_own_frozen_fixture(
        live_repo, tmp_path, monkeypatch):
    """Clause 2: the `frontend_probe.run` call made by `_frontend_probe` carries
    `api_stub=layout_fixture.API_STUB`, so the rung's probe and the layout leg load
    the same document.

    Identity, not equality: `is` is what says the probe was handed the one frozen
    snapshot rather than a copy of it that a later edit could move apart from the
    leg's. A stub that merely LOOKS like the leg's would let the two drift, which
    is the asymmetry this item exists to close.
    """
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/App.tsx"],
                           head={}, base={})
    monkeypatch.setattr(G, "_vite_build", _fake_build())
    monkeypatch.setattr(G.S, "STATE_DIR", tmp_path / "state")
    seen: dict = {}

    def fake_probe_run(built_dir, **kw):
        seen.update(kw)
        seen["built_dir"] = Path(built_dir)
        return _probe_verdict()

    monkeypatch.setattr(G._fe_probe, "run", fake_probe_run)
    monkeypatch.setattr(G._fe_layout, "run", lambda *a, **k: _layout_report())
    ok, detail, res = g.rung_frontend()
    assert ok, detail
    assert "built_dir" in seen, "the rung never probed the build it just made"
    assert "api_stub" in seen, (
        "the rung probes with no API stub, so its page is the shell and its verdict "
        "is `Dashboard unavailable:` — the state that held the baseline for six rounds")
    assert seen["api_stub"] is API_STUB, (
        "the rung's probe must load the frozen fixture itself, not a look-alike")
    assert seen["api_stub"] is G._fe_layout.API_STUB, (
        "the leg's own default is where the probe's stub has to come from, or the "
        "two checks are reading two different pages")


def _dashboard_view(width: int = 1280):
    """One width's capture, built by the leg's own projection so the numbers below
    are the leg's, not a literal that could drift from what it returns."""
    return FL.fingerprint_of(
        {"pageOverflow": 0,
         "sections": [{"head": h, "cw": 728, "sw": 728, "overflow": 0,
                       "tag": "panel", "tags": ["panel"], "kidsTotal": 2,
                       "panels": [["p", 340, 340]], "pills": [], "clipped": []}
                      for h in ("System", "Services", "Tokens", "vLLM engines",
                                "Lloyd agent", "Subagents & background tasks",
                                "Automation & work")]},
        width=width)


def test_the_first_green_landing_blesses_the_baseline_the_next_round_reads(
        live_repo, tmp_path, monkeypatch):
    """Clause 5: the bless edge end to end, through the rung.

    Only two things are stubbed here — the browser (`capture_build`) and the load
    probe's verdict. `frontend_layout.run` is the REAL leg, so `baseline:` in the
    second round's report is the leg's own reading of the file the first round
    stored, not a value a mock was handed; and the file it reads is written by the
    real `store_baseline` behind the real `maybe_advance`. That chain is the item:
    an `ok` from the probe is the only thing that has ever stood between a green
    frontend landing and a baseline, and while the probe was red on a hollow page
    nothing downstream of it could run.
    """
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/App.tsx"],
                           head={}, base={})
    monkeypatch.setattr(G, "_vite_build", _fake_build())
    monkeypatch.setattr(G.S, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(G._fe_probe, "run", lambda *a, **k: _probe_verdict())
    monkeypatch.setattr(G._fe_layout, "capture_build",
                        lambda out_dir, **kw: {"views": {"1280": _dashboard_view()}})
    baseline = tmp_path / "state" / "frontend_layout" / "baseline.json"
    assert not baseline.exists(), "the state dir starts with no baseline, as every round to date"

    ok1, detail1, res1 = g.rung_frontend()
    assert ok1, detail1
    assert res1["probe"]["layout"]["baseline"] == "absent", res1["probe"]["layout"]
    assert res1["probe"]["layout"]["baseline_held"] == "", (
        "a green probe plus a clean capture is the one combination that stores", res1)
    assert baseline.is_file(), "the fingerprint was not stored at the leg's baseline path"
    assert FL.baseline_path() == baseline, (
        "the rung wrote somewhere the next round will not read")
    assert json.loads(baseline.read_text())["round_id"] == "SM_T"
    assert "LAYOUT BASELINE ABSENT" in detail1, detail1

    ok2, detail2, res2 = g.rung_frontend()
    assert ok2, detail2
    assert res2["probe"]["layout"]["baseline"] == "present", (
        "the round after a bless must read a baseline, or the leg has no comparator",
        res2["probe"]["layout"])
    assert res2["probe"]["layout"]["baseline_held"] == "", res2["probe"]["layout"]
    assert res2["probe"]["layout"]["sections_compared"] == 7, res2["probe"]["layout"]
    assert "LAYOUT ok (7 section(s) stable" in detail2, detail2


def test_the_rung_records_a_healthy_probe_verdict_in_the_detail(live_repo, tmp_path, monkeypatch):
    """The same path with a clean verdict: `probe ok` and the metrics, so a green
    line says what was checked rather than being indistinguishable from a probe
    that never ran."""
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/App.tsx"],
                           head={}, base={})
    monkeypatch.setattr(G, "_vite_build", _fake_build())
    monkeypatch.setattr(g, "_frontend_probe",
                        lambda d, changed_web=None: _probe_verdict())
    ok, detail, res = g.rung_frontend()
    assert ok and "probe ok (2 root children, 412 chars of text" in detail, detail
    assert res["probe"]["ok"] is True and res["probe"]["checks"] == []


def test_the_rung_runs_no_probe_and_keeps_the_recorded_skip_without_a_web_change(
        live_repo, tmp_path, monkeypatch):
    """Clause 4, second half: the probe costs a browser launch, so a round that
    touched no frontend file must not pay it — and the rung's existing named
    `SKIPPED` record has to survive, not become an empty pass."""
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["app/router.py"],
                           head={}, base={})
    def explode(*_a, **_k):
        raise AssertionError("a non-frontend round must not launch a probe")
    monkeypatch.setattr(g, "_frontend_probe", explode)
    monkeypatch.setattr(G, "_vite_build", explode)
    ok, detail, res = g.rung_frontend()
    # The skip the rung already recorded is kept verbatim — `"no frontend changed"`
    # with `{"skipped": True, "reason": "no frontend path"}` — and the probe's word
    # appears nowhere in it. 93 rounds ran this rung non-skipped and the rest land
    # on the strength of that skip reading as honest; a probe that decorated it
    # would make an unexamined landing look examined.
    #
    # #3770 clause 3 renamed the reason from "no web/ path" to "no frontend path" because
    # this branch now asks `G.frontend_changed(...)`, which also admits the two granted
    # chrome-extension paths; the OLD string would have made the skip claim a measurement it
    # never took. What is kept is the shape: a skipped rung still says so, in words that
    # match what was actually compared.
    assert (ok and res.get("skipped") is True
            and res.get("reason") == "no frontend path"), res
    assert detail == "no frontend changed", detail
    assert "probe" not in detail.lower(), detail


def test_an_unprobeable_build_output_is_a_named_skip_from_the_real_probe(
        live_repo, tmp_path, monkeypatch):
    """Clause 5, through the real seam: nothing is stubbed below the rung except
    the build, and the build's own output is empty — the case where `vite build`
    exited 0 and left no `index.html`. The rung passes (the build is green and
    that is what it gates) and says out loud that it could not look."""
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/App.tsx"],
                           head={}, base={})
    monkeypatch.setattr(G, "_vite_build", lambda web, out_dir, timeout=600: (True, ""))
    ok, detail, res = g.rung_frontend()
    assert ok, "an unobservable probe is a skip, never a refusal"
    assert "probe SKIPPED (no build output" in detail or "index.html" in detail, detail
    assert res["probe"]["skipped"], res


def test_a_missing_chromium_is_a_named_probe_skip_and_the_rung_passes(
        live_repo, tmp_path, monkeypatch):
    """Clause 5, the other reason: the build is real, the browser is not. The
    skip must name the browser and its path, because "the box lost chromium" and
    "the build is broken" are different failures told apart at different layers —
    and neither may read as a verified frontend."""
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/App.tsx"],
                           head={}, base={})
    monkeypatch.setattr(G, "_vite_build", _fake_build())
    (tmp_path / "index.html")  # build stub writes into the rung's own outDir
    monkeypatch.setattr(G._fe_probe, "CHROMIUM", "/nonexistent/chromium")
    ok, detail, res = g.rung_frontend()
    assert ok, "no browser is an environment gap, not the round's defect"
    assert "probe SKIPPED (no chromium at /nonexistent/chromium)" in detail, detail
    assert "no chromium" in res["probe"]["skipped"]
    assert "ok" not in res["probe"], "a probe that never ran must not report a verdict"


# ---------------------------------------------------------------------------
# The base probe: is this failure the round's fault, or was the tree red?
#
# On 2026-09-08 three rounds aborted at this rung on three failures that
# reproduced on their own pristine base, and each one was recorded as its
# item's single attempt. #361, #370 and #376 became unreachable; the fix landed
# seven hours after the last of them and nothing went back. Blocking those
# promotions was right — a red tree is not a tree to land onto. Spending the
# items was not.
# ---------------------------------------------------------------------------

SUMMARY = """\
=========================== short test summary info ============================
FAILED tests/test_guardian_speak.py::test_alert_dispatches_voice_by_default - assert False
FAILED tests/test_tool_overrides.py::test_a_written_override_leaves_the_live_tree_clean
ERROR tests/test_broken_import.py
3 failed, 2044 passed, 8 skipped, 3 xfailed in 44.99s
"""


def test_failed_node_ids_reads_both_failed_and_error_lines():
    assert G._failed_node_ids(SUMMARY) == [
        "tests/test_guardian_speak.py::test_alert_dispatches_voice_by_default",
        "tests/test_tool_overrides.py::test_a_written_override_leaves_the_live_tree_clean",
        "tests/test_broken_import.py",
    ]


def test_failed_node_ids_ignores_prose_and_dedupes():
    """pytest writes the word ERROR in plenty of places that are not a node
    id, and a node id always names a file."""
    text = ("ERROR could not load plugin\n"
            "FAILED tests/a.py::t - boom\n"
            "FAILED tests/a.py::t - boom\n"
            "some ERROR tests/b.py mid-line\n")
    assert G._failed_node_ids(text) == ["tests/a.py::t"]


@pytest.mark.parametrize("node_ids,base_failed,external,new", [
    # every failure predates the round: the exemption case
    (["a::t", "b::t"], {"a::t", "b::t"}, True, []),
    # one is new — the round broke something, and one real regression is
    # enough to disqualify it however many old failures sit beside it
    (["a::t", "b::t"], {"a::t"}, False, ["b::t"]),
    # nothing reproduces: an ordinary failing round
    (["a::t"], set(), False, ["a::t"]),
    # the base probe found MORE than the round did; still external
    (["a::t"], {"a::t", "z::t"}, True, []),
    # unparseable summary is never an exemption — fail closed
    ([], {"a::t"}, False, []),
])
def test_classify_test_failure_is_a_delta(node_ids, base_failed, external, new):
    assert G._classify_test_failure(node_ids, set(base_failed)) == (external, new)


def _repo_with_failing_test(tmp_path):
    r = tmp_path / "live"
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "tests" / "test_pre.py").write_text(
        "def test_already_broken():\n    assert False\n\n"
        "def test_fine():\n    assert True\n", encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r, git(r, "rev-parse", "HEAD").stdout.strip()


def test_the_base_probe_finds_a_failure_that_predates_the_round(tmp_path):
    """The integration half, against a real git repo and a real pytest: the
    probe checks out the base into a throwaway worktree and re-runs exactly the
    failing node ids there."""
    repo, base = _repo_with_failing_test(tmp_path)
    failed, note = G._failures_at_base(
        Path(sys.executable), repo, base,
        ["tests/test_pre.py::test_already_broken", "tests/test_pre.py::test_fine"],
        tmp_path / "scratch")
    assert failed == {"tests/test_pre.py::test_already_broken"}
    assert "already failing" in note

    external, new = G._classify_test_failure(
        ["tests/test_pre.py::test_already_broken"], failed)
    assert external is True and new == []


def test_the_base_probe_cleans_up_its_worktree(tmp_path):
    """It runs inside a round that is still open, and a stray registration
    would outlive it — `promote.py` and `preflight` both refuse a dirty tree."""
    repo, base = _repo_with_failing_test(tmp_path)
    G._failures_at_base(Path(sys.executable), repo, base,
                        ["tests/test_pre.py::test_already_broken"], tmp_path / "scratch")
    listed = git(repo, "worktree", "list", "--porcelain").stdout
    assert "baseline" not in listed, listed
    assert not (tmp_path / "scratch" / "baseline").exists()


def test_the_base_probe_fails_closed_when_the_worktree_cannot_be_made(tmp_path):
    """Every failure mode returns the empty set, which classifies the failure
    as the round's own. Being wrong that way costs the status quo; being wrong
    the other way lands a change nobody checked."""
    repo, _ = _repo_with_failing_test(tmp_path)
    failed, note = G._failures_at_base(Path(sys.executable), repo,
                                       "0000000000000000000000000000000000000000",
                                       ["tests/test_pre.py::test_already_broken"],
                                       tmp_path / "scratch")
    assert failed == set()
    assert "baseline worktree failed" in note


def test_no_node_ids_is_not_an_exemption(tmp_path):
    failed, note = G._failures_at_base(Path(sys.executable), tmp_path, "HEAD", [],
                                       tmp_path / "scratch")
    assert failed == set() and "no node ids" in note


def _repo_with_data_root_sensitive_test(tmp_path):
    """A test that fails only when its data root carries `poison` — the shape
    of a store the candidate's own tests provisioned into the round data root
    (#1436's 0-row kg.sqlite), which the base probe then found "at base"."""
    r = tmp_path / "live"
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "tests" / "test_data.py").write_text(
        "import os\nfrom pathlib import Path\n\n"
        "def test_data_root_is_clean():\n"
        "    assert not (Path(os.environ['LLOYD_DATA']) / 'poison').exists()\n",
        encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r, git(r, "rev-parse", "HEAD").stdout.strip()


def test_the_base_probe_does_not_inherit_the_rounds_data_root(tmp_path):
    """#1436: the round's tests rung left `poison` in the round data root and
    the same env reached the probe, so a failure the candidate caused
    reproduced "at base" and was excused as pre-existing. The probe must run
    against a data root the candidate run cannot have written."""
    repo, base = _repo_with_data_root_sensitive_test(tmp_path)
    round_data = tmp_path / "round-home" / "lloyd-data"
    (round_data / "poison").mkdir(parents=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "round-home"),
           "LLOYD_DATA": str(round_data)}
    scratch = tmp_path / "scratch"

    failed, note = G._failures_at_base(
        Path(sys.executable), repo, base,
        ["tests/test_data.py::test_data_root_is_clean"], scratch, env)

    assert failed == set(), f"the round's residue reproduced at base: {note}"
    assert "0 already failing" in note and "fresh data root" in note
    external, new = G._classify_test_failure(
        ["tests/test_data.py::test_data_root_is_clean"], failed)
    assert external is False and new == ["tests/test_data.py::test_data_root_is_clean"]
    # The round's own root is untouched — the tests rung's evidence stays —
    # and the probe's is gone with its worktree.
    assert (round_data / "poison").is_dir()
    assert not (scratch / "baseline-data").exists()


def test_a_probe_without_a_data_root_in_its_env_sets_none(tmp_path):
    """An env-less probe (the module-level tests above) is unchanged: no
    `LLOYD_DATA` is invented, and the note does not claim a fresh root."""
    repo, base = _repo_with_failing_test(tmp_path)
    failed, note = G._failures_at_base(
        Path(sys.executable), repo, base,
        ["tests/test_pre.py::test_already_broken"], tmp_path / "scratch",
        {"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    assert failed == {"tests/test_pre.py::test_already_broken"}
    assert "fresh data root" not in note


def test_rung_tests_reports_pre_existing_breakage_as_an_external_blocker(tmp_path, monkeypatch):
    """End to end through the real rung: a tree that was already red, plus a
    round that changed something unrelated. The rung still FAILS — landing onto
    a red tree would hand the guardian's observation window a broken baseline —
    but it says whose fault it is, and `backlog.implemented_ids` reads that."""


def _round_over_red_tree(tmp_path, monkeypatch, name, *, edit=("unrelated.py", "X = 1\n"),
                         repo_fn=None):
    repo, base = (repo_fn or _repo_with_failing_test)(tmp_path)
    monkeypatch.setattr(G.W, "WORK_ROOT", tmp_path / "work")
    # The artifact directory the probe's bodies are written into, redirected
    # exactly as WORK_ROOT is one line above: a Gate test that let the rung
    # resolve the real `state.ROUNDS_DIR` would file its diagnostics beside real
    # rounds'.
    monkeypatch.setattr(G.S, "ROUNDS_DIR", tmp_path / "rounds")
    wt = tmp_path / "work" / name / "home" / "lloyd"
    wt.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", f"automod/{name}", str(wt), base)
    (wt / edit[0]).write_text(edit[1], encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "a change")
    g = _gate_for(repo, wt, base, monkeypatch)
    g.python = Path(sys.executable)
    return g, repo, wt, base


def test_rung_tests_passes_over_pre_existing_breakage_and_records_it(tmp_path, monkeypatch):
    """End to end through the real rung: a tree that was already red, plus a
    round that changed something unrelated. The rung PASSES — the failure is
    not this diff's, and refusing it killed 157 rounds in a week — and records
    whose failure it is. No `external_blocker`: the item's attempt is not in
    question, because the round is not stopped."""
    _small_floors(monkeypatch)
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, "SM_T")
    # The round's artifact directory, which in production exists before the ladder
    # runs (`run_spec.yaml` at round start): with it present the probe files its
    # bodies there, and the note below can name that file to a reader.
    (G.S.ROUNDS_DIR / g.round_id).mkdir(parents=True)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))

    assert ok is True, detail
    assert data["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"]
    assert "external_blocker" not in data and "external_failures" not in data
    assert "PRE-EXISTING" in detail and base[:8] in detail
    assert data["base_probe"].startswith("probed "), data["base_probe"]
    assert data["red_set_cached"] is False
    # #2876: this is the branch a round INHERITS a red through - every failure
    # attributed to the base, so the rung passes and nothing downstream ever
    # looks at the output again. It used to keep node ids alone, which is how the
    # author of round SM_20261017_015755 concluded "these five read the live
    # vault" about a failure whose real error was `FileNotFoundError: ... 'bash'`,
    # from an unrestored `PATH` write two files away. The body is built from the
    # candidate run's own text, so it exists on this branch too - and on the
    # cached-red-set path, where no pytest ever runs at base.
    body = data["failure_excerpts"]["tests/test_pre.py::test_already_broken"]
    assert body.startswith("FAILED tests/test_pre.py::test_already_broken"), body
    assert "assert False" in body, body
    assert data["failure_excerpts_chars"] == len(body)
    assert data["failure_excerpt_note"].startswith("1 of 1 red node(s) kept"), \
        data["failure_excerpt_note"]
    # The sentence points at the probe's file by name, on the path that found it:
    # a reader of gate.json should not have to know the constant to find the file.
    assert G.BASE_PROBE_EXCERPTS_FILE in data["failure_excerpt_note"], \
        data["failure_excerpt_note"]
    assert data["failed"] == 1, "the failure is counted, not excised"
    # A throwaway repo is not the production tree: no board write.
    assert "red_tree_item" not in data


def test_a_pass_over_pre_existing_failures_still_meets_the_floors(tmp_path, monkeypatch):
    """The pass tail is shared: a red-tree pass is held to the collected /
    passed / skipped floors a green run is. Two tests collected is a suite
    that was deleted, whoever's the failure is."""
    g, repo, wt, _base = _round_over_red_tree(tmp_path, monkeypatch, "SM_FL")
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is False and "tests collected" in detail, detail
    assert data["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"]


#: The file at base for the four #4649 tests below: one node red at base and at
#: head, one node green at base and at head. What each round does to it is what
#: separates an inherited red from one the round caused.
_TCH_BASE = ("def test_already_broken():\n    assert False\n\n"
             "def test_fine():\n    assert True\n")


def _spy_base_probes(monkeypatch) -> list:
    """Record every `_failures_at_base` batch the rung sends, as
    `(node ids, by_node)`, and let the real probe run."""
    seen: list = []
    real = G._failures_at_base

    def spy(python, live_root, base, node_ids, scratch, env=None, **kw):
        seen.append((list(node_ids), bool(kw.get("by_node"))))
        return real(python, live_root, base, node_ids, scratch, env, **kw)

    monkeypatch.setattr(G, "_failures_at_base", spy)
    return seen


def test_a_touched_file_node_that_reproduces_at_base_is_the_bases(tmp_path, monkeypatch):
    """#4649 clause 1: a red in a file the round's diff touches is attributed by
    whether the same node also fails at base — the same question an untouched
    file's red is asked. The rule this replaces never asked it, so round
    SM_20261127_200018 failed its `tests` rung on a node whose assertion is the
    LIVE vault's backlog file count, red on its own base, in a file it had
    reason to edit.

    The round's whole diff is a comment on the green node of `tests/test_pre.py`
    — the smallest possible reason to have to edit a file that holds a red, which
    is exactly the situation the old rule could not get out of.
    """
    _small_floors(monkeypatch)
    src = _TCH_BASE.replace("assert True", "assert True  # touched by the round")
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, "SM_TCH",
                                             edit=("tests/test_pre.py", src))
    (G.S.ROUNDS_DIR / g.round_id).mkdir(parents=True)
    seen = _spy_base_probes(monkeypatch)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is True, f"{detail}\n{data.get('base_probe')}"
    assert data["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"]
    assert data["touched_failures"] == ["tests/test_pre.py::test_already_broken"]
    assert "new_failures" not in data
    # Two batches, not one: the touched file by node id (the round rewrote the
    # file, so "is anything in here red" is not the question), and — had there
    # been a failing node in an untouched file — the untouched ones by file.
    assert seen == [(["tests/test_pre.py::test_already_broken"], True)], seen
    assert "red set cached" not in data["base_probe"], data["base_probe"]
    assert data["red_set_cached"] is False, data["base_probe"]
    # The by-node run's bodies go beside gate.json too, in their own file so the
    # by-file run's cannot be rewritten by this one — and not in the worktree.
    p = G.S.ROUNDS_DIR / g.round_id / G.BASE_PROBE_NODE_EXCERPTS_FILE
    assert p == G.base_probe_node_excerpts_path(g.round_id)
    assert "assert False" in json.loads(p.read_text(encoding="utf-8"))[
        "excerpts"]["tests/test_pre.py::test_already_broken"], p


def test_a_touched_file_node_that_is_green_at_base_is_still_the_rounds(tmp_path, monkeypatch):
    """#4649 clause 2: excusing a touched-file red by its NODE, at base, must not
    degrade into excusing the whole file because some node in it is red at base.
    Here the round flips the node that was green, and the file was already red at
    base through a different node — so a by-file probe would have answered
    "already failing" for both and let the round through with a test it broke."""
    _small_floors(monkeypatch)
    src = _TCH_BASE.replace("def test_fine():\n    assert True",
                            "def test_fine():\n    assert False  # broken by the round")
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, "SM_TCH2",
                                             edit=("tests/test_pre.py", src))
    seen = _spy_base_probes(monkeypatch)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is False, detail
    assert data["new_failures"] == ["tests/test_pre.py::test_fine"], data
    assert data["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"]
    assert seen == [(["tests/test_pre.py::test_already_broken",
                      "tests/test_pre.py::test_fine"], True)], seen
    assert "INCONCLUSIVE" not in data["base_probe"], data["base_probe"]


def test_a_node_the_round_added_to_a_touched_file_cannot_be_excused_at_base(tmp_path, monkeypatch):
    """#4649 clause 2, the pytest half of the hazard: a node id that does not
    exist at base is not skipped there — pytest exits 4 with `ERROR: not found:`
    and runs NOTHING else in the batch (measured in a base checkout on 2026-11-27:
    one invented node beside a real one printed `no tests ran in 0.48s`). So the
    by-node probe of a touched file cannot answer for any node in its batch once
    the round added one, and an inconclusive probe grants nothing: both nodes are
    the round's.
    """
    _small_floors(monkeypatch)
    src = _TCH_BASE + "\ndef test_round_added():\n    assert False\n"
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, "SM_TCH3",
                                             edit=("tests/test_pre.py", src))
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is False, detail
    assert data["touched_failures"] == ["tests/test_pre.py::test_already_broken",
                                        "tests/test_pre.py::test_round_added"], data
    # #5254 clause 2 changed the ATTRIBUTION here, not the verdict: an aborted
    # batch no longer excuses nothing at all, it excuses nothing outside the file
    # whose node pytest could not find. That one file is re-probed whole, which
    # reproduces `test_already_broken` at base — it does predate the round — and
    # `test_round_added`, which base has never heard of, stays the round's.
    assert data["new_failures"] == ["tests/test_pre.py::test_round_added"], data
    assert data["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"], data
    # Nothing is unattributed: the fallback answered for every node of the one
    # file it re-probed, and that is the whole batch here.
    assert "unattributed_failures" not in data, data
    assert "INCONCLUSIVE" in data["base_probe"], data["base_probe"]
    # The abort is visible in the report, not smoothed over: rc=4 and pytest's
    # own words, so a reader can tell "the base cannot even select this node"
    # from "the base ran it and it passed".
    assert "ERROR: not found" in data["base_probe"], data["base_probe"]
    assert "INCONCLUSIVE" in detail, detail


def test_a_failing_node_in_a_file_the_round_added_is_charged_not_skipped(tmp_path, monkeypatch):
    """#4649 clause 2, the other half of the same hazard: a node in a file the
    round ADDED cannot predate the round, so it is left out of the by-node batch
    (handing pytest its id would abort the batch, above) and stays charged. It is
    counted in the note rather than dropped quietly, and an untouched file's
    inherited red is still subtracted in the same run."""
    _small_floors(monkeypatch)
    g, repo, wt, base = _round_over_red_tree(
        tmp_path, monkeypatch, "SM_TCH4",
        edit=("tests/test_added.py", "def test_new_red():\n    assert False\n"))
    seen = _spy_base_probes(monkeypatch)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is False, detail
    assert data["new_failures"] == ["tests/test_added.py::test_new_red"], data
    assert data["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"], data
    assert "INCONCLUSIVE" not in data["base_probe"], data["base_probe"]
    assert "(+1 whose file is absent at base)" in data["base_probe"], data["base_probe"]
    # Two batches from one rung, both by NODE id: the untouched file's node is no
    # longer probed as a whole FILE (#5254 clause 1 — that is the probe that ran
    # past 600 s), and the added file's node is still omitted from its batch — and
    # the second answer does not touch the first.
    assert seen == [(["tests/test_pre.py::test_already_broken"], True),
                    (["tests/test_added.py::test_new_red"], True)], seen


def test_the_touched_file_probe_handing_back_no_verdict_grants_nothing(tmp_path, monkeypatch):
    """#4649 clause 3, re-pointed by #5254 clause 2: a by-node probe that reaches no
    verdict — a timeout, a pytest with no summary — excuses NOTHING and files
    nothing, but it no longer gets to say the node is the round's. The node moves
    out of `new_failures` into `unattributed_failures`, the round still fails, and
    a timed-out probe says so in the headline. The same fixture as clause 1, where
    the probe WOULD have reproduced: this patches the probe itself, the two ways it
    can fail."""
    _small_floors(monkeypatch)
    src = _TCH_BASE.replace("assert True", "assert True  # touched by the round")
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, "SM_TCH5",
                                             edit=("tests/test_pre.py", src))
    red_set = G.S.RED_SET_PATH
    try:
        for note in ("probe produced no pytest summary line at all",
                     "probe timed out after 3600s; no pytest summary was written"):
            monkeypatch.setattr(G, "_failures_at_base",
                                lambda *a, **k: (set(), note))
            ok, detail, data = g.rung_tests()
            assert ok is False, f"{note}: {detail}"
            # Grants NOTHING: no node is excused and nothing is filed, so the
            # round fails exactly as it did before this probe existed.
            assert "pre_existing_failures" not in data, f"{note}: {data}"
            assert "red_tree_item" not in data, f"{note}: {data}"
            assert not red_set.exists(), f"{note}: an inconclusive probe wrote the red set"
            # But it does not BLAME: what the probe could not speak for is
            # unattributed, never new.
            assert data["unattributed_failures"] == [
                "tests/test_pre.py::test_already_broken"], f"{note}: {data}"
            assert "new_failures" not in data, f"{note}: {data}"
            assert "new in this round" not in detail, f"{note}: {detail}"
            if "timed out" in note:
                assert "timed out" in detail.lower(), f"{note}: {detail}"
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))


def test_a_base_probe_that_cannot_make_its_worktree_says_so(tmp_path):
    """#4649 clause 3 at the probe itself: a base commit that will not check out
    (or whose worktree will not be created) is the one branch that never reaches
    pytest, and it is the one place the rung reads a bare verb — so the note must
    name the failure as a non-answer, for every caller of `_probe_conclusive`
    including the pickup probe. Nothing may be claimed as already failing."""
    repo, base = _repo_with_failing_test(tmp_path)
    failed, note = G._failures_at_base(
        Path(sys.executable), repo, "0" * 40,
        ["tests/test_pre.py::test_already_broken"], tmp_path / "scratch")
    assert failed == set(), note
    # The predicate the rung actually consults, not a word it happens to print:
    # `_probe_conclusive` has recognised this phrase as a non-answer since #2876.
    assert G._probe_conclusive(note) is False, note
    assert "baseline worktree failed" in note, note


def test_an_inconclusive_base_probe_grants_nothing(tmp_path, monkeypatch):
    """Fail closed: a probe that could not run says nothing about whose
    failure this is — not even when every node then passes a repeat run."""
    _small_floors(monkeypatch)
    g, repo, wt, _base = _round_over_red_tree(tmp_path, monkeypatch, "SM_INC")
    monkeypatch.setattr(G, "_failures_at_base", lambda *a, **k: (
        set(), "baseline probe INCONCLUSIVE at base x — pytest produced no summary"))
    monkeypatch.setattr(G, "_reconfirm_candidate_failures",
                        lambda python, root, ids, **k: (list(ids), "all passed a repeat"))
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is False and "failing closed" in detail, detail
    assert "pre_existing_failures" not in data
    assert G.S.read_red_set(g.base) is None, "an inconclusive probe is never cached"


# ---------------------------------------------------------------------------
# #5254: the untouched group is probed by node id, and a probe that runs out of
# its 600 s budget says "unattributable", never "new in this round".
#
# Over every rounds/*/gate.json on this box (3,340 `tests` rungs) 18 carried
# `base_probe = "baseline probe timed out after 600s"`, and all 18 refused their
# round with the nodes in `new_failures` under a headline naming them the
# round's — SM_20261215_124344 among them, which lost item #5218 that way.
# ---------------------------------------------------------------------------

def _two_red_files_repo(tmp_path):
    """A base with one red node in `tests/test_pre.py` and one in
    `tests/test_elsewhere.py`. A round that edits only the first has a touched leg
    and an untouched leg in the SAME rung, which is the only way to see whether one
    leg's timeout can move the other leg's answer (#5254 clause 3)."""
    r = tmp_path / "live"
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "tests" / "test_pre.py").write_text(_TCH_BASE, encoding="utf-8")
    (r / "tests" / "test_elsewhere.py").write_text(
        "def test_base_red_elsewhere():\n    assert False\n", encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r, git(r, "rev-parse", "HEAD").stdout.strip()


def _three_red_files_repo(tmp_path):
    """Three red nodes in three untouched files: two that must keep their by-node
    answer and one whose node pytest cannot resolve, whose file alone may fall
    back. With two files left standing the test can tell "only the degraded file
    re-ran" from "the whole batch re-ran" (#5254 clause 1)."""
    r = _two_red_files_repo(tmp_path)[0]
    (r / "tests" / "test_more_here.py").write_text(
        "def test_base_red_more_here():\n    assert False\n", encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "a third red file")
    return r, git(r, "rev-parse", "HEAD").stdout.strip()


def _base_probe_runs(monkeypatch, *, time_out: bool = False,
                     only: str | None = None) -> list:
    """Watch the base probe across the process seam: record the argv of every
    pytest the rung spawns AT THE BASE WORKTREE (`_failures_at_base` runs there,
    under `scratch/baseline`; the candidate run's cwd is the round worktree), and
    optionally make that call raise `subprocess.TimeoutExpired` instead of
    running. With `only`, the timeout fires just for the probe whose command line
    contains that text — which is how one leg is timed out and its sibling left
    to answer."""
    seen: list = []
    real = G._run

    def spy(cmd, cwd=None, env=None, timeout=900.0):
        if str(cwd or "").endswith("baseline") and (only is None
                                                    or only in " ".join(map(str, cmd))):
            argv = [str(a) for a in cmd]
            seen.append(argv)
            if time_out:
                raise subprocess.TimeoutExpired(argv, timeout)
        return real(cmd, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(G, "_run", spy)
    return seen


def test_the_untouched_group_is_probed_by_node_id_within_the_same_budget(tmp_path, monkeypatch):
    """#5254 clause 1: the rung's FIRST probe of a failing node in a file the diff
    does not touch names the node, not the file — three base-red coverage nodes
    took 3.02 s that way against 256 s idle / 469 s loaded by file — and the
    budget it is given is still the constant, 600.0 s."""
    _small_floors(monkeypatch)
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, "SM_BYNODE")
    (G.S.ROUNDS_DIR / g.round_id).mkdir(parents=True)
    runs = _base_probe_runs(monkeypatch)
    seen = _spy_base_probes(monkeypatch)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is True, detail
    assert seen == [(["tests/test_pre.py::test_already_broken"], True)], seen
    assert len(runs) == 1, runs
    assert "tests/test_pre.py::test_already_broken" in runs[0], runs[0]
    assert "tests/test_pre.py" not in runs[0], (
        f"the untouched batch still names a bare file: {runs[0]}")
    assert G.EXTERNAL_PROBE_TIMEOUT == 600.0, G.EXTERNAL_PROBE_TIMEOUT


def test_a_timed_out_base_probe_unattributes_its_nodes_instead_of_blaming_them(tmp_path,
                                                                              monkeypatch):
    """#5254 clauses 1 and 2, replayed: `subprocess.TimeoutExpired` out of the
    untouched probe. The first attempt's command line held NODE ids; the rung still
    refuses the round; the node it could not speak for is `unattributed_failures`
    and is NOT `new_failures`; the verdict names the timeout and never says
    `new in this round`; and nothing is cached."""
    _small_floors(monkeypatch)
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, "SM_TMO")
    (G.S.ROUNDS_DIR / g.round_id).mkdir(parents=True)
    runs = _base_probe_runs(monkeypatch, time_out=True)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert len(runs) == 1, runs
    assert "tests/test_pre.py::test_already_broken" in runs[0], runs[0]
    assert G.EXTERNAL_PROBE_TIMEOUT == 600.0, G.EXTERNAL_PROBE_TIMEOUT
    assert ok is False, detail
    assert data["unattributed_failures"] == ["tests/test_pre.py::test_already_broken"], data
    assert "tests/test_pre.py::test_already_broken" not in data.get("new_failures", []), data
    assert "pre_existing_failures" not in data, data
    assert "timed out" in detail.lower(), detail
    assert "new in this round" not in detail, detail
    assert G.S.read_red_set(g.base) is None, "a timed-out probe is never cached"


def test_a_timed_out_untouched_leg_leaves_the_touched_legs_answer_standing(tmp_path, monkeypatch):
    """#5254 clause 3: attribution is PER LEG. The touched group's by-node probe
    reproduced `test_already_broken` at base while the untouched leg timed out, so
    that node stays in `pre_existing_failures` — a node the base already exonerated
    or convicted must not be re-charged to the round because a DIFFERENT batch ran
    out of time. The timed-out leg's own node is unattributed."""
    _small_floors(monkeypatch)
    src = _TCH_BASE.replace("assert True", "assert True  # touched by the round")
    g, repo, wt, base = _round_over_red_tree(
        tmp_path, monkeypatch, "SM_LEGS", edit=("tests/test_pre.py", src),
        repo_fn=_two_red_files_repo)
    (G.S.ROUNDS_DIR / g.round_id).mkdir(parents=True)
    runs = _base_probe_runs(monkeypatch, time_out=True, only="test_elsewhere")
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert len(runs) == 1, runs
    assert ok is False, detail
    assert data["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"], data
    assert data["unattributed_failures"] == [
        "tests/test_elsewhere.py::test_base_red_elsewhere"], data
    assert "tests/test_pre.py::test_already_broken" not in data["unattributed_failures"], data
    assert "new in this round" not in detail, detail


def test_only_the_files_of_missing_nodes_fall_back_and_the_note_counts_them(tmp_path, monkeypatch):
    """#5254 clause 1: a by-node run that reaches no verdict because pytest could not
    resolve one named node (`ERROR: not found:`) sends ONLY that node's own file to the
    by-file probe, and counts that degraded file in the `base_probe` note. No other
    file is handed to the slow probe — an id pytest could not name is the only id that
    cannot be asked by node, so it is the only file the recovery has a reason to spend
    a whole file on, and two whole-file batches re-running is what takes a probe past
    600 s. What the aborted batch never ran is neither charged nor excused: it is
    reported as unattributed, so nothing is dropped (clause 2).

    The id arrives in the spelling a real aborted run prints, `ERROR: not found:` — a
    note is a quote of a run, and that line is what makes an id actionable here: it
    says the id was resolved against the base checkout and found absent, which is the
    only reason to spend a whole-file probe on its file. A node like that does reach
    the untouched group in practice, because the red-set cache merges ids across runs:
    a node renamed since the run that recorded it is asked of base and answers to
    nothing there.
    """
    _small_floors(monkeypatch)
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, "SM_FALLBACK",
                                             repo_fn=_three_red_files_repo)
    (G.S.ROUNDS_DIR / g.round_id).mkdir(parents=True)
    seen: list = []
    MISSING = "tests/test_pre.py::test_already_broken"

    def fake(python, live_root, b, node_ids, scratch, env=None, **kw):
        ids = list(node_ids)
        seen.append((ids, bool(kw.get("by_node"))))
        if kw.get("by_node") and MISSING in ids:
            # The batch aborts, naming the id it could not resolve among the last lines
            # it kept — the luckiest case, because those lines are all the rung
            # receives and this line is the first to scroll off. That is why the probe
            # counts the ids on the FULL text and repeats them in its own summary.
            return set(), ("baseline probe INCONCLUSIVE at base aaaaaaaa: rc=4 | "
                           f"ERROR: not found: {MISSING}")
        if kw.get("by_node"):
            return set(), (f"probed {len(ids)} node(s) at base aaaaaaaa: "
                           "0 already failing")
        return set(), "probed 1 file(s) at base aaaaaaaa: 0 already failing"

    monkeypatch.setattr(G, "_failures_at_base", fake)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    (first, by_first), (second, by_second) = seen
    assert (by_first, by_second) == (True, False), seen
    assert sorted(first) == ["tests/test_elsewhere.py::test_base_red_elsewhere",
                             "tests/test_more_here.py::test_base_red_more_here",
                             MISSING], first
    # ONE slow probe, and it is the degraded file alone — the batch's own file list
    # never reaches pytest a second time.
    assert second == ["tests/test_pre.py"], second
    assert len(seen) == 2, seen
    assert "re-probed whole: tests/test_pre.py" in data["base_probe"], data["base_probe"]
    assert "1 node id(s) unresolved at base" in data["base_probe"], data["base_probe"]
    # The re-probed file is ANSWERED — green at base, so its node is the round's own —
    # and the two ids the aborted batch never ran sit in the field that says nobody
    # knows, which is what still refuses the round. No red is excused by the abort, and
    # none is charged to the round on the strength of a run that never tested it.
    assert data["new_failures"] == [MISSING], data
    assert data["unattributed_failures"] == [
        "tests/test_elsewhere.py::test_base_red_elsewhere",
        "tests/test_more_here.py::test_base_red_more_here"], data
    assert not data.get("pre_existing_failures"), data  # nothing joins the base.s set
    assert ok is False, detail
    assert "could not be attributed" in detail, detail
    assert "new in this round" not in detail, detail
    assert G.S.read_red_set(g.base) is None, "an inconclusive leg is never cached"


def test_rung_tests_blames_the_round_for_a_failure_it_introduced(tmp_path, monkeypatch):
    """The counterfactual that makes the test above mean something: the same
    already-red tree, but this round also breaks a test of its own. One new
    failure disqualifies the exemption however many old ones sit beside it."""
    repo, base = _repo_with_failing_test(tmp_path)
    monkeypatch.setattr(G.W, "WORK_ROOT", tmp_path / "work")
    wt = tmp_path / "work" / "SM_T2" / "home" / "lloyd"
    wt.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", "automod/SM_T2", str(wt), base)
    (wt / "tests" / "test_mine.py").write_text(
        "def test_i_broke_this():\n    assert False\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "a change that breaks its own test")

    g = _gate_for(repo, wt, base, monkeypatch)
    g.python = Path(sys.executable)
    ok, detail, data = g.rung_tests()

    assert ok is False
    assert not data.get("external_blocker"), "one new failure is the round's own"
    assert data["new_failures"] == ["tests/test_mine.py::test_i_broke_this"]
    assert "are new in this round" in detail
    # The mixed case still says which failures are NOT the round's, so the
    # author does not spend the fix cycle on them.
    assert data["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"]
    assert "not yours" in detail
    git(repo, "worktree", "remove", "--force", str(wt))


# ---------------------------------------------------------------------------
# Flaky attribution: one run is one sample (#1196)
#
# `pytest failed (…): all 1 failure(s) are new in this round` was decided from
# a single invocation on each side — one candidate run, one base probe. Round
# SM_20260916_042752 was refused that way on a node whose own file failed 1 run
# in 5 at base, and because `backlog.implemented_ids` counts any finished round
# as the item's one attempt, the item was spent by a coin toss. These tests are
# the counterfactuals: the same one-run failure, on a tree where asking again
# settles it.
# ---------------------------------------------------------------------------

FLAKY_NODE = "tests/test_flaky.py::test_fails_the_first_time_only"
BROKEN_NODE = "tests/test_broken.py::test_fails_every_time"

# The intermittent half exists at the BASE, so the base probe sees it and (this
# is the point) passes on its one run. The deterministic half is added by the
# round, so it cannot reproduce at base by construction. Each test counts its
# own executions into `$FLAKE_RUNS_FILE.<name>`, outside both trees, so a test
# here can assert how many times the gate really ran it.
_FLAKY_SRC = (
    "import os\n"
    "from pathlib import Path\n\n"
    "def _runs(name):\n"
    "    p = Path(os.environ['FLAKE_RUNS_FILE'] + '.' + name)\n"
    "    n = int(p.read_text()) if p.exists() else 0\n"
    "    p.write_text(str(n + 1))\n"
    "    return n\n\n"
    "def test_fails_the_first_time_only():\n"
    "    assert _runs('first') > 0, 'the first run of this test always fails'\n\n"
    "def test_steady():\n"
    "    assert True\n")

_BROKEN_SRC = (
    "import os\n"
    "from pathlib import Path\n\n"
    "def _runs(name):\n"
    "    p = Path(os.environ['FLAKE_RUNS_FILE'] + '.' + name)\n"
    "    n = int(p.read_text()) if p.exists() else 0\n"
    "    p.write_text(str(n + 1))\n"
    "    return n\n\n"
    "def test_fails_every_time():\n"
    "    _runs('always')\n"
    "    assert False, 'deterministic: re-running this changes nothing'\n")


def _counted_repo(tmp_path):
    """Base: one test that fails only on its first-ever run, plus a green one."""
    r = tmp_path / "live"
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "tests" / "test_flaky.py").write_text(_FLAKY_SRC, encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r, git(r, "rev-parse", "HEAD").stdout.strip()


def _counted_gate(tmp_path, monkeypatch, *, add_broken: bool):
    """A round over that repo, run serially so a flake cannot be the
    parallel-load kind the rung already re-asks for itself.

    The diff also touches a file outside `tests/`, which is what makes the rung
    run the whole suite: a partial run of the round's own test files alone would
    never execute the flake that exists at base.
    """
    repo, base = _counted_repo(tmp_path)
    _small_floors(monkeypatch)
    counter = tmp_path / "runs"
    monkeypatch.setattr(G, "_gate_cfg",
                        lambda key, default: 1 if key == "test_workers" else default)
    monkeypatch.setattr(G.W, "WORK_ROOT", tmp_path / "work")
    wt = tmp_path / "work" / "SM_FLK" / "home" / "lloyd"
    wt.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", "automod/SM_FLK", str(wt), base)
    (wt / "unrelated.py").write_text("X = 1\n", encoding="utf-8")
    if add_broken:
        (wt / "tests" / "test_broken.py").write_text(_BROKEN_SRC, encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "an unrelated change")
    g = _gate_for(repo, wt, base, monkeypatch)
    g.python = Path(sys.executable)
    real_env = g._child_env
    # `**kw` so the stub follows the real signature rather than pinning one
    # moment of it: `isolate_home` arrived on 2026-09-22 and these four tests
    # failed on the keyword, not on anything they are about.
    monkeypatch.setattr(g, "_child_env",
                        lambda root=None, **kw: {**real_env(root, **kw),
                                                 "FLAKE_RUNS_FILE": str(counter)})
    return g, counter, repo, wt


def test_a_failure_that_passes_its_repeat_runs_is_flaky_not_the_rounds(tmp_path, monkeypatch):
    """The #1196 case. One suite run saw the failure, the base probe saw a pass,
    and the round that happened to trip it used to be blamed and spend its
    attempt. Since 2026-09-24 a flake is not a reason to stop the round at all:
    the rung passes and names it."""
    g, counter, repo, wt = _counted_gate(tmp_path, monkeypatch, add_broken=False)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is True, detail
    assert "external_blocker" not in data
    assert data["retried_node_ids"] == [FLAKY_NODE]
    assert data["flaky_node_ids"] == [FLAKY_NODE]
    assert "FLAKY" in detail, detail
    assert "are new in this round" not in detail, detail
    # suite run + base probe + ONE repeat, then the node left the batch
    assert int((Path(str(counter) + ".first")).read_text()) == 3, detail


def test_a_flaky_pass_still_counts_the_failure(tmp_path, monkeypatch):
    """The pass is attribution, not excision. No skip, no xfail, no node
    dropped from the run: the rung's own counts still say the suite ran
    everything and one test came back red."""
    g, _counter, repo, wt = _counted_gate(tmp_path, monkeypatch, add_broken=False)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is True
    assert data["failed"] == 1, "the failure is still counted, not excised"
    assert data["collected"] == 2, "the flaky node was run, not skipped out of it"
    assert data["tests_skipped"] == 0 and data["xfailed"] == 0


def test_a_failure_that_fails_every_repeat_run_is_still_the_rounds(tmp_path, monkeypatch):
    """The counterfactual that keeps the mechanism honest: re-running must not
    become a get-out clause for a round that really did break something."""
    g, counter, repo, wt = _counted_gate(tmp_path, monkeypatch, add_broken=True)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is False
    assert not data.get("external_blocker"), "it failed every repeat; it is theirs"
    assert BROKEN_NODE in data["new_failures"]
    assert FLAKY_NODE in data["flaky_node_ids"]
    assert "1 of 2 failures are new" in detail, detail
    assert "are new in this round" in detail, detail
    # suite run + k=3 repeats and no more for the deterministic one; the flaky
    # node drops out of the batch as soon as it passes one.
    assert int((Path(str(counter) + ".always")).read_text()) == 4, detail
    assert int((Path(str(counter) + ".first")).read_text()) == 3, detail


def test_only_the_nodes_that_are_new_get_re_run(tmp_path, monkeypatch):
    """A node the base probe already reproduced is already attributed; re-asking
    it is minutes spent on a verdict that already exists. Only the new node ids
    are re-run, at most 3 times each, and never the whole suite again."""
    g, _counter, repo, wt = _counted_gate(tmp_path, monkeypatch, add_broken=True)
    argv: list[list[str]] = []
    real_run = G._run

    def spy(cmd, cwd=None, env=None, timeout=900.0):
        argv.append([str(c) for c in cmd])
        return real_run(cmd, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(G, "_run", spy)
    try:
        g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    # #4548 broke this selector's `c[-1] == TESTS_MARK_EXPR`: the junit flag now follows
    # the `-m` pair, and a delta-only command ends with node ids anyway. The one
    # command this test asks about is the WHOLE-SUITE run, so each exclusion drops a
    # different sibling that also carries the mark expression: the serial re-runs of
    # failing files, the base probe (whose `--no-header` is its own signature), and any
    # run that named nodes -- a delta-only suite run or a repeat batch.
    suite = [c for c in argv
             if c[1:3] == ["-m", "pytest"] and G.TESTS_MARK_EXPR in c
             and "--continue-on-collection-errors" not in c
             and "--no-header" not in c
             and not [a for a in c if "::" in a]]
    repeats = [c for c in argv
               if c[1:3] == ["-m", "pytest"] and "--continue-on-collection-errors" not in c
               and c != suite[0]]
    assert repeats, "the candidate failures were not re-run at all"
    assert len(repeats) <= 3, f"unbounded repeats: {len(repeats)}"
    assert len(suite) == 1, "the whole suite was run more than once"
    for c in repeats:
        nodes = [a for a in c if "::" in a]
        assert nodes, f"a repeat run named no node: {c}"
        assert not [a for a in c if a.endswith(".py")], f"a repeat run took files: {c}"
        assert set(nodes) <= {FLAKY_NODE, BROKEN_NODE}, c
    # The first repeat names both new nodes; every later one drops the node that
    # already passed.
    assert set(a for a in repeats[0] if "::" in a) == {FLAKY_NODE, BROKEN_NODE}
    if len(repeats) > 1:
        assert set(a for a in repeats[1] if "::" in a) == {BROKEN_NODE}


def test_a_file_that_will_not_collect_is_the_rounds_without_a_repeat(tmp_path, monkeypatch):
    """An id with no `::` is a file pytest could not collect, and repeating it
    would re-run a whole file to ask one question — of a failure that is an import
    or syntax error far more often than an assertion is. It stays the round's on
    the first sample, with no repeat batch at all."""
    r = tmp_path / "live"
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "tests" / "test_green.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    base = git(r, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(G, "_gate_cfg",
                        lambda key, default: 1 if key == "test_workers" else default)
    monkeypatch.setattr(G.W, "WORK_ROOT", tmp_path / "work")
    wt = tmp_path / "work" / "SM_UNC" / "home" / "lloyd"
    wt.parent.mkdir(parents=True)
    git(r, "worktree", "add", "-q", "-b", "automod/SM_UNC", str(wt), base)
    (wt / "tests" / "test_uncollectable.py").write_text(
        "this is not python\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "a module that cannot be imported")
    argv: list[list[str]] = []
    real_run = G._run

    def spy(cmd, cwd=None, env=None, timeout=900.0):
        argv.append([str(c) for c in cmd])
        return real_run(cmd, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(G, "_run", spy)
    g = _gate_for(r, wt, base, monkeypatch)
    g.python = Path(sys.executable)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(r, "worktree", "remove", "--force", str(wt))
    assert ok is False and not data.get("external_blocker")
    assert "tests/test_uncollectable.py" in data["new_failures"], data
    assert "retried_node_ids" not in data, data
    assert "are new in this round" in detail, detail
    # One pytest invocation: the candidate suite. The file is new in this round,
    # so the base probe skips it (it cannot exist there), and a repeat run would
    # have been the second.
    assert len([c for c in argv if c[1:3] == ["-m", "pytest"]]) == 1, argv


def test_a_repeat_run_that_cannot_run_pytest_grants_no_pass(tmp_path):
    """`pytest did not name it as failing` is only evidence when pytest ran. A
    missing interpreter, a usage error or an empty summary stays inconclusive."""
    stub = tmp_path / "py.sh"
    stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$ARGV_LOG\"\n"
                    "echo 'no tests ran in 0.00s'\nexit 5\n", encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "argv.log"
    flaky, note = G._reconfirm_candidate_failures(
        stub, tmp_path, ["tests/a.py::t"],
        env={"ARGV_LOG": str(log), "PATH": "/usr/bin:/bin"})
    assert flaky == [], "an empty summary is not a pass"
    assert "INCONCLUSIVE" in note, note
    assert len(log.read_text().splitlines()) == 1, "an inconclusive repeat stops the loop"


def test_a_collection_error_on_a_repeat_is_not_a_pass(tmp_path):
    """`ERROR tests/x.py` names the file, not the node inside it. A node whose
    file cannot even be collected has not passed."""
    stub = tmp_path / "py.sh"
    stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$ARGV_LOG\"\n"
                    "echo 'collected 1 item'\n"
                    "echo 'ERROR tests/x.py - SyntaxError: invalid syntax'\n"
                    "echo '1 error in 0.10s'\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "argv.log"
    flaky, note = G._reconfirm_candidate_failures(
        stub, tmp_path, ["tests/x.py::test_y"],
        env={"ARGV_LOG": str(log), "PATH": "/usr/bin:/bin"})
    assert flaky == [], note
    assert "INCONCLUSIVE" not in note, note
    assert len(log.read_text().splitlines()) == 3, "it kept asking; it just never passed"


def test_the_repeats_are_bounded_by_a_broken_tree(tmp_path):
    """More failing nodes than `REPEAT_MAX_NODES` is a broken tree, not a flake,
    and re-running that many nodes 3 times is minutes spent proving what the
    counts already say."""
    many = [f"tests/a.py::t{i}" for i in range(G.REPEAT_MAX_NODES + 1)]
    flaky, note = G._reconfirm_candidate_failures(
        tmp_path / "never-called", tmp_path, many, env={})
    assert flaky == [] and "broken tree" in note, note


def test_repeats_can_be_turned_off_by_config(tmp_path):
    """k=0 restores the old attribution exactly — the mechanism must be
    switchable off without a code round."""
    flaky, note = G._reconfirm_candidate_failures(
        tmp_path / "never-called", tmp_path, ["tests/a.py::t"], repeats=0, env={})
    assert flaky == [] and "off" in note, note


def test_a_round_that_breaks_a_green_tree_is_told_which_tests_by_name(tmp_path, monkeypatch):
    """#1093: this branch used to return only the last 900 characters of
    pytest's output, which began mid-name. The round that read it invented a
    test file and filed a blocker against the gate. Every new failure is named,
    whole, ahead of the tail."""
    r = tmp_path / "live"
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "tests" / "test_green.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    base = git(r, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(G.W, "WORK_ROOT", tmp_path / "work")
    wt = tmp_path / "work" / "SM_T4" / "home" / "lloyd"
    wt.parent.mkdir(parents=True)
    git(r, "worktree", "add", "-q", "-b", "automod/SM_T4", str(wt), base)
    (wt / "tests" / "test_green.py").write_text(
        "def test_ok():\n    assert True\n\n"
        "def test_broken_by_the_round_one():\n    raise TypeError('x' * 400)\n\n"
        "def test_broken_by_the_round_two():\n    raise TypeError('y' * 400)\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "breaks two tests")

    g = _gate_for(r, wt, base, monkeypatch)
    g.python = Path(sys.executable)
    ok, detail, data = g.rung_tests()

    assert ok is False and not data.get("external_blocker")
    head = detail.split("\n", 1)[0]
    assert "all 2 failure(s) are new in this round" in head
    for nid in ("tests/test_green.py::test_broken_by_the_round_one",
                "tests/test_green.py::test_broken_by_the_round_two"):
        assert nid in head, nid
    git(r, "worktree", "remove", "--force", str(wt))


def test_named_ids_are_whole_and_capped():
    ids = [f"tests/test_x.py::test_{i}" for i in range(25)]
    text = G._name_ids(ids)
    assert "tests/test_x.py::test_19" in text and "tests/test_x.py::test_20" not in text
    assert text.endswith("+5 more (all in data.failed_node_ids)")
    assert G._name_ids(ids[:2]) == "tests/test_x.py::test_0, tests/test_x.py::test_1"


# ---------------------------------------------------------------------------
# The verdict the gate STORES, not the one the rung function returns (#2726)
#
# `RungResult` is built with `str(detail)[:2000]` in the runner — one level ABOVE
# the rung function — so every assertion written as `ok, detail, data =
# g.rung_tests()` grades a string the gate never stored. Round SM_20261014_233144
# is what that blind spot cost: `data.parallel_only_failures` was 9544 characters,
# the interpolated counts dict pushed the stored detail to exactly 2000, the
# attribution sentence appended after it was cut off entirely, and of the node ids
# still visible in `gate.json`, 8 came from the flaky list the rung had just
# excluded from blame and 0 from the 2 it blamed. Same head, earlier run of the
# same round, an 8-entry flake list: the sentence survived. Legible or illegible on
# unrelated flake volume.
#
# Every node below therefore drives `_rung` and reads `report.rungs[...]`.
# ---------------------------------------------------------------------------

FLAKE_FILE = "tests/test_load_flickers.py"
REAL_FAILURES = ["tests/test_architecture_coverage_doc_claims.py::test_a_route_is_listed",
                 "tests/test_intel_pipeline_body.py::test_a_footer_is_stripped_before_the_clip"]


def _gate_with_a_long_flake_list(tmp_path, monkeypatch, *, n_flakes: int = 40,
                                 probe_note: str = "probed 3 file(s) at base: none failing"):
    """A Gate whose scripted pytest run fails two real tests beside `n_flakes`
    load flakes in a third file — the exact shape `_run_suite` turns into
    `parallel_only_failures` — and is then driven through the runner, so the
    string the assertions below read is the one written to `gate.json`.

    Forty node ids is the item's own floor, and their repr inside the counts dict
    is what overruns the budget; nothing here fakes a long string to get there.
    `probe_note` is the other thing the trail interpolates verbatim, and a base
    probe naming sixty files really is that long.
    """
    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, *a, **k: events.append(e))
    # Its own per-base red set, the same isolation `_private_red_set` gives the
    # nodes above: two throwaway bases committed in the same second share a sha,
    # and one node's cached probe would answer another's.
    monkeypatch.setattr(G.S, "RED_SET_PATH", tmp_path / "red_set.json")
    monkeypatch.setattr(G, "_gate_cfg",
                        lambda key, default: 8 if key == "test_workers" else default)
    monkeypatch.setattr(G, "_failures_at_base", lambda *a, **k: (set(), probe_note))
    monkeypatch.setattr(G, "_reconfirm_candidate_failures",
                        lambda python, root, ids, **k: ([], "repeats off for this node"))
    wt = tmp_path / "wt"
    (wt / "tests").mkdir(parents=True)
    g = G.Gate("SM_LONGFLAKE", wt, "b" * 40, live_root=tmp_path)
    g.python = Path(sys.executable)
    monkeypatch.setattr(g, "_child_env", lambda root=None, *, isolate_home=False: {})
    flakes = [f"{FLAKE_FILE}::test_the_suite_flickers_under_eight_xdist_workers[{i}]"
              for i in range(n_flakes)]
    script = [(1, "".join(f"FAILED {n} - AssertionError\n" for n in flakes + REAL_FAILURES)
                  + f"{len(flakes) + len(REAL_FAILURES)} failed, 5890 passed, "
                    "13 skipped in 72s\n"),
              # The retry is ONE pytest invocation per retried file, in sorted order
              # (#2999), so this run re-asks three files and gets three answers: the
              # two files holding a real failure stay red, the flake file goes green.
              # Merged, that is still exactly the two failures the serial run reports.
              (1, f"FAILED {REAL_FAILURES[0]} - assert False\n1 failed, 30 passed in 2s\n"),
              (1, f"FAILED {REAL_FAILURES[1]} - assert False\n1 failed, 30 passed in 2s\n"),
              (0, "2 passed in 3s\n")]

    def run(cmd, cwd=None, env=None, timeout=900.0):
        if cmd[1:3] == ["-c", "import xdist"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        rc, out = script.pop(0)
        return subprocess.CompletedProcess(cmd, rc, out, "")
    monkeypatch.setattr(G, "_run", run)
    return g, events, flakes


def test_a_long_flake_list_cannot_eclipse_the_blame_in_the_stored_detail(tmp_path, monkeypatch):
    """Clause 1 and 2 of #2726: with a raw detail over the cap, the stored detail
    still carries the attribution sentence and every node id the rung blames,
    whole."""
    g, _events, flakes = _gate_with_a_long_flake_list(tmp_path, monkeypatch)

    assert g._rung("tests", g.rung_tests) is False, "the scripted run must fail the rung"
    rung = [r for r in g.report.rungs if r.name == "tests"][0]

    # The precondition that makes the rest mean something: this run really did
    # produce a load list bigger than the entire budget it used to consume
    # (9544 characters in the round that motivated this node). Interpolated
    # inline, as it was until #2726, it leaves no room for the sentence at all.
    assert len(str(rung.data["parallel_only_failures"])) > G.DETAIL_MAX_CHARS
    assert len(rung.detail) <= G.DETAIL_MAX_CHARS
    assert "are new in this round" in rung.detail, rung.detail[-120:]
    for nid in rung.data["new_failures"]:
        assert nid in rung.detail, f"the rung blames {nid} and its verdict names no such node"
    # The inversion of the artifact: the forty ids the rung declared NOT the
    # round's no longer take the room the two blamed ids need.
    assert not [f for f in flakes if f in rung.detail], "unblamed flakes refilled the budget"
    assert rung.data["parallel_only_failures"] == flakes, "the list still ships whole, in data"


def test_the_pytest_tail_is_what_a_long_verdict_gives_up_and_not_the_blame(tmp_path, monkeypatch):
    """Ordering alone does not save a verdict that is simply longer than the cap,
    so the second half of #2726 is which half gets cut. The pytest tail is output
    a reader can reproduce from the run; the blamed node ids exist nowhere else in
    the sentence, so the tail goes and says it went.

    A base probe naming sixty files supplies the overlength trail here — the same
    interpolation, from the other contributor the rung writes into it.
    """
    note = "probed at base: " + ", ".join(
        f"tests/test_architecture_coverage_doc_claims_{n}.py" for n in range(60))
    g, _events, _flakes = _gate_with_a_long_flake_list(
        tmp_path, monkeypatch, n_flakes=2, probe_note=note)

    assert g._rung("tests", g.rung_tests) is False
    rung = [r for r in g.report.rungs if r.name == "tests"][0]

    assert len(note) > G.DETAIL_MAX_CHARS // 2, note[:80]
    assert rung.detail.endswith(G.VERDICT_TAIL_NOTE), rung.detail[-120:]
    assert len(rung.detail) <= G.DETAIL_MAX_CHARS, "the runner had to clip a trimmed verdict"
    assert "are new in this round" in rung.detail
    for nid in rung.data["new_failures"]:
        assert nid in rung.detail, nid
    assert rung.data["base_probe"] == note, "the note was shortened in the sentence, not the data"


def test_a_test_the_round_added_does_not_hide_the_pre_existing_ones(tmp_path):
    """Regression, found building the base probe: probing by node id is wrong.
    Handed a node id that does not exist at base — a test the round just
    wrote, in a file that already existed — pytest exits `ERROR: not found:`
    and runs NOTHING, so the pre-existing failure beside it never reports and
    a red tree reads as green. The probe runs whole files for exactly this
    reason. (Through the rung a red file the round edits is now the round's
    own and never probed — `test_a_red_test_file_the_round_touches_is_the_rounds`
    — so this is pinned on the probe itself.)"""
    repo, base = _repo_with_failing_test(tmp_path)
    failed, note = G._failures_at_base(
        Path(sys.executable), repo, base,
        ["tests/test_pre.py::test_added_by_this_round",
         "tests/test_pre.py::test_already_broken"], tmp_path / "scratch")
    assert failed == {"tests/test_pre.py::test_already_broken"}, note


def test_a_round_that_adds_a_failure_to_a_red_file_owns_the_one_base_never_had(tmp_path, monkeypatch):
    """The same shape through the rung, and the attribution #4649 clause 1 asks
    for: the round owns the node base has never seen, and the red that reproduces
    at base is the base's even though the round edited the file holding it."""
    _small_floors(monkeypatch)
    src = ("def test_already_broken():\n    assert False\n\n"
           "def test_fine():\n    assert True\n\n"
           "def test_added_by_this_round():\n    assert False\n")
    g, repo, wt, _base = _round_over_red_tree(tmp_path, monkeypatch, "SM_T3",
                                              edit=("tests/test_pre.py", src))
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is False
    assert not data.get("external_blocker"), "the round added a failure of its own"
    # #5254 clause 1: the by-node batch aborts on `test_added_by_this_round`, and the
    # recovery re-probes its file whole at base, which reproduces
    # `test_already_broken` there. Under #4649 clause 1 a red in a touched file is
    # the base's when the same node is red at base, so once the base CAN answer it
    # does, and only the node base never had is the round's. This test used to see
    # both charged because the abort left the rung unable to ask — the same
    # attribution `test_a_node_the_round_added_to_a_touched_file_cannot_be_excused_
    # at_base` now pins, and `test_a_touched_file_node_that_reproduces_at_base_is_
    # the_bases` has pinned all along.
    assert set(data["new_failures"]) == {"tests/test_pre.py::test_added_by_this_round"}
    assert set(data["pre_existing_failures"]) == {"tests/test_pre.py::test_already_broken"}
    assert "1 of 2 failures are new in this round" in detail, detail


def test_a_probe_that_could_not_run_says_so_instead_of_reporting_zero(tmp_path):
    """Found by running this against real history: handed a python with no
    pytest, the probe reported "0 already failing" and blamed the round. Both
    "nothing pre-existing" and "pytest never ran" are an empty set, and only
    one of them is an answer — a silent downgrade is indistinguishable from
    success. The verdict is the same (no exemption, fail closed); the note is
    not."""
    repo, base = _repo_with_failing_test(tmp_path)
    # A python that exists and runs, but cannot import pytest — the exact
    # shape that produced the silent zero (a `.resolve()` on the venv symlink
    # landed on the bare uv interpreter).
    stub = tmp_path / "python-without-pytest"
    stub.write_text("#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n",
                    encoding="utf-8")
    stub.chmod(0o755)
    failed, note = G._failures_at_base(stub, repo, base,
                                       ["tests/test_pre.py::test_already_broken"],
                                       tmp_path / "scratch")
    assert failed == set()
    assert "INCONCLUSIVE" in note, note
    assert "already failing" not in note

    # A binary that does not exist at all takes the exception path, which is
    # also named rather than silent.
    failed, note = G._failures_at_base(Path("/nonexistent/python"), repo, base,
                                       ["tests/test_pre.py::test_already_broken"],
                                       tmp_path / "scratch")
    assert failed == set() and "baseline probe failed" in note


# ---------------------------------------------------------------------------
# Preflight: the two refusals that are about the live tree, not the diff
# ---------------------------------------------------------------------------

def test_an_empty_diff_carries_no_exemption(live_repo, tmp_path, monkeypatch):
    """The counterfactual that keeps the preflight exemption honest. "No
    changes to promote" is also a preflight failure and is entirely the
    round's own — widening an exemption is how it becomes an open door."""
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt2"
    git(live_repo, "worktree", "add", "-q", "-b", "empty", str(wt), base)
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, detail, data = g.rung_preflight()
    assert ok is False and "no changes to promote" in detail
    assert not data.get("external_blocker")
    git(live_repo, "worktree", "remove", "--force", str(wt))


# ---------------------------------------------------------------------------
# The tree is shared: rebase and retest, tolerate dirt that is not ours
#
# A human commits to `main` while a round is open. Until 2026-09-09 that was
# "something landed under you; abort and re-cut" — the round's diff thrown away
# to be reapplied by hand onto a base one commit newer — and any uncommitted
# edit anywhere in production was a refusal, which cost #447 587 lines while
# an unrelated file sat modified for an hour. The rebase is the reapplication,
# done by git; the ladder below it is the retest; and dirt is a problem only
# when it is in the round's own files.
# ---------------------------------------------------------------------------

def _round(live_repo, tmp_path, name, base, edit=("app/m.py", "V = 2\n")):
    wt = tmp_path / f"wt_{name}"
    git(live_repo, "worktree", "add", "-q", "-b", f"automod/{name}", str(wt), base)
    rel, body = edit
    (wt / rel).parent.mkdir(parents=True, exist_ok=True)
    (wt / rel).write_text(body, encoding="utf-8")
    git(wt, "add", "-A"); git(wt, "commit", "-q", "-m", f"round {name}")
    return wt


def _land_on_main(live_repo, rel, body, msg="landed underneath"):
    (live_repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (live_repo / rel).write_text(body, encoding="utf-8")
    git(live_repo, "add", "-A"); git(live_repo, "commit", "-q", "-m", msg)
    return git(live_repo, "rev-parse", "HEAD").stdout.strip()


def test_a_moved_main_is_rebased_onto_and_the_gate_continues(live_repo, tmp_path, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = _round(live_repo, tmp_path, "r1", base)
    candidate = git(wt, "rev-parse", "HEAD").stdout.strip()
    new_main = _land_on_main(live_repo, "app/other.py", "y = 1\n")

    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, detail, data = g.rung_preflight()

    assert ok is True, detail
    assert data["rebased"]["from"] == base and data["rebased"]["onto"] == new_main
    assert data["rebased"]["old_head"] == candidate
    assert g.report.base == new_main, "gate.json is what land reads its base from"
    assert g.report.head == git(wt, "rev-parse", "HEAD").stdout.strip() != candidate
    assert git(live_repo, "merge-base", "--is-ancestor", new_main, g.report.head).returncode == 0
    # Only the round's own change is its diff — not the commit that landed.
    assert g.report.changed_paths == ["app/m.py"]
    assert "rebased" in detail and "on top of what landed" in detail


def test_a_rebase_conflict_names_the_files_and_leaves_the_worktree_as_it_was(live_repo, tmp_path, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = _round(live_repo, tmp_path, "r2", base)
    candidate = git(wt, "rev-parse", "HEAD").stdout.strip()
    _land_on_main(live_repo, "app/m.py", "V = 99  # the same line, from main\n")

    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, detail, data = g.rung_preflight()

    assert ok is False
    assert data.get("external_blocker") is True, "someone else's change collided; not the round's fault"
    assert data["conflicts"] == ["app/m.py"] and "app/m.py" in detail
    assert git(wt, "rev-parse", "HEAD").stdout.strip() == candidate, "aborted, not half-applied"
    assert git(wt, "status", "--porcelain").stdout.strip() == ""
    assert not (wt / ".git" / "rebase-merge").exists() and not (wt / ".git" / "rebase-apply").exists()


def test_a_worktree_with_uncommitted_changes_is_not_rebased_and_that_is_its_own(live_repo, tmp_path, monkeypatch):
    """Autostashing would carry those changes across silently — and they are
    not in the round's diff either way. The round is told to commit."""
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = _round(live_repo, tmp_path, "r3", base)
    (wt / "app" / "half_done.py").write_text("z = 1\n", encoding="utf-8")
    _land_on_main(live_repo, "app/other.py", "y = 1\n")

    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, detail, data = g.rung_preflight()
    assert ok is False and "commit" in detail
    assert not data.get("external_blocker"), "the worktree's own state is the round's own"


def test_uncommitted_live_edits_outside_the_diff_are_tolerated_and_recorded(live_repo, tmp_path, monkeypatch):
    """#447. A fast-forward of disjoint paths never touches the file the
    human is editing; refusing on any dirt at all is what cost 587 lines."""
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = _round(live_repo, tmp_path, "r4", base)
    (live_repo / "app" / "someone_elses_wip.py").write_text("x = 1\n", encoding="utf-8")

    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, detail, data = g.rung_preflight()
    assert ok is True, detail
    assert data["dirty_tolerated"] == ["app/someone_elses_wip.py"]
    assert "tolerating 1 uncommitted live path" in detail


def test_uncommitted_live_edits_in_the_rounds_own_files_are_refused_by_name(live_repo, tmp_path, monkeypatch):
    """Two writers on one file. git would refuse the fast-forward anyway; the
    gate says which file, before the pool is paused for a landing.

    #1038 added the three assertions at the end. The refusal used to end "commit
    or stash the live edit, then gate again", and that second option is a hazard
    wearing a fix: the live checkout's stash stack is ONE global LIFO list shared
    by every author, so obeying the sentence has already destroyed work — on
    2026-09-11 a round implementing an unrelated item popped #573's recovered
    136-line diff out of it, leaving a hand-written re-stash as the only copy.
    Naming EVERY overlapping path is the other half of the pin: one path plus an
    implication is what sends a reader to the wrong editor when two people are
    mid-edit, which is exactly the case the refusal exists for."""
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = _round(live_repo, tmp_path, "r5", base)
    (wt / "app" / "second.py").write_text("S = 2\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "round r5 also changes app/second.py")
    (live_repo / "app" / "m.py").write_text("V = 1  # being edited live\n", encoding="utf-8")
    (live_repo / "app" / "second.py").write_text("S = 'theirs'\n", encoding="utf-8")

    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, detail, data = g.rung_preflight()
    assert ok is False
    assert data.get("external_blocker") is True
    assert data["overlap"] == ["app/m.py", "app/second.py"]
    assert all(p in detail for p in data["overlap"]), \
        f"the refusal names only some of the two-writer paths: {detail}"
    assert "stash" not in detail.lower(), (
        "the live tree's stash stack is shared by every author, so this refusal "
        f"may only ask for a report. Got: {detail}")


def test_an_untracked_live_file_the_round_creates_is_an_overlap(live_repo, tmp_path, monkeypatch):
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = _round(live_repo, tmp_path, "r6", base, edit=("app/new.py", "N = 1\n"))
    (live_repo / "app" / "new.py").write_text("N = 'theirs'\n", encoding="utf-8")

    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, detail, data = g.rung_preflight()
    assert ok is False and data.get("external_blocker") is True
    assert data["overlap"] == ["app/new.py"]


def test_the_retest_judges_the_change_on_top_of_what_landed(tmp_path, monkeypatch):
    """The point of rebasing rather than refusing: the build that will be live
    is the round's change PLUS what landed, and nothing had tested that. Here
    `main` lands a test the round's change breaks. After the rebase, the tests
    rung fails — and the base probe says that test passes at the new base, so
    the failure is the round's own, not an exemption."""
    live = tmp_path / "live"
    (live / "app").mkdir(parents=True); (live / "tests").mkdir()
    git(tmp_path, "init", "-q", "-b", "main", str(live))
    git(live, "config", "user.email", "t@e.com"); git(live, "config", "user.name", "t")
    (live / "app" / "__init__.py").write_text("", encoding="utf-8")
    (live / "app" / "m.py").write_text("V = 1\n", encoding="utf-8")
    (live / "tests" / "test_smoke.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    git(live, "add", "-A"); git(live, "commit", "-q", "-m", "base")
    base = git(live, "rev-parse", "HEAD").stdout.strip()

    monkeypatch.setattr(G.W, "WORK_ROOT", tmp_path / "work")
    wt = tmp_path / "work" / "SM_RT" / "home" / "lloyd"
    wt.parent.mkdir(parents=True)
    git(live, "worktree", "add", "-q", "-b", "automod/SM_RT", str(wt), base)
    (wt / "app" / "m.py").write_text("V = 2\n", encoding="utf-8")
    git(wt, "add", "-A"); git(wt, "commit", "-q", "-m", "round: V = 2")

    # Meanwhile main lands a test that pins V == 1.
    (live / "tests" / "test_v.py").write_text("from app.m import V\n\ndef test_v_is_one():\n    assert V == 1\n",
                                              encoding="utf-8")
    git(live, "add", "-A"); git(live, "commit", "-q", "-m", "pin V")

    monkeypatch.setattr(G, "PYTEST_MIN_COLLECTED", 0)
    monkeypatch.setattr(G, "PYTEST_MIN_PASSED", 0)
    g = _gate_for(live, wt, base, monkeypatch)
    g.python = Path(sys.executable)
    ok, detail, data = g.rung_preflight()
    assert ok is True, detail
    assert (wt / "tests" / "test_v.py").exists(), "the worktree now carries what landed"

    ok, detail, data = g.rung_tests()
    assert ok is False
    assert "tests/test_v.py::test_v_is_one" in data["failed_node_ids"]
    assert not data.get("external_blocker"), "passes at the new base; the round broke it"
    assert data["new_failures"] == ["tests/test_v.py::test_v_is_one"]
    git(live, "worktree", "remove", "--force", str(wt))


# ── vitest in the frontend rung (2026-09-17) ────────────────────────────────

def test_frontend_rung_fails_when_the_unit_tests_fail(live_repo, tmp_path, monkeypatch):
    """`web/` had no test runner until #1199 needed one: a frontend clause had
    no node a gate could grade. A failing vitest run now fails the rung."""
    g, _ = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/x.tsx"], head={}, base={})
    monkeypatch.setattr(G, "_vitest_run", lambda web, timeout=600: (False, "1 failed | 5 passed"))
    ok, reason, _ = g.rung_frontend()
    assert not ok and "vitest failed" in reason and "1 failed" in reason
    monkeypatch.setattr(G, "_vitest_run", lambda web, timeout=600: (True, ""))
    ok, reason, data = g.rung_frontend()
    assert ok and "vitest ok" in reason and data["vitest"] is True


def test_a_box_without_vitest_installed_skips_and_says_so(live_repo, tmp_path, monkeypatch):
    """`node_modules` is untracked. A tree that gained vitest in package.json
    before anyone ran `npm install` must not fail every frontend round — and
    must not read as tested either."""
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=["web/src/x.tsx"], head={}, base={})
    ok, reason, data = g.rung_frontend()
    assert ok and "vitest SKIPPED (no web/vitest.config.ts)" in reason and data["vitest"] is None
    (wt / "web" / "vitest.config.ts").write_text("export default {}\n")
    ok, reason, data = g.rung_frontend()
    assert ok and "vitest is not installed" in reason and "npm install" in data["vitest_skipped"]


def test_the_web_tree_declares_the_runner_the_rung_looks_for():
    import json as _json
    web = Path(__file__).resolve().parent.parent / "web"
    pkg = _json.loads((web / "package.json").read_text())
    assert "vitest" in pkg["devDependencies"] and pkg["scripts"]["test"] == "vitest run"
    assert (web / "vitest.config.ts").exists()
    assert list((web / "src").rglob("*.test.ts")), "a runner with nothing to run passes nothing"


# ---------------------------------------------------------------------------
# The observe-only vet rung (#679)
# ---------------------------------------------------------------------------

def _vet_round(tmp_path, monkeypatch, *, mode: str = "empty"):
    """A real Gate over a scratch repo, with a head commit of the given `mode`.

    `mode="empty"` empties one non-empty tracked file (a violation);
    `mode="clean"` adds an ordinary text file (a real change set the vet must
    call clean — not the vacuous zero-file diff of a round that committed
    nothing). `app/__init__.py` is committed empty at base in both, because the
    empty check's whole discipline is the file that is *supposed* to be empty.

    Returns (gate, captured ledger events). The round dir is redirected into
    `tmp_path` so the rung cache cannot touch the live state directory, and
    `append_event` is captured rather than written.
    """
    root = tmp_path / "wt"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    for k, v in (("user.email", "vet@example.invalid"), ("user.name", "vet")):
        subprocess.run(["git", "-C", str(root), "config", k, v], check=True)
    (root / "app").mkdir()
    (root / "app" / "service.py").write_text("def handle(e):\n    return e\n")
    (root / "app" / "__init__.py").write_text("")          # legitimately empty
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    if mode == "empty":
        (root / "app" / "service.py").write_text("")
        subject = "clobbered"
    elif mode == "clean":
        (root / "app" / "new_text.py").write_text("X = 1\n")
        subject = "an ordinary change"
    else:
        raise AssertionError(f"unknown mode {mode!r}")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", subject], check=True)

    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", events.append)
    monkeypatch.setattr(G.W, "round_dir", lambda *a, **k: tmp_path / "round")
    g = G.Gate("SM_VET_ROUND", root, base)
    return g, events


def test_the_ladder_runs_the_vet_records_its_findings_and_blocks_nothing(tmp_path, monkeypatch):
    """Clause 5, end to end: the real ladder, the real rung, a real git repo.

    Only `vet` is the real method; the other ten rungs are stubbed, because what
    is under test is that the ladder itself calls the vet on every round, that
    the finding lands in the round's gate report, and that a violation cannot
    turn the round red — the soak that decides whether it may block has not run.
    """
    g, events = _vet_round(tmp_path, monkeypatch)
    for name in ("preflight", "static", "frontend", "tests", "prompt_surface",
                 "review", "venv", "canary_boot", "canary_smoke", "drill"):
        monkeypatch.setattr(g, f"rung_{name}", lambda n=name: (True, f"stub {n}", {}))

    report = g.run()

    assert report.ok, "an observe-only rung must never decide a round"
    vet_rungs = [r for r in report.rungs if r.name == "vet"]
    assert len(vet_rungs) == 1, [r.name for r in report.rungs]
    rung = vet_rungs[0]
    assert rung.ok is True
    assert rung.detail.startswith("observe-only:"), rung.detail
    assert [v["path"] for v in rung.data["vet"]["violations"]] == ["app/service.py"]
    assert rung.data["vet"]["counts"] == {"empty_file": 1}
    assert rung.data["vet"]["labels"] == ["empty_file:app/service.py"]
    assert rung.data["vet"]["observe_only"] is True
    # Recorded where the soak will read it: the event survives the worktree,
    # gate.json does not.
    ev = [e for e in events if e.get("rung") == "vet"]
    assert len(ev) == 1, events
    assert ev[0]["ok"] is True
    assert ev[0]["vet"]["counts"] == {"empty_file": 1}
    assert ev[0]["vet"]["labels"] == ["empty_file:app/service.py"]
    assert "observe-only" in ev[0]["detail"]


def test_a_clean_round_records_the_vet_ran_rather_than_recording_nothing(tmp_path, monkeypatch):
    """The soak's denominator is "the vet ran", which needs a green record too.

    A rung that recorded only findings would make an unexecuted `vet`
    indistinguishable from a clean one across a month of landings.
    """
    g, events = _vet_round(tmp_path, monkeypatch, mode="clean")
    ok, detail, data = g.rung_vet()
    assert ok is True
    assert detail.startswith("observe-only: clean"), detail
    assert data["vet"]["violations"] == []
    assert data["vet"]["totals"]["files"] >= 1
    assert data["vet"]["totals"]["max_diff_lines"] == 12_000
    # `observe_only: True` on a clean record, not just on a dirty one: the soak
    # counts landings, and a count that only appears with findings cannot be a
    # denominator.
    assert data["vet"]["observe_only"] is True
    assert data["vet"]["labels"] == []

    # And on the ladder it is a rung every round, not one that appears when it
    # has something to say. Every other rung is stubbed — the real `static` here
    # would import the candidate, which is not this test's subject.
    for name in ("preflight", "static", "frontend", "tests", "prompt_surface",
                 "review", "venv", "canary_boot", "canary_smoke", "drill"):
        monkeypatch.setattr(g, f"rung_{name}", lambda n=name: (True, f"stub {n}", {}))
    report = g.run()
    assert [r.name for r in report.rungs if r.name == "vet"] == ["vet"]
    clean_ev = [e for e in events if e.get("rung") == "vet"]
    assert len(clean_ev) == 1 and clean_ev[0]["vet"]["counts"] == {}


def test_a_vet_that_could_not_run_is_recorded_as_unevaluated_not_clean(tmp_path, monkeypatch):
    """Clause 4 at the seam that consumes it: the rung keeps the distinction."""
    g, events = _vet_round(tmp_path, monkeypatch)
    monkeypatch.setattr(G.V, "vet_change_set",
                        lambda *a, **k: G.V.VetResult(status=G.V.UNEVALUATED,
                                                      reason="git ls-tree failed"))
    ok, detail, data = g.rung_vet()
    assert ok is True, "an unevaluated vet is a finding about the gate, not a red round"
    assert data["vet"]["status"] == G.V.UNEVALUATED
    assert data["vet"]["violations"] == []
    assert "UNEVALUATED" in detail and "git ls-tree failed" in detail
    assert "clean" not in detail, "an unread change set must never read as clean"


# ---------------------------------------------------------------------------
# The review rung's own parse boundary: an unreadable verdict is the rail, not
# a judgment of the diff (#1443)
# ---------------------------------------------------------------------------

# The shape a grader actually returned on SM_20260916_032218, SM_20260922_100227
# and SM_20260924_104224: every clause graded `met`, but keyed `id`/`status`
# instead of `clause`/`verdict`, so not one clause index was readable.
_ALIAS_CLAUSES = [
    {"id": 1, "status": "met", "evidence_path": "app/x.py", "evidence_line": 3,
     "test_node_id": "tests/test_x.py::test_one", "how_verified": "ran", "note": "ran it"},
    {"id": 2, "status": "met", "evidence_path": "app/x.py", "evidence_line": 9,
     "test_node_id": "tests/test_x.py::test_two", "how_verified": "ran", "note": "ran it"},
]


class _ReviewGate(G.Gate):
    """Enough state for `rung_review` to run against a stubbed grader."""

    def __init__(self, tmp_path):
        super().__init__("SM_UNREAD", tmp_path, "a" * 40, item_id=7)
        self.report.changed_paths = ["app/x.py", "tests/test_x.py"]
        self.report.rungs.append(G.RungResult("tests", True, "ok", 1.0, {"passed": 10}))


def _stub_grader(monkeypatch, tmp_path, structured):
    """Record the rung's ledger events and the grading turns it spent."""
    from scripts.automod import review as RV
    events: list[dict] = []
    calls: list[dict] = []

    def grade(**kw):
        calls.append(kw)
        return {"ok": True, "error": "", "session_id": "sess_r", "structured": structured,
                "structured_error": "", "text": "", "stop_reason": "stop", "duration_s": 1.0}

    monkeypatch.setattr(G.S, "append_event", lambda e, **k: events.append(e))
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: [])
    monkeypatch.setattr(G.W, "round_dir", lambda rid: tmp_path / "round")
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b",
        "clauses": ["clause one holds", "clause two holds"], "path": ""})
    monkeypatch.setattr(RV, "grade", grade)
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])
    return events, calls


def test_clause_entries_with_no_usable_index_are_an_external_rail_failure(tmp_path, monkeypatch):
    """Zero readable clause indexes is the rail failing, not the round refused.

    The three rounds this exists for each lost one review attempt of two to it,
    while the second reader had in fact approved every clause. An unreadable
    verdict must land on the same side of the ledger as an unreachable grader:
    the rung fails, the event is non-blocking, and nothing is charged.
    """
    obj = {"premise": "sound", "summary": "APPROVE — all four clauses met",
           "clauses": _ALIAS_CLAUSES, "test_honesty": [], "seams_unverified": []}
    events, calls = _stub_grader(monkeypatch, tmp_path, obj)

    ok, detail, data = _ReviewGate(tmp_path).rung_review()
    assert ok is False, "an unreadable review is never a pass"
    assert data["external_blocker"] is True, "the rail, not the diff"
    assert "review_retry" not in data and "review_attempt" not in data, \
        "a rail failure must not arrive as a refusal that names an attempt"
    ev = events[-1]
    assert ev["event"] == "review" and ev["ok"] is False and ev["blocking"] is False, ev

    # And the attempt really is not spent: refusal accounting counts graded
    # (`ok`) events only, so a re-gate over the recorded rail failure still
    # grades rather than reporting exhaustion.
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: list(events))
    ok2, detail2, data2 = _ReviewGate(tmp_path).rung_review()
    assert ok2 is False and data2["external_blocker"] is True
    assert "abort and report" not in detail2, detail2
    assert len(calls) == 2, "the grader is asked again, not written off"


def test_the_unreadable_verdict_names_the_grader_keys_not_a_refusal_to_act_on(tmp_path, monkeypatch):
    """The author reading `gate.json` has to see that nothing was graded.

    "clause N partial: not addressed by the grader" beside "fix what it names"
    is a contradiction: it sends an author to change four clauses the grader
    never judged. The finding names the keys the grader really used instead.
    """
    obj = {"premise": "sound", "summary": "APPROVE", "clauses": _ALIAS_CLAUSES,
           "test_honesty": [], "seams_unverified": []}
    _stub_grader(monkeypatch, tmp_path, obj)

    ok, detail, data = _ReviewGate(tmp_path).rung_review()
    assert ok is False
    assert "could not be read" in detail, detail
    for key in ("id", "status", "evidence_path", "test_node_id", "how_verified"):
        assert key in detail, f"the finding must name the key it found: {key} not in {detail}"
    assert "not addressed by the grader" not in detail, detail
    assert "fix what it names" not in detail, detail
    # It says what broke, in terms the author cannot mistake for work.
    assert "none carried a usable 1-based `clause` index" in detail, detail
    assert "not a judgment of the diff" in detail, detail
    assert data["external_blocker"] is True and data["review_session"] == "sess_r"


# ── #1322: one "is this a test file?" for every site, read from pytest.ini ──

def test_the_testpath_predicate_reads_pytest_ini_and_owns_the_harness_suite(tmp_path):
    """The review rung built its changed-test set with `startswith("tests/")`
    while the tests rung ran bare `pytest`, whose `testpaths` include
    `app/harness/tests` — so every clause pinned there was downgraded
    (SM_20260921_030016, four of five). The list comes from the file, not
    from a second literal."""
    from scripts.automod import testpaths as TP
    root = Path(__file__).resolve().parents[1]
    assert TP.read_testpaths(root) == ("tests", "app/harness/tests", "scripts")
    assert TP.is_test_file("app/harness/tests/test_x.py", root)
    assert TP.is_test_file("app/harness/tests/conftest.py", root)
    assert TP.is_test_file("tests/test_x.py", root)
    assert TP.is_test_file("scripts/test_helper.py", root)
    # `scripts` is walked, not a test tree: its code is code.
    assert not TP.is_test_file("scripts/automod/review.py", root)
    assert not TP.is_test_file("app/harness/loop.py", root)
    assert TP.pick_test_files(["app/harness/loop.py", "app/harness/tests/test_x.py",
                               "tests/test_y.py", "eval/q.yaml"], root) == [
        "app/harness/tests/test_x.py", "tests/test_y.py"]

    # Read, not restated: another pytest.ini gives another answer, and none
    # at all is the root `tests/` reading the tree grew up with.
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = spec\n")
    assert TP.read_testpaths(tmp_path) == ("spec",)
    assert TP.is_test_file("spec/test_x.py", tmp_path)
    assert not TP.is_test_file("tests/test_x.py", tmp_path)
    bare = tmp_path / "bare"; bare.mkdir()
    assert TP.read_testpaths(bare) == ("tests",)
    assert not TP.is_test_file("app/harness/tests/test_x.py", bare)


def test_the_review_rung_builds_its_changed_tests_through_the_predicate():
    """Widening one site moves the refusal to the next (the item's finding:
    14 sites). No review-path module may keep a root-only literal."""
    root = Path(__file__).resolve().parents[1]
    for rel in ("scripts/automod/gate.py", "scripts/automod/review.py",
                "scripts/automod/review_tools.py"):
        src = (root / rel).read_text()
        assert 'startswith("tests/")' not in src, rel
        assert "TP." in src, rel
    gate_src = (root / "scripts/automod/gate.py").read_text()
    assert "changed_tests = TP.pick_test_files(changed, self.worktree)" in gate_src


def test_the_tests_rung_partial_narrowing_counts_a_harness_test_as_a_test(tmp_path):
    """The partial run reads the same predicate: a delta touching only a
    harness test is a test-only delta, one touching harness code is not."""
    repo = tmp_path / "wt"
    (repo / "app" / "harness" / "tests").mkdir(parents=True)
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True,
                                    text=True, check=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@e"); run("config", "user.name", "t")
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests app/harness/tests\n")
    (repo / "app" / "harness" / "loop.py").write_text("X = 1\n")
    (repo / "app" / "harness" / "tests" / "test_h.py").write_text("def test_h():\n    pass\n")
    run("add", "-A"); run("commit", "-q", "-m", "base")
    old = run("rev-parse", "HEAD").stdout.strip()
    (repo / "app" / "harness" / "tests" / "test_h.py").write_text("def test_h():\n    assert 1\n")
    run("commit", "-qam", "test only")
    head = run("rev-parse", "HEAD").stdout.strip()
    g = G.Gate.__new__(G.Gate)
    g.worktree, g.base = repo, "BASE"
    g.report = type("R", (), {"head": head})()
    g._reuse_load = lambda: {"tests": {"base": "BASE", "head": old, "ts": time.time()}}
    assert g._tests_delta_only() == ["app/harness/tests/test_h.py"]
    (repo / "app" / "harness" / "loop.py").write_text("X = 2\n")
    run("commit", "-qam", "code")
    g.report.head = run("rev-parse", "HEAD").stdout.strip()
    assert g._tests_delta_only() is None, "a code path in the delta is a full run"


# ── #1755: the honesty checker has no standing to refuse its own round ───────

_CLAIMED = [{"clause": i, "verdict": "met", "evidence_path": "app/x.py",
             "evidence_line": 3, "test_node_id": "tests/test_target.py::test_new_pattern",
             "how_verified": "read", "note": "read it"} for i in (1, 2)]


def _checker_round(tmp_path, *, touch_checker: bool):
    """A committed round that adds a test quoting a dishonesty shape in CODE.

    `assert True` and `or True` are matched by the live `_HONESTY_PATTERNS`
    exactly as written here, so the fixture needs no string concatenation to be
    found: what differs between the two cases is only whether the same commit
    also edits `scripts/automod/review.py`, which is the one fact the standing
    rule turns on.
    """
    live = tmp_path / "live"
    (live / "app").mkdir(parents=True)
    (live / "tests").mkdir()
    (live / "scripts" / "automod").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(live))
    git(live, "config", "user.email", "t@e.com")
    git(live, "config", "user.name", "t")
    (live / "app" / "x.py").write_text("".join(f"V{i} = {i}\n" for i in range(1, 11)),
                                       encoding="utf-8")
    (live / "scripts" / "automod" / "review.py").write_text("PATTERN = 1\n", encoding="utf-8")
    (live / "tests" / "test_target.py").write_text(
        "def test_existing():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    git(live, "add", "-A")
    git(live, "commit", "-q", "-m", "base")
    base = git(live, "rev-parse", "HEAD").stdout.strip()

    (live / "app" / "x.py").write_text("".join(f"V{i} = {i}\n" for i in range(1, 12)),
                                       encoding="utf-8")
    (live / "tests" / "test_target.py").write_text(
        "def test_existing():\n    assert 1 + 1 == 2\n\n"
        "def test_new_pattern():\n    ok = 1 or True\n    assert True\n", encoding="utf-8")
    changed = ["app/x.py", "tests/test_target.py"]
    if touch_checker:
        (live / "scripts" / "automod" / "review.py").write_text("PATTERN = 2\n", encoding="utf-8")
        changed.insert(0, "scripts/automod/review.py")
    git(live, "add", "-A")
    git(live, "commit", "-q", "-m", "round: adds a test that quotes the pattern")
    return live, base, changed


def _review_rung(tmp_path, monkeypatch, live, base, changed, *, claimed=None):
    """Run the real review rung over `live` with only the model turn stubbed.

    `honesty_prechecks_with_standing` is deliberately NOT stubbed: which severity
    a finding ends up with, and whether `decide` may refuse on it, is what these
    two tests are about, and stubbing it would test the stub. `claimed` replaces
    the grader's clause answers, which is how a caller puts a citation the live
    rail cannot resolve into a note (#2494).
    """
    from scripts.automod import backlog as _BK, review as RV
    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, **k: events.append(e))
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: [])
    monkeypatch.setattr(G.S, "is_halted", lambda: False)
    monkeypatch.setattr(G.S, "is_broken", lambda: False)
    monkeypatch.setattr(G.S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(G.W, "round_dir", lambda rid: tmp_path / "round")
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b",
        "clauses": ["clause one holds", "clause two holds"], "path": ""})
    monkeypatch.setattr(RV, "grade", lambda **kw: {
        "ok": True, "error": "", "session_id": "sess_h", "structured_error": "",
        "structured": {"premise": "sound", "summary": "APPROVE — both clauses met",
                       "clauses": _CLAIMED if claimed is None else claimed,
                       "test_honesty": [], "seams_unverified": []},
        "text": "", "stop_reason": "stop", "duration_s": 1.0})
    # `rung_review` imports `backlog` inside the method, so the patch goes on the
    # module object rather than an attribute of `gate`, and the item these rounds
    # would write is the live one.
    noted: list[list] = []
    monkeypatch.setattr(_BK, "note_review_advisories", lambda *a, **k: noted.append(list(a)))
    monkeypatch.setattr(_BK, "orphan_stale_amendments", lambda *a, **k: [])
    monkeypatch.setattr(_BK, "retriage_marks", lambda p: {})
    g = G.Gate("SM_STALE", live, base, live_root=live, item_id=7)
    g.report.changed_paths = changed
    g.report.rungs.append(G.RungResult("tests", True, "ok", 1.0, {"passed": 10}))
    ok, detail, data = g.rung_review()
    return ok, detail, data, events, noted


def test_a_round_editing_the_checker_is_not_refused_by_the_checker_it_replaces(tmp_path, monkeypatch):
    """The pre-change detector cannot convict the diff that changes it (#1755, clause 1).

    SM_20260928_210355 lost its second and last review attempt to four findings of
    exactly this kind: it was editing `honesty_prechecks`, and the LIVE module —
    the version with the rule it was adding — called its own new test fixtures
    `assert True` and `a new skip marker`. The finding is kept as advisory here,
    not dropped, and the demotion is said in the rung's recorded detail.
    """
    from scripts.automod import review as RV
    live, base, changed = _checker_round(tmp_path, touch_checker=True)
    ok, detail, data, events, _ = _review_rung(tmp_path, monkeypatch, live, base, changed)

    pre = [p for p in events[-1]["prechecks"] if p.get("demoted_from") == "blocking"]
    assert pre, f"the round's own pattern is still found, demoted: {events[-1]['prechecks']}"
    assert {p["severity"] for p in pre} == {"advisory"}, pre
    assert "scripts/automod/review.py" in RV.stale_honesty_modules(changed), \
        "the rule keys off the round's own changed paths"
    assert ok is True, f"a demoted finding cannot alone refuse the round: {detail}"
    assert "stale-by-construction" in detail, detail
    assert "scripts/automod/review.py" in detail, detail
    assert data["honesty_note"] and "demoted to advisory" in data["honesty_note"], data


def test_the_same_quoted_pattern_still_refuses_a_round_that_leaves_the_checker_alone(tmp_path, monkeypatch):
    """The other half: touching nothing but the test still costs the round (#1755, clause 2).

    Without this the fix would be an escape hatch — any round could add one line
    to `review.py` and stop answering the honesty check. The two rounds differ in
    exactly one changed path, and the verdict differs.
    """
    live, base, changed = _checker_round(tmp_path, touch_checker=False)
    ok, detail, data, events, _ = _review_rung(tmp_path, monkeypatch, live, base, changed)

    blocking = [p for p in events[-1]["prechecks"] if p["severity"] == "blocking"]
    assert blocking, f"an unedited checker keeps its standing: {events[-1]['prechecks']}"
    assert all("demoted_from" not in p for p in blocking), blocking
    assert ok is False and "review sent it back" in detail, detail
    assert data["honesty_note"] == "", "nothing to explain when nothing was demoted"


# Built at runtime so THIS diff carries no sha-shaped token of its own: the LIVE
# rail grading this round is the version that refuses a note for naming one, and
# this round edits that rail (#2494).
_PHANTOM_SHA = "0f" * 6
_CLAIMED_SHA = [{"clause": i, "verdict": "met", "evidence_path": "app/x.py",
                 "evidence_line": 3, "test_node_id": "tests/test_target.py::test_new_pattern",
                 "how_verified": "read",
                 "note": f"the pin is the token {_PHANTOM_SHA}, which no repo resolves"}
                for i in (1, 2)]


def test_a_review_that_stood_the_sha_rail_down_says_so_on_the_row(tmp_path, monkeypatch):
    """A PASS that leaned on a demoted citation and a PASS the rail agreed with
    must not be the same sentence (#2494 clause 3).

    This is the boundary the unit tests cannot cross: `rung_review` builds the
    row, so only the real rung shows that `parse_review`'s `citation_note`
    reaches `honesty_note` — the field the landing report and `gate.json` read —
    beside the honesty one, and that the demoted finding still rides to the
    ledger on its clause entry. Both clauses are `met` here, which is precisely
    the state #2492's rounds reached and lost.
    """
    live, base, changed = _checker_round(tmp_path, touch_checker=True)
    ok, detail, data, events, _ = _review_rung(tmp_path, monkeypatch, live, base, changed,
                                               claimed=_CLAIMED_SHA)

    assert ok is True, f"the rail this round edits cannot void its own grading: {detail}"
    note = data["honesty_note"]
    assert note, "a review that stood a rail down cannot look silent"
    assert "sha citation rail stale-by-construction" in note, note
    assert "scripts/automod/review.py" in note, "the note names the rail file it stands down"
    assert "2 clause(s)" in note, note
    assert "honesty checker stale-by-construction" in note and " | " in note, \
        "the two standing sentences share the field, neither overwrites the other"
    assert "sha citation rail" in detail, "the sentence reaches the rung's own detail"
    cited = [c for c in events[-1]["clauses"] if c.get("citation_advisory")]
    assert len(cited) == 2, events[-1]["clauses"]
    assert all(_PHANTOM_SHA in c["citation_advisory"][0] for c in cited), cited
    assert all(not c.get("citation_unresolved") for c in events[-1]["clauses"]), \
        "a demoted finding never lands on the key that refuses"


def test_a_review_the_sha_rail_still_voids_carries_no_standing_note(tmp_path, monkeypatch):
    """The other half at the row: the byte-identical grader answers on a round
    that leaves both rail modules out of its diff, and the grading is voided
    exactly as it was on `SM_20261009_175904` — `external_blocker`, no attempt
    spent, and no standing note, because nothing was demoted (#2494 clause 2's
    second half, measured where the void actually happens).
    """
    live, base, changed = _checker_round(tmp_path, touch_checker=False)
    ok, detail, data, _events, _ = _review_rung(tmp_path, monkeypatch, live, base, changed,
                                                claimed=_CLAIMED_SHA)

    assert ok is False and data["external_blocker"] is True, detail
    assert _PHANTOM_SHA in detail, "the void names the token it could not resolve"
    assert "sha citation rail" not in str(data.get("honesty_note", "")), \
        "the void path returns before any note is built: nothing was demoted"



# ── the second reader on a review refusal (#1903) ──────────────────────────
#
# What the rung puts on the ledger and what it costs. Which blocks are askable,
# what the reader is shown, and what its answer may do are pinned in
# tests/test_automod_review.py; here the question is the row and the attempt.

# A refusal made of one synthesized clause verdict — the grader filed no finding
# of its own, which is the shape that refused SM_20260916_032218,
# SM_20260922_100227 and SM_20260924_104224, and the shape the reader exists for.
from scripts.automod import review as RV

# A refusal whose ONLY blocking entry is a vacuous-assertion finding: the shape
# the precheck finds by regex, which no reader looking at the diff can retire.
_UNMET_HONESTY = {"premise": "sound", "summary": "GATE_SUMMARY_SENTINEL",
                  "clauses": [{"clause": 1, "verdict": "met", "note": "as graded",
                               "evidence_path": "", "evidence_line": 0,
                               "test_node_id": "", "how_verified": ""}],
                  "test_honesty": [{"file": "tests/test_x.py", "line": 4,
                                    "pattern": "`or True`", "severity": "blocking",
                                    "actionable_in_round": True,
                                    "problem": "the assertion can never fail",
                                    "proof": {"kind": "command", "ref": "false",
                                              "expects": "fail"}}],
                  "seams_unverified": []}


_UNMET_ONE = {"premise": "sound", "summary": "GATE_SUMMARY_SENTINEL nothing else approved",
              "clauses": [{"clause": 1, "verdict": "unmet", "note": "GATE_ENTRY_SENTINEL no "
                           "second reader is wired", "evidence_path": "", "evidence_line": 0,
                           "test_node_id": "", "how_verified": ""}],
              "test_honesty": [], "seams_unverified": []}


def _confirm_reader(monkeypatch, *, retire=True, answer=None, error=""):
    """Put the policy on and replace the grader transport the reader uses.

    `RV.grade` (the first pass) stays the stub `_stub_grader` installed, so the
    only turns counted here are the reader's.
    """
    from scripts.automod import review as RV
    turns: list[dict] = []

    def run_grader(**kw):
        turns.append(kw)
        if error:
            return {"ok": False, "error": error, "text": "", "session_id": "sess_confirm"}
        return {"ok": True, "error": "", "session_id": "sess_confirm",
                "structured": answer if answer is not None
                else {"retire": retire, "reason": "checked the diff: the pin is on the line it names"}}
    monkeypatch.setattr(RV, "confirm_policy", lambda: True)
    monkeypatch.setattr(RV, "run_grader", run_grader)
    # One clause, so the refusal under test is one entry long and the reader's
    # turn count is the thing being counted rather than a missing clause.
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "path": "",
        "clauses": ["a grader-judgement refusal is confirmed before it costs an attempt"]})
    return turns


def test_a_bare_node_id_from_the_grader_holds_at_the_rung_that_refused_it(tmp_path,
                                                                          monkeypatch):
    """The process boundary this fix sits on, end to end. The grader answers in
    another process through `RV.grade`, and `rung_review` builds the resolver's
    whole search set itself — `changed_tests = TP.pick_test_files(changed,
    self.worktree)` — before handing it to `parse_review`. The #2177 nodes in
    test_automod_review.py stop at `parse_review`, so this is where the rung's own
    half is measured: the half that produced the 32 refusals, because
    `changed_paths` carried a test file the grader's bare node id never named.
    """
    (tmp_path / "app").mkdir(); (tmp_path / "tests").mkdir()
    (tmp_path / "app" / "x.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n")
    (tmp_path / "tests" / "test_x.py").write_text(
        "def test_one():\n    assert 1\n\n\ndef test_two():\n    assert 2\n")
    obj = {"premise": "sound", "summary": "GATE_SUMMARY_SENTINEL both clauses met",
           "clauses": [
               {"clause": 1, "verdict": "met", "evidence_path": "app/x.py",
                "evidence_line": 3, "test_node_id": "test_one",
                "how_verified": "ran", "note": "ran it"},
               {"clause": 2, "verdict": "met", "evidence_path": "app/x.py",
                "evidence_line": 6, "test_node_id": "tests/test_x.py::test_two",
                "how_verified": "ran", "note": "ran it"}],
           "test_honesty": [], "seams_unverified": []}
    import json as _json
    sess = tmp_path / "sess.json"
    sess.write_text(_json.dumps({"messages": [{"role": "assistant",
                                               "content": "Checked both clauses."}]}))
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "path": "",
        "clauses": ["a bare node id holds", "a path-qualified node id holds"]})
    monkeypatch.setattr(RV, "grade", lambda *a, **k: {
        "ok": True, "structured": obj, "session_path": str(sess), "seconds": 0.01,
        "attempt": 1, "validated_head": "b" * 40})
    g = _ReviewGate(tmp_path)
    g.rung_changed_paths = lambda: ["app/x.py", "tests/test_x.py"]
    ok, detail, data = g.rung_review()
    assert ok is True, detail
    bare, qualified = data["clauses"]
    assert bare["verdict"] == "met" and "downgraded" not in bare, bare
    assert bare["accepted"] == ["bare node `test_one` resolved to tests/test_x.py, "
                                "a test file this diff changed"], bare
    # The path-qualified sibling keeps its waiver-free record: nothing about its
    # citation had to be completed, so the row carries no `accepted` at all.
    assert qualified["verdict"] == "met", qualified
    assert "downgraded" not in qualified and "accepted" not in qualified, qualified
    # The rung's `changed_paths` for this round was `app/x.py` plus
    # `tests/test_x.py` — the list `rung_changed_paths` returns and the grader's
    # bare id named none of. A bare name that list does NOT define is refused by
    # the same parse boundary two lines later in this file:
    # test_automod_review.py::test_a_bare_name_no_changed_test_defines_is_still_downgraded
    # — re-running this rung on the same commit would only be answered from the
    # ledger, so the strict half is pinned where the decision is made.


# ── #2567: the rung hands its own contract to the sha rail ──────────────────
#
# `RV.grade` is given the whole contract; until #2567 `parse_review` was given only
# its clause COUNT, so the sha rail could not see the text the grader was handed and
# voided a round for echoing a literal its own clause named. These two nodes are the
# boundary: the first is the threading AND the pass it produces, the second is the
# identical grade against a contract that never named the token.

_RAIL_ECHO_TOKEN = "0f" * 6


def _clause_echo_gate(tmp_path, monkeypatch, clauses):
    """A review rung whose grader quotes a token no repo resolves, graded against
    `clauses`, on a round that edits neither `CITATION_RAIL_MODULES` member.

    The worktree is the graded tree and carries the token in no file, so the only
    place it can be corroborated is the contract — and `changed_paths` is app code
    plus a test, never `scripts/automod/review.py` or `gate.py`, so #2494's standing
    rule cannot be the explanation for whatever verdict comes back.
    """
    (tmp_path / "app").mkdir(exist_ok=True); (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "app" / "x.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n")
    (tmp_path / "tests" / "test_x.py").write_text(
        "def test_one():\n    assert 1\n\n\ndef test_two():\n    assert 2\n")
    events, _ = _stub_grader(monkeypatch, tmp_path, None)
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "path": "", "clauses": list(clauses)})
    obj = {"premise": "sound", "summary": "GATE_SUMMARY_SENTINEL graded as asked",
           "clauses": [{"clause": i, "verdict": "met", "evidence_path": "app/x.py",
                        "evidence_line": 3, "test_node_id": "tests/test_x.py::test_one",
                        "how_verified": "ran",
                        "note": ("the rail keeps refusing " + _RAIL_ECHO_TOKEN)
                        if i == 1 else "a clause with no token in it"}
                       for i in range(1, len(clauses) + 1)],
           "test_honesty": [], "seams_unverified": []}
    monkeypatch.setattr(RV, "grade", lambda **kw: {
        "ok": True, "error": "", "session_id": "sess_r", "structured": obj,
        "structured_error": "", "text": "", "stop_reason": "stop", "duration_s": 1.0})
    monkeypatch.setattr(RV, "confirm_policy", lambda: False)
    seen: list[dict] = []
    real = RV.parse_review

    def spy(obj_, **kw):
        seen.append(kw)
        return real(obj_, **kw)

    monkeypatch.setattr(RV, "parse_review", spy)
    g = _ReviewGate(tmp_path)
    g.rung_changed_paths = lambda: ["app/x.py", "tests/test_x.py"]
    ok, detail, data = g.rung_review()
    return ok, detail, data, events, seen


def test_the_rung_hands_the_grader_s_own_clause_texts_to_the_sha_rail(tmp_path,
                                                                      monkeypatch):
    """#2567 clause 5, end to end through the rung: `parse_review` is called with
    `clause_texts` equal to the graded contract's clause list, and the round whose
    grader echoed a token its clause named PASSES instead of being voided.

    The threading is asserted on the recorded kwargs — the same list object's
    contents, `contract["clauses"]`, not a joined string and not the count — because
    that keyword is the whole fix at this boundary; the pass is asserted on the rung's
    own verdict, because threading a value the rail ignores would otherwise be
    invisible. `n_clauses` still carries the length beside it.
    """
    clauses = [f"the rail must KEEP refusing {_RAIL_ECHO_TOKEN}", "clause two holds"]
    ok, detail, data, events, seen = _clause_echo_gate(tmp_path, monkeypatch, clauses)

    assert len(seen) == 1, f"the rung should grade once, saw {len(seen)} parses"
    assert list(seen[0]["clause_texts"]) == clauses, seen[0].get("clause_texts")
    assert seen[0]["n_clauses"] == len(clauses), seen[0]["n_clauses"]
    assert not any(p in " ".join(map(str, seen[0]["changed_paths"]))
                   for p in ("scripts/automod/review.py", "scripts/automod/gate.py")), \
        "this must be the non-rail shape, or #2494's standing rule would explain it"
    assert ok is True, detail
    assert all("citation_unresolved" not in c for c in data["clauses"]), data["clauses"]
    assert events[-1]["ok"] is True and events[-1]["event"] == "review", events[-1]


def test_the_rung_still_voids_a_note_whose_contract_never_named_the_token(tmp_path,
                                                                         monkeypatch):
    """#2567 clause 2 at the boundary it was measured at: the SAME rung, the SAME
    grader note echoing the token, graded against a contract whose clause texts do
    not carry it. The rung does not pass, and the clause row on its ledger event
    still carries the `note cites commit …, which `git cat-file -t` does not resolve
    in the repo under review` finding.

    What the row does NOT carry is what makes this the honest half: a citation the
    graded tree cannot corroborate is recorded as `external_blocker` — the grader
    cited evidence not in the tree — not as a refusal that spends the round's
    attempt. Paired with the node above, the two differ by one clause string and
    nothing else, so the pass there cannot be a rail that stopped working.
    """
    ok, detail, data, events, seen = _clause_echo_gate(
        tmp_path, monkeypatch, ["the rail must KEEP refusing an unresolved commit",
                                "clause two holds"])

    assert len(seen) == 1 and _RAIL_ECHO_TOKEN not in list(seen[0]["clause_texts"])[0]
    assert ok is False, "a token no clause named is still the grader's invention"
    assert _RAIL_ECHO_TOKEN in " ".join(events[-1]["clauses"][0]["citation_unresolved"]), \
        events[-1]["clauses"][0]
    assert "does not resolve" in detail, detail
    assert data["external_blocker"] is True, data
    assert data["external_reason"] == "grader cited evidence not in the graded tree", data
    assert events[-1]["event"] == "review" and events[-1]["ok"] is False, events[-1]


def test_a_refusal_whose_entries_are_all_retired_is_a_pass_that_spent_no_attempt(
        tmp_path, monkeypatch):
    """Clause 4, the overturn half, on the field the charging walk keys on.

    Every blocking entry is retired: the rung returns a pass, its row carries
    `blocking: false` — the field the walk at `gate.py:2494-2505` counts — and
    the vote with its one-line reason is on that same row. The detail says which
    kind of pass it is, so "1 met of 2" is not the same sentence as the round
    that was never refused.
    """
    events, _ = _stub_grader(monkeypatch, tmp_path, _UNMET_ONE)
    turns = _confirm_reader(monkeypatch)
    ok, detail, data = _ReviewGate(tmp_path).rung_review()

    assert ok is True, "a refusal with nothing left standing is a pass"
    assert len(turns) == 1, "one blocking entry, one reader turn"
    assert turns[0]["final_schema"] is RV.CONFIRM_SCHEMA
    ev = events[-1]
    assert ev["blocking"] is False and ev["kind"] == "pass", ev
    assert ev["review_confirm"] == "overturned"
    assert ev["review_confirm_votes"][0]["verdict"] == "retired"
    assert "no review attempt spent" in detail and "GATE_SUMMARY_SENTINEL" in detail
    assert "review_retry" not in data and data.get("review_attempt") == 1

    # The attempt, measured by the walk that charges it. The walk counts the
    # rows with `blocking: true` and asks at `spent + 1`, so an overturned row
    # leaves the round at the attempt it was on before the grading turn: the
    # next grade is still attempt 1 of 2, not 2 of 2.
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: list(events))
    ctx = _ReviewGate(tmp_path)._review_prepare()
    assert isinstance(ctx, dict), ctx
    assert ctx["attempt"] == 1, ctx


def test_an_upheld_refusal_is_todays_refusal_plus_the_recorded_vote(tmp_path, monkeypatch):
    """Clause 4, the uphold half: the sentence and the charge do not move.

    The reader looked and the finding stood. The refusal the author reads, the
    attempt it spends, and the row's `blocking` are what the rung produces with
    the policy off; the only difference is `review_confirm: upheld` and the
    reader's reason beside it.
    """
    events, _ = _stub_grader(monkeypatch, tmp_path, _UNMET_ONE)
    turns = _confirm_reader(monkeypatch, retire=False)
    ok, detail, data = _ReviewGate(tmp_path).rung_review()

    assert ok is False
    assert len(turns) == 1
    ev = events[-1]
    assert ev["blocking"] is True and ev["kind"] == "retry", ev
    assert ev["review_confirm"] == "upheld"
    assert "GATE_ENTRY_SENTINEL" in ev["findings"]
    assert "clause upheld" in ev["review_confirm_reason"]
    assert data["review_retry"] is True and data["review_attempt"] == 1
    assert "review sent it back" in detail

    # And the charge: one `blocking: true` row on record, so the next grade is
    # attempt 2 of the round's two — the same number the rung charged before a
    # second reader existed.
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: list(events))
    ctx = _ReviewGate(tmp_path)._review_prepare()
    assert isinstance(ctx, dict), ctx
    assert ctx["attempt"] == 2, ctx


def test_a_refusal_is_never_put_to_a_second_reader_while_the_policy_is_off(
        tmp_path, monkeypatch):
    """Clause 1 at the rung: off reproduces today's single-vote behaviour.

    Same grader output, same refusal — and no reader turn, no `review_confirm`
    field on the row and none in the rung data. A field whose absence a later
    reader could mistake for a vote is worse than no field.
    """
    from scripts.automod import review as RV
    events, _ = _stub_grader(monkeypatch, tmp_path, _UNMET_ONE)
    turns = _confirm_reader(monkeypatch)
    monkeypatch.setattr(RV, "confirm_policy", lambda: False)   # the shipped default
    ok, detail, data = _ReviewGate(tmp_path).rung_review()

    assert ok is False and "review sent it back" in detail
    assert turns == [], "policy off means no second grader turn, ever"
    ev = events[-1]
    assert ev["blocking"] is True and ev["kind"] == "retry"
    assert not [k for k in ev if k.startswith("review_confirm")], ev
    assert not [k for k in data if k.startswith("review_confirm")], data


def test_a_shadow_vote_is_recorded_and_changes_nothing_the_rung_decides(tmp_path, monkeypatch):
    """#2017: in shadow the reader runs and its vote is on the row — and the
    refusal, the row's `blocking`, and the charged attempt are the shipped ones.

    The reader here retires the only blocking entry, which with the policy `on`
    is a pass that spends no attempt (the node above). In shadow the same vote is
    recorded as `overturned` beside the seconds the reader took, the rung still
    sends the round back, the row still says `blocking: true` / `kind: retry`,
    and the charging walk counts it: the next grade is attempt 2.
    """
    from scripts.automod import review as RV
    events, _ = _stub_grader(monkeypatch, tmp_path, _UNMET_ONE)
    turns = _confirm_reader(monkeypatch)                      # retires what it is shown
    monkeypatch.setattr(RV, "confirm_policy", lambda: RV.CONFIRM_SHADOW)
    ok, detail, data = _ReviewGate(tmp_path).rung_review()

    assert ok is False and "review sent it back" in detail, detail
    assert "no review attempt spent" not in detail
    assert len(turns) == 1, "shadow runs the reader"
    ev = events[-1]
    assert ev["blocking"] is True and ev["kind"] == "retry", ev
    assert ev["review_confirm"] == "overturned"
    assert ev["review_confirm_mode"] == "shadow"
    assert ev["review_confirm_reason"] and ev["review_confirm_votes"][0]["verdict"] == "retired"
    secs = ev["review_confirm_seconds"]
    assert isinstance(secs, (int, float)) and not isinstance(secs, bool) and secs >= 0
    assert data["review_retry"] is True and data["review_attempt"] == 1
    assert data["review_confirm"] == "overturned" and "review_confirm_seconds" in data

    monkeypatch.setattr(G.S, "read_events", lambda limit=100: list(events))
    ctx = _ReviewGate(tmp_path)._review_prepare()
    assert isinstance(ctx, dict), ctx
    assert ctx["attempt"] == 2, "a shadow overturn refunded the attempt"


def test_the_on_and_off_states_do_not_gain_the_shadow_fields(tmp_path, monkeypatch):
    """#2017: `on` still overturns and refunds, `off` still writes no
    `review_confirm*` key — and neither carries the shadow-only fields."""
    from scripts.automod import review as RV
    events, _ = _stub_grader(monkeypatch, tmp_path, _UNMET_ONE)
    turns = _confirm_reader(monkeypatch)
    monkeypatch.setattr(RV, "confirm_policy", lambda: RV.CONFIRM_ON)
    ok, _detail, _data = _ReviewGate(tmp_path).rung_review()
    ev = events[-1]
    assert ok is True and ev["blocking"] is False and ev["kind"] == "pass", ev
    assert sorted(k for k in ev if k.startswith("review_confirm")) == [
        "review_confirm", "review_confirm_reason", "review_confirm_votes"]

    for off in (RV.CONFIRM_OFF, False, "shadows", None):
        turns.clear()
        monkeypatch.setattr(RV, "confirm_policy", lambda off=off: off)
        ok, _detail, data = _ReviewGate(tmp_path).rung_review()
        ev = events[-1]
        assert ok is False and turns == [], off
        assert not [k for k in ev if k.startswith("review_confirm")], (off, ev)
        assert not [k for k in data if k.startswith("review_confirm")], (off, data)


def test_the_shipped_confirm_value_and_the_shadow_it_replaced_reach_one_row(tmp_path,
                                                                           monkeypatch):
    """#2305 clause 4: the flipped value is what the rung obeys, and the `shadow`
    arm the flip leaves in place still records its vote on the row.

    This is the seam from the shipped bytes to the ledger: the value is read out
    of the tracked `config.yaml` and pushed through `confirm_policy_state`, the
    function `confirm_policy()` itself calls, instead of being hardcoded — so the
    node fails if the file stops saying `off`, and the same node re-points the
    policy at `shadow` to show the arm is intact. As shipped, a graded block
    carries no key beginning `review_confirm` at all and asks nobody; in shadow
    the same block carries `review_confirm_mode` beside its vote. Both neighbour
    spellings are asserted here too: a round that changed the value must not have
    moved what `shadow` and `on` resolve to.
    """
    import yaml
    from scripts.automod import review as RV

    shipped_file = Path(__file__).resolve().parents[1] / "config.yaml"
    raw = yaml.safe_load(shipped_file.read_text(encoding="utf-8"))["automod"]["review"]["confirm"]
    shipped = RV.confirm_policy_state(raw)
    assert shipped == RV.CONFIRM_OFF, raw
    assert RV.confirm_policy_state(RV.CONFIRM_SHADOW) == RV.CONFIRM_SHADOW
    assert RV.confirm_policy_state(RV.CONFIRM_ON) == RV.CONFIRM_ON

    events, _ = _stub_grader(monkeypatch, tmp_path, _UNMET_ONE)
    turns = _confirm_reader(monkeypatch)

    monkeypatch.setattr(RV, "confirm_policy", lambda: shipped)
    ok, detail, data = _ReviewGate(tmp_path).rung_review()
    ev = events[-1]
    assert ok is False and "review sent it back" in detail, detail
    assert turns == [], "the shipped value asks no second reader"
    assert ev["kind"] == "retry" and ev["blocking"] is True, ev
    assert not [k for k in ev if k.startswith("review_confirm")], sorted(ev)
    assert not [k for k in data if k.startswith("review_confirm")], sorted(data)

    monkeypatch.setattr(RV, "confirm_policy", lambda: RV.CONFIRM_SHADOW)
    ok, detail, data = _ReviewGate(tmp_path).rung_review()
    ev = events[-1]
    assert ok is False and "review sent it back" in detail, detail
    assert len(turns) == 1, "shadow still runs the reader"
    assert ev["review_confirm_mode"] == "shadow", sorted(ev)
    assert ev["review_confirm"] == "overturned" and "review_confirm_seconds" in ev, sorted(ev)
    assert data["review_confirm_mode"] == "shadow", sorted(data)


def test_a_review_row_carries_its_blocking_entries_whole(tmp_path, monkeypatch):
    """#2017: the row's own `blocking_entries` is the decision's list, untouched by
    the 2000-character cap on `findings` — 118 of 365 recorded blocks ran past
    that cap and could not be replayed."""
    from scripts.automod import review as RV
    # Six clauses, each unmet with a long note: a per-clause note is itself capped,
    # so it takes a full contract to run the joined text past 2000 characters.
    note = "GATE_ENTRY_SENTINEL " + "the pin is not on the line it names " * 40
    unmet = {**_UNMET_ONE, "clauses": [
        {**_UNMET_ONE["clauses"][0], "clause": n, "note": f"{note} TAIL{n}"}
        for n in range(1, 7)]}
    events, _ = _stub_grader(monkeypatch, tmp_path, unmet)
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "path": "",
        "clauses": [f"clause text {n}" for n in range(1, 7)]})
    monkeypatch.setattr(RV, "confirm_policy", lambda: RV.CONFIRM_OFF)
    ok, _detail, _data = _ReviewGate(tmp_path).rung_review()
    ev = events[-1]
    assert ok is False and len(ev["findings"]) == 2000, len(ev["findings"])
    entries = ev["blocking_entries"]
    assert len(entries) == 6 and all(set(e) == {"text", "kind"} for e in entries), entries
    assert sum(len(e["text"]) for e in entries) > 2000, "the list was capped with the text"
    assert [e["kind"] for e in entries] == ["clause"] * 6
    # The capped text re-splits to fewer whole entries than the decision made;
    # the list does not, and each stored entry re-splits to itself.
    assert len(RV.blocking_entries_from_text(ev["findings"])) < 6 or \
        RV.blocking_entries_from_text(ev["findings"])[-1]["text"] != entries[-1]["text"]
    for e in entries:
        assert RV.blocking_entries_from_text(e["text"]) == [e]


def test_a_refusal_the_code_computed_is_not_put_to_the_reader(tmp_path, monkeypatch):
    """Clause 1's exemption at the rung: a fact about the tree gets no vote.

    A vacuous assertion the precheck found is not a grader judgment about this
    diff, so with the policy on and a reader that would retire anything, the
    refusal stands, no reader turn is spent, and the row names why.
    """
    events, _ = _stub_grader(monkeypatch, tmp_path, _UNMET_HONESTY)
    turns = _confirm_reader(monkeypatch)
    ok, detail, data = _ReviewGate(tmp_path).rung_review()

    assert ok is False
    assert turns == [], "a pattern a Python check found is never offered"
    ev = events[-1]
    assert ev["blocking"] is True
    assert ev["review_confirm"] == "not_asked" and ev["review_confirm_reason"] == \
        "all_python_computed", ev
    assert "test honesty" in ev["findings"]


def test_a_reader_that_cannot_answer_leaves_the_refusal_exactly_as_it_was(
        tmp_path, monkeypatch):
    """An unreachable second reader is an outage on the record, not a pass.

    Every failure mode of the reader — a backend that refuses the turn, an object
    with no `retire` in it, a reader that raises — upholds. The refusal, its
    sentence and its charge are today's, and the reason says the reader could not
    be reached rather than that it judged.
    """
    for kwargs in ({"error": "the backend refused the turn"},
                   {"answer": {"reason": "no retire key at all"}},
                   {"answer": None, "retire": "yes please"}):
        events, _ = _stub_grader(monkeypatch, tmp_path, _UNMET_ONE)
        turns = _confirm_reader(monkeypatch, **kwargs)
        ok, detail, data = _ReviewGate(tmp_path).rung_review()
        assert ok is False, kwargs
        assert len(turns) == 1, kwargs
        ev = events[-1]
        assert ev["blocking"] is True and ev["kind"] == "retry", (kwargs, ev)
        assert ev["review_confirm"] == "upheld", (kwargs, ev)
        assert "review sent it back" in detail, kwargs


# ---------------------------------------------------------------------------
# The floors after the summary anchor (#2251): a small run is still a small run
# ---------------------------------------------------------------------------

def _repo_of_green_tests(tmp_path, count):
    """A throwaway repo whose entire suite is `count` passing tests in one file —
    the shape the collected floor exists to refuse, with nothing red to blame."""
    r = tmp_path / "greenlive"
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "tests" / "test_two_dozen.py").write_text(
        "\n".join(f"def test_green_{i}():\n    assert True\n"
                  for i in range(count)), encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r, git(r, "rev-parse", "HEAD").stdout.strip()


def test_a_genuinely_small_run_is_refused_by_the_floors_untouched(tmp_path, monkeypatch,
                                                                  _private_red_set):
    """#2251 clause 4. Anchoring the parser on one summary line must not have
    disarmed the floor it used to be fed from: a round over a repo that really has
    24 tests and really runs all 24 green is still refused, because 24 is not a
    suite. The constants are asserted at their shipped values so a later round
    cannot clear a small tree by lowering the floor and call that a fix —
    `test_the_parallel_rung_floor_is_1000` pins the same pair from the other side.
    """
    repo, base = _repo_of_green_tests(tmp_path, 24)
    monkeypatch.setattr(G.W, "WORK_ROOT", tmp_path / "work")
    wt = tmp_path / "work" / "SM_TSMALL" / "home" / "lloyd"
    wt.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", "automod/SM_TSMALL", str(wt), base)
    (wt / "unrelated.py").write_text("X = 1\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "a change")
    g = _gate_for(repo, wt, base, monkeypatch)
    g.python = Path(sys.executable)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))

    assert G.PYTEST_MIN_COLLECTED == 1000, G.PYTEST_MIN_COLLECTED
    assert G.PYTEST_MIN_PASSED == 1000, G.PYTEST_MIN_PASSED
    assert ok is False, detail
    assert "did the round delete tests?" in detail, detail
    assert f"floor {G.PYTEST_MIN_COLLECTED}" in detail, (
        "the refusal has to name the number it applied, so a changed floor cannot "
        f"quietly move the goalposts: {detail!r}")
    assert data["passed"] == 24 and data["collected"] == 24, data


def test_the_shapes_the_parser_pinned_before_the_anchor_still_parse():
    """#2251 clause 5. The anchor was added to a function three other jobs share
    (`_failures_at_base`, `_reconfirm_candidate_failures`,
    `vault_guards._run_selection`), so the parses that predate it are pinned here
    rather than left to the table at the top of this file: pytest's own collection
    report still answers for `collected` ahead of the summary line's arithmetic, a
    `no tests ran` run is still all zeros, and `pin_findings` is still on the dict
    whatever the text looks like — it is the run's only channel for "a pin did not
    execute", and `rung_tests` returns this dict as its data on every branch (the
    green rung's own check is tests/test_dashboard_responsive.py, and
    tests/test_gate_parallel_tests.py:555 and :856 read the same key off this parse).
    """
    reported = G._parse_pytest_summary(
        "collected 1250 items\n\n1247 passed, 3 xfailed in 30.20s")
    assert (reported["collected"], reported["passed"], reported["xfailed"]) == (
        1250, 1247, 3), reported

    ran_nothing = G._parse_pytest_summary("no tests ran in 0.01s")
    assert {k: v for k, v in ran_nothing.items() if k != "pin_findings"} == {
        "passed": 0, "failed": 0, "errors": 0, "xfailed": 0, "tests_skipped": 0,
        "collected": 0}, ran_nothing

    finding = f"{G.PIN_FINDING_PREFIX}: 10 of 10 pins did not run"
    assert G._parse_pytest_summary(f"1247 passed in 30.20s\n{finding}\n")[
        "pin_findings"] == [finding]
    for text in (f"{finding}\n", "INTERNALERROR> boom\n", ""):
        assert "pin_findings" in G._parse_pytest_summary(text), text[:40]


# ---------------------------------------------------------------------------
# The implement loop's pickup probe (#2385)
#
# The `tests` rung asks "did the ROUND break this". The implement loop asks a
# different question — "is the red this item filed still there" — and had no way
# to ask it, so a healed item was picked up and worked anyway: #2384 spent 22
# turns and opened no round, #1846 spent 14 the same way. `red_tree_state_at_head`
# is the same base probe with its base aimed at HEAD and its targets at the
# item's own node ids, which is where it earns the right to close anything.
# ---------------------------------------------------------------------------

FINE = "tests/test_pre.py::test_fine"
BROKEN = "tests/test_pre.py::test_already_broken"


def test_a_pickup_probe_reruns_the_nodes_it_is_given(tmp_path):
    """The seam the pickup decision depends on, against a real pytest: the probe
    checks the live tree's HEAD out into a throwaway worktree and runs exactly
    the node ids it was given there. A node that passes is not marked red because
    a neighbour in the same file fails, and a node that fails cannot be read as
    healed."""
    repo, head = _repo_with_failing_test(tmp_path)
    res = G.red_tree_state_at_head([FINE], python=Path(sys.executable),
                                   live_root=repo, scratch=tmp_path / "green")
    assert res["head"] == head and res["probed"] == [FINE], res
    assert res["conclusive"] is True and res["unresolved"] == [], res["note"]
    assert "fresh data root" in res["note"], \
        "it runs the live venv against a checkout of HEAD, so #1436's rule applies"
    listed = git(repo, "worktree", "list", "--porcelain").stdout
    assert "baseline" not in listed, "the throwaway worktree is deregistered"

    res = G.red_tree_state_at_head([FINE, BROKEN], python=Path(sys.executable),
                                   live_root=repo, scratch=tmp_path / "red")
    assert res["conclusive"] is True
    assert res["unresolved"] == [BROKEN], res["note"]


def test_a_pickup_probe_does_not_read_a_vanished_node_as_healed(tmp_path):
    """The node was renamed since the item was filed, so pytest exits 4 having
    collected nothing. `_failures_at_base` answers that with the empty set, which
    at the GATE means "not pre-existing" and at pickup would mean "healed — close
    it": the polarity is backwards exactly where closing is on the table, so
    nothing-passed-and-nothing-failed is an inconclusive answer, never a green
    one."""
    repo, head = _repo_with_failing_test(tmp_path)
    (repo / "tests" / "test_pre.py").write_text(
        "def test_renamed_instead():\n    assert False\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the node was renamed")
    res = G.red_tree_state_at_head([BROKEN], python=Path(sys.executable),
                                   live_root=repo, scratch=tmp_path / "s")
    assert res["conclusive"] is False, res["note"]
    assert res["unresolved"] == [BROKEN], "no answer is the still-red answer"


def test_a_pickup_probe_calls_a_collection_error_a_node_that_is_still_red(tmp_path):
    """A collection error names its FILE and means nothing inside it ran, so the
    node inside it is unresolved — `close` requires every node to have passed,
    not merely to have gone unmentioned by the summary."""
    repo, head = _repo_with_failing_test(tmp_path)
    (repo / "tests" / "test_pre.py").write_text(
        "import definitely_not_a_real_module\n\ndef test_already_broken():\n"
        "    assert False\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a test file that will not import")
    res = G.red_tree_state_at_head([BROKEN], python=Path(sys.executable),
                                   live_root=repo, scratch=tmp_path / "s")
    assert res["conclusive"] is True, res["note"]
    assert res["unresolved"] == [BROKEN], res["note"]


def test_a_pickup_probe_calls_a_hang_no_answer(tmp_path):
    """The probe runs on the implement loop's slot, so it carries its own bound.
    A hung test costs that bound and nothing else: the item is attempted as
    today, and no red tree is retired."""
    repo, head = _repo_with_failing_test(tmp_path)
    (repo / "tests" / "test_pre.py").write_text(
        "import time\n\n\ndef test_slow():\n    time.sleep(30)\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a test that hangs")
    res = G.red_tree_state_at_head(["tests/test_pre.py::test_slow"],
                                   python=Path(sys.executable), live_root=repo,
                                   scratch=tmp_path / "s", timeout=1.0)
    assert res["conclusive"] is False, res["note"]
    assert res["unresolved"] == ["tests/test_pre.py::test_slow"]
    assert "timed out" in res["note"], res["note"]


def test_a_pickup_probe_removes_the_scratch_it_made(tmp_path, monkeypatch):
    """It is called once per red-tree pickup and never asked to clean up after
    itself, so its scratch — a whole checkout — is its own to remove, and off
    `/tmp`, which this box's suite has filled twice."""
    from scripts.automod import worktree as W
    monkeypatch.setattr(W, "WORK_ROOT", tmp_path / "work")
    repo, head = _repo_with_failing_test(tmp_path)
    res = G.red_tree_state_at_head([FINE], python=Path(sys.executable), live_root=repo)
    assert res["conclusive"] is True and res["unresolved"] == [], res["note"]
    assert list((tmp_path / "work").glob("red-tree-pickup-*")) == []


@pytest.mark.parametrize("nodes,why", [
    ([], "nothing to probe"),
    (["tests/test_pre.py::test_fine"], "no tree to read HEAD from"),
])
def test_a_pickup_probe_with_nothing_to_answer_says_so(nodes, why, tmp_path):
    """Both shapes that cannot produce a verdict say `conclusive: False` before
    spending a subprocess, so the caller cannot mistake an empty `unresolved` for
    a heal: an item with no nodes, and a tree git cannot name."""
    res = G.red_tree_state_at_head(nodes, python=Path(sys.executable),
                                   live_root=tmp_path / "not-a-repo",
                                   scratch=tmp_path / "s")
    assert res["conclusive"] is False and res["unresolved"] == list(nodes), res


def test_a_pickup_probe_counts_a_node_whose_file_vanished_as_still_red(tmp_path):
    """A node whose FILE was deleted since the item was filed cannot be handed to
    pytest: asked for, pytest exits 4 with `ERROR: file or directory not found`
    and runs nothing at all (measured), which would answer for its healthy
    siblings too. So the probe never asks for it — and a green run of the
    surviving targets says nothing about it. It counts as not passed, because the
    alternative is retiring an item as healed whose test was simply removed."""
    repo, head = _repo_with_failing_test(tmp_path)
    other = "tests/test_other.py::test_sibling_also_red"
    (repo / "tests" / "test_other.py").write_text(
        "def test_sibling_also_red():\n    assert False\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a second file that is red too")
    (repo / "tests" / "test_pre.py").unlink()
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "one of the two red files was deleted")
    res = G.red_tree_state_at_head([BROKEN, other], python=Path(sys.executable),
                                   live_root=repo, scratch=tmp_path / "s")
    assert res["conclusive"] is True, res["note"]
    assert res["unresolved"] == [BROKEN, other], res["note"]
    assert "whose file is gone" in res["note"], res["note"]


def test_a_pickup_probe_reads_a_parametrised_failure_as_that_nodes_red(tmp_path):
    """An item files `tests/test_beta.py::test_beta`; at HEAD the same test fails
    as `test_beta[1]` and `test_beta[2]`, which is what the short summary reports
    (measured: `FAILED tests/test_beta.py::test_beta[1] - assert 1 == 99`). Exact
    id membership reads that as a clean answer and closes the item while its own
    red sits two lines up in the same output, so a node matches a reported id on
    its whole `file::name`, bracket suffix ignored, in both directions."""
    repo, head = _repo_with_failing_test(tmp_path)
    beta = "tests/test_beta.py::test_beta"
    (repo / "tests" / "test_beta.py").write_text(
        "import pytest\n\n\n@pytest.mark.parametrize('v', [1, 2])\n"
        "def test_beta(v):\n    assert v == 99\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the red became parametrised")
    res = G.red_tree_state_at_head(["tests/test_pre.py::test_fine", beta],
                                   python=Path(sys.executable), live_root=repo,
                                   scratch=tmp_path / "a")
    assert res["conclusive"] is True, res["note"]
    assert res["unresolved"] == [beta], res["note"]
    assert "2 already failing" in res["note"], \
        "the run reported both param ids, and the item's node is one of them"

    # The other direction is not a red answer, it is no answer: asked for a param
    # id of a test that is no longer parametrised, pytest finds no match, exits 4
    # and runs nothing, so the probe has no verdict to close with and every node
    # counts unresolved — which spends the attempt, the safe reading of a drift it
    # cannot resolve into an id.
    (repo / "tests" / "test_beta.py").write_text(
        "def test_beta():\n    assert False\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the parametrization went away again")
    res = G.red_tree_state_at_head([beta + "[1]"], python=Path(sys.executable),
                                   live_root=repo, scratch=tmp_path / "b")
    assert res["conclusive"] is False, res["note"]
    assert res["unresolved"] == [beta + "[1]"], res["note"]


# ---------------------------------------------------------------------------
# The observe-only pyright type rung (#2450)
# ---------------------------------------------------------------------------

#: The dataclass and its caller, as D13 (9595ddc3) had them: `RunOptions`
#: carried `env`, and a second file kept passing it after the field went away.
#: `LIMIT: int = "not a number"` is the pre-existing finding the delta must
#: swallow — pyright sees it in both runs, and only a difference is reportable.
_TC_RUNOPTS_BASE = (
    "from dataclasses import dataclass\n"
    "\n"
    'LIMIT: int = "not a number"\n'
    "\n"
    "\n"
    "@dataclass\n"
    "class RunOptions:\n"
    "    limit: int = 0\n"
    '    env: str = ""\n'
)
_TC_CALLER = (
    "from runopts import RunOptions\n"
    "\n"
    "\n"
    "def build():\n"
    "    return RunOptions(limit=1, env=\"prod\")\n"
)
_TC_SIBLING = "def helper(x):\n    return x\n"
#: The vendored fork, which holds 68,003 of this tree's 69,840 pyright findings
#: and is not ours to type-check. It is a real inbound caller here, so excluding
#: it has to be a rule and not an accident of where the scan happened to look.
_TC_FORK_PATH = "agent-services/llm/djev-vllm-fork/fork_caller.py"
_TC_FORK = (
    "from runopts import RunOptions\n"
    "\n"
    "\n"
    "def legacy():\n"
    "    return RunOptions(env=\"prod\")\n"
)


def _tc_git(root, *args):
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                       text=True, check=True)
    return r.stdout


def _typecheck_round(tmp_path, monkeypatch, *, mode: str = "field_dropped",
                     fork: bool = False):
    """A real Gate over a scratch repo, plus the real pyright binary.

    Base commit: `runopts.py` (the dataclass, with one pre-existing
    `reportAssignmentType` finding in it), `caller.py` (passes `limit` and
    `env`), `sibling.py` (imports nothing from that module, so it must never
    enter the file set), and with `fork=True` the vendored fork's own caller.

    `mode` picks the head commit:

      `field_dropped` — the round deletes the `env` field from the dataclass
        and never opens the caller. This is the shape the item names: a
        bool→dataclass-return-style signature break that produces no finding
        anywhere in pyflakes or the graph.
      `shift` — five comment lines above the unchanged file. Nothing is new;
        a key holding line numbers would report the pre-existing finding as
        if it were.

    Returns (gate, captured ledger events). `live_root` is the scratch repo
    because that is the repo holding this round's base commit, and the rung
    takes its base run from a detached checkout of it. The interpreter the
    checker is told to resolve imports with and the checker itself are the real
    ones, so the test crosses the same process boundary the rung does.
    """
    root = tmp_path / "wt"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    for k, v in (("user.email", "tc@example.invalid"), ("user.name", "tc")):
        _tc_git(root, "config", k, v)
    (root / "runopts.py").write_text(_TC_RUNOPTS_BASE, encoding="utf-8")
    (root / "caller.py").write_text(_TC_CALLER, encoding="utf-8")
    (root / "sibling.py").write_text(_TC_SIBLING, encoding="utf-8")
    if fork:
        fork_dir = root / _TC_FORK_PATH.rsplit("/", 1)[0]
        fork_dir.mkdir(parents=True)
        (root / _TC_FORK_PATH).write_text(_TC_FORK, encoding="utf-8")
    _tc_git(root, "add", "-A")
    _tc_git(root, "commit", "-q", "-m", "base")
    base = _tc_git(root, "rev-parse", "HEAD").strip()

    if mode == "field_dropped":
        (root / "runopts.py").write_text(
            _TC_RUNOPTS_BASE.replace('    env: str = ""\n', ""), encoding="utf-8")
        subject = "dropped RunOptions.env"
    elif mode == "shift":
        (root / "runopts.py").write_text("# a note\n" * 5 + _TC_RUNOPTS_BASE,
                                         encoding="utf-8")
        subject = "five comment lines above an untouched finding"
    else:
        raise AssertionError(f"unknown mode {mode!r}")
    _tc_git(root, "add", "-A")
    _tc_git(root, "commit", "-q", "-m", subject)

    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", events.append)
    monkeypatch.setattr(G.W, "round_dir", lambda *a, **k: tmp_path / "round")
    g = G.Gate("SM_TYPECHECK_ROUND", root, base, live_root=root)
    # The real checker, found beside the interpreter running this test — the
    # sibling of `sys.executable`, and NOT of its resolved target: the venv's
    # `bin/python` is a symlink into the uv-managed base interpreter, so
    # `.resolve()` lands in ~/.local/share/uv and finds no pyright there. This
    # cannot use `Path.home()` or `LIVE_ROOT`: the gate runs the suite with HOME
    # pointed at a round home so a candidate test cannot write live automod
    # state, and `.venvs` is untracked, so neither root has the binary in a
    # worktree.
    g.python = Path(sys.executable)
    g.pyright = Path(sys.executable).parent / "pyright"
    assert g.pyright.exists(), f"no pyright at {g.pyright}: the rung has no checker"
    return g, events


def test_the_type_rung_catches_the_break_on_a_line_the_round_never_touched(tmp_path,
                                                                          monkeypatch):
    """#2450 clause 2: a caller-breakage finding, located in an unchanged file.

    The round changed one file. The finding it must report is in another one,
    which is the whole reason the file set is `changed ∪ inbound callers` and
    not the diff: `reportCallIssue` on `caller.py` is what #528's Risks section
    says no other surface in the loop can see.
    """
    g, _events = _typecheck_round(tmp_path, monkeypatch)
    changed = sorted(G.W.changed_paths(g.worktree, g.base))
    assert changed == ["runopts.py"], changed

    ok, detail, data = g.rung_pyright()
    rec = data["pyright"]

    assert ok is True, "an observe-only rung never refuses a round"
    assert rec["status"] == "evaluated", rec
    assert rec["observe_only"] is True
    assert rec["new"] == [{
        "file": "caller.py", "rule": "reportCallIssue",
        "message": 'No parameter named "env"', "count": 1,
    }], rec["new"]
    assert rec["counts"] == {"reportCallIssue": 1}
    assert rec["labels"] == ["reportCallIssue:caller.py"]
    assert detail.startswith("observe-only:"), detail
    assert "caller.py" not in changed, "the finding is in a file the round did not change"


def test_the_type_rung_reports_only_what_is_new_at_base(tmp_path, monkeypatch):
    """#2450 clause 3: the reported set is head-minus-base, so a pre-existing
    finding is not reported and inserting lines above it does not re-flag it.

    `runopts.py` carries `LIMIT: int = "not a number"` at base. In the `shift`
    round the file moves down five lines and nothing else changes, so the
    correct answer is an empty delta over a non-empty run — the positive
    control that the checker ran and saw the finding is `base_findings >= 1`.
    """
    g, _events = _typecheck_round(tmp_path, monkeypatch, mode="shift")
    ok, detail, data = g.rung_pyright()
    rec = data["pyright"]

    assert ok is True
    assert rec["status"] == "evaluated", rec
    assert rec["totals"]["base_findings"] >= 1, "positive control: it saw the old finding"
    assert rec["totals"]["head_findings"] == rec["totals"]["base_findings"]
    assert rec["new"] == []
    assert rec["counts"] == {}
    assert rec["labels"] == []
    assert "pre-existing" in detail, detail


def test_the_type_rung_checks_changed_files_plus_inbound_callers_of_what_changed(
        tmp_path, monkeypatch):
    """#2450 clause 4: the invocation's file set, and its own wall time.

    `caller.py` is in the set because it imports the module whose module-level
    `RunOptions` this round changed; `sibling.py` is not, because it imports
    nothing from there. The rung times itself, because the rung budget the
    item cites is ~8 s and pyright is a Node process doing whole-program work.
    """
    g, _events = _typecheck_round(tmp_path, monkeypatch)
    ok, detail, data = g.rung_pyright()
    rec = data["pyright"]

    assert ok is True
    assert sorted(rec["files"]) == ["caller.py", "runopts.py"], rec["files"]
    assert rec["caller_files"] == ["caller.py"]
    assert "sibling.py" not in rec["files"]
    assert rec["totals"]["seconds"] > 0
    assert rec["totals"]["head_seconds"] > 0 and rec["totals"]["base_seconds"] > 0
    assert rec["totals"]["files"] == 2 and rec["totals"]["callers"] == 1


def test_the_type_rung_never_checks_the_vendored_fork(tmp_path, monkeypatch):
    """#2450 clause 4, the exclusion half: 97% of this tree's pyright findings
    are in `agent-services/llm/djev-vllm-fork/`, and the fork IS an inbound
    caller here, so it would be checked if the file set were merely "callers".
    """
    g, _events = _typecheck_round(tmp_path, monkeypatch, fork=True)
    assert g.pyright  # the checker is the real one
    listed = _tc_git(g.worktree, "ls-files", "*.py")
    assert _TC_FORK_PATH in listed, "positive control: the fork file is tracked here"

    ok, detail, data = g.rung_pyright()
    rec = data["pyright"]

    assert ok is True
    assert rec["files"] == sorted(rec["files"])
    assert not any(p.startswith("agent-services/llm/djev-vllm-fork/") for p in rec["files"]), \
        rec["files"]
    assert _TC_FORK_PATH not in rec["caller_files"]
    assert [n["file"] for n in rec["new"]] == ["caller.py"], rec["new"]


def test_the_pyright_record_rides_the_round_event_and_cannot_lose_a_round(
        tmp_path, monkeypatch):
    """#2450 clause 5: the durable round event, beside `vet`, and observe-only
    on the ladder itself.

    Two things are pinned here and both are load-bearing for the soak. The
    record has to leave the gate process on an event: `gate.json` is deleted
    with the worktree, which is how #679's owed-check nearly lost the vet's
    denominator. And a rung that found something must still be `ok`, because
    the flag rate is what decides whether it may ever refuse a round.
    """
    g, events = _typecheck_round(tmp_path, monkeypatch)
    for name in ("preflight", "static", "frontend", "tests", "prompt_surface",
                 "review", "venv", "canary_boot", "canary_smoke", "drill"):
        monkeypatch.setattr(g, f"rung_{name}", lambda n=name: (True, f"stub {n}", {}))

    report = g.run()

    rung = [r for r in report.rungs if r.name == "pyright"]
    assert len(rung) == 1, [r.name for r in report.rungs]
    assert rung[0].ok is True
    assert rung[0].data["pyright"]["new"], "this round really does have a finding"
    assert report.ok is True, "a finding may not decide a round during the soak"

    ev = [e for e in events if e.get("rung") == "pyright"]
    assert len(ev) == 1, [e.get("rung") for e in events]
    assert ev[0]["ok"] is True
    # The same five fields the `vet` record carries, and no wider: a compact
    # record is what lets an always-on rung sit in the ledger without bloating it.
    assert sorted(ev[0]["pyright"]) == sorted(
        ["status", "observe_only", "counts", "labels", "totals"]), ev[0]["pyright"]
    assert ev[0]["pyright"]["observe_only"] is True
    assert ev[0]["pyright"]["counts"] == {"reportCallIssue": 1}
    assert ev[0]["pyright"]["labels"] == ["reportCallIssue:caller.py"]
    assert ev[0]["pyright"]["totals"]["new_findings"] == 1


# ---------------------------------------------------------------------------
# The code-shape rule rung (#2574): every round, observe-only, and durable
# ---------------------------------------------------------------------------

def _code_rules_round(tmp_path, monkeypatch, *, mode: str = "violation"):
    """A real Gate over a scratch repo whose head commit does or does not plant one.

    `mode="violation"` adds a guardian module importing a third-party package —
    the shape `guardian-import-hygiene` exists for, because the guardian is
    staged as a flat snapshot of its own directory and runs on system python.
    `mode="clean"` adds an ordinary python file none of the five rules matches.

    Same harness as `_vet_round` for the same reason: what is under test is the
    ladder's behaviour around this rung, so the other rungs are stubbed and the
    one under test is the real method over a real git repo.
    """
    root = tmp_path / "wt"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    for k, v in (("user.email", "rules@example.invalid"), ("user.name", "rules")):
        subprocess.run(["git", "-C", str(root), "config", k, v], check=True)
    (root / "app").mkdir()
    (root / "app" / "service.py").write_text("def handle(e):\n    return e\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    if mode == "violation":
        gdir = root / "agent-services" / "guardian"
        gdir.mkdir(parents=True)
        (gdir / "planted.py").write_text("import json\nimport yaml\n\nGO = json\n",
                                         encoding="utf-8")
        subject = "planted a non-stdlib guardian import"
    elif mode == "clean":
        (root / "app" / "added.py").write_text("ANSWER = 42\n", encoding="utf-8")
        subject = "an ordinary change"
    elif mode == "nopython":
        (root / "README.md").write_text("docs only\n", encoding="utf-8")
        subject = "a round that touches no python"
    else:
        raise AssertionError(f"unknown mode {mode!r}")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", subject], check=True)

    events: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", events.append)
    monkeypatch.setattr(G.W, "round_dir", lambda *a, **k: tmp_path / "round")
    g = G.Gate("SM_CODE_RULES_ROUND", root, base)
    return g, events


def _stub_everything_but_code_rules(g, monkeypatch):
    for name in ("preflight", "vet", "static", "pyright", "frontend", "tests",
                 "prompt_surface", "review", "venv", "canary_boot", "canary_smoke",
                 "drill"):
        monkeypatch.setattr(g, f"rung_{name}", lambda n=name: (True, f"stub {n}", {}))


def test_the_ladder_runs_the_code_rules_rung_and_a_hit_blocks_nothing(tmp_path, monkeypatch):
    """Clause 5, end to end: the real ladder, the real rung, a real git repo.

    Three things are pinned at once, because each has been the missing one on a
    previous observe-only rung: the ladder calls it on every round; the hit rides
    the report; and a hit cannot turn a round red (#2574 forbids any round in
    this item from flipping a rule to blocking).
    """
    g, events = _code_rules_round(tmp_path, monkeypatch)
    _stub_everything_but_code_rules(g, monkeypatch)

    report = g.run()

    assert report.ok, "an observe-only rung must never decide a round"
    rows = [r for r in report.rungs if r.name == "code_rules"]
    assert len(rows) == 1, [r.name for r in report.rungs]
    rung = rows[0]
    assert rung.ok is True
    assert rung.detail.startswith("observe-only:"), rung.detail
    cr = rung.data["code_rules"]
    assert cr["observe_only"] is True
    assert cr["status"] == "evaluated"
    assert cr["counts"] == {"guardian-import-hygiene": 1}, cr["counts"]
    assert cr["labels"] == ["guardian-import-hygiene:agent-services/guardian/planted.py"]
    assert cr["hits"][0]["line"] == 2, cr["hits"]

    ev = [e for e in events if e.get("rung") == "code_rules"]
    assert len(ev) == 1, events
    assert ev[0]["ok"] is True
    assert ev[0]["code_rules"]["counts"] == {"guardian-import-hygiene": 1}
    assert ev[0]["code_rules"]["labels"] == [
        "guardian-import-hygiene:agent-services/guardian/planted.py"]
    assert ev[0]["code_rules"]["observe_only"] is True


def test_a_clean_round_records_the_code_rules_rung_ran(tmp_path, monkeypatch):
    """The soak's denominator is "the rung ran", which needs a green record too."""
    g, events = _code_rules_round(tmp_path, monkeypatch, mode="clean")
    _stub_everything_but_code_rules(g, monkeypatch)
    report = g.run()

    assert [r.name for r in report.rungs if r.name == "code_rules"] == ["code_rules"]
    clean = [e for e in events if e.get("rung") == "code_rules"]
    assert len(clean) == 1, events
    assert clean[0]["code_rules"]["counts"] == {}
    assert clean[0]["code_rules"]["observe_only"] is True
    # A count that only appears with findings cannot be a denominator.
    assert clean[0]["code_rules"]["totals"]["files"] == 1


def test_a_round_with_no_python_still_writes_the_code_rules_row(tmp_path, monkeypatch):
    """Clause 5's last clause: a skipped round writes a row, so "ran" is readable.

    The false-flag rate the owed soak reports is hits over landings-with-python;
    a landing that wrote nothing because it changed no `.py` is a different thing
    from a landing the rung never ran on, and only a row on both keeps them apart.
    """
    g, events = _code_rules_round(tmp_path, monkeypatch, mode="nopython")
    _stub_everything_but_code_rules(g, monkeypatch)
    report = g.run()

    assert report.ok
    rows = [r for r in report.rungs if r.name == "code_rules"]
    assert len(rows) == 1
    assert rows[0].ok is True
    ev = [e for e in events if e.get("rung") == "code_rules"]
    assert len(ev) == 1, events
    assert ev[0]["code_rules"]["status"] == "evaluated"
    assert ev[0]["code_rules"]["totals"]["files"] == 0


def test_a_code_rules_rung_that_could_not_run_is_unevaluated_not_clean(tmp_path, monkeypatch):
    """The `vet` discipline at the new seam: an unread round never reads as clean."""
    g, _ = _code_rules_round(tmp_path, monkeypatch)
    monkeypatch.setattr(G.CR, "run", lambda *a, **k: {
        "status": "unevaluated", "reason": "could not enumerate the round's files"})
    ok, detail, data = g.rung_code_rules()
    assert ok is True, "an unevaluated rule pass is a finding about the gate, not a red round"
    assert data["code_rules"]["status"] == "unevaluated"
    assert "UNEVALUATED" in detail and "could not enumerate" in detail
    assert "clean" not in detail, "an unread change set must never read as clean"


def test_the_code_rules_record_is_compact(tmp_path, monkeypatch):
    """The durable event carries the counts, not the prose.

    The event rides the ledger forever; `vet`'s record is compact for exactly that
    reason and #679's finding is the one being copied, so the shape is asserted
    rather than trusted.
    """
    g, events = _code_rules_round(tmp_path, monkeypatch)
    _stub_everything_but_code_rules(g, monkeypatch)
    g.run()
    ev = [e for e in events if e.get("rung") == "code_rules"][0]
    assert set(ev["code_rules"]) == {"status", "observe_only", "counts", "labels",
                                     "totals"}


def test_a_crash_inside_the_rule_runner_costs_the_round_nothing(tmp_path, monkeypatch):
    """The one arm `mode="corrupt"` cannot reach, and the one that would have made this
    rung the thing it exists to prevent.

    A corrupt rule file is refused by the loader and comes back as a result
    (`status: unevaluated`), so the existing node exercises the returned-unevaluated
    path. This one makes the runner itself raise, which is the path where `_rung`'s
    standing rule — "an erroring rung is a FAILED rung" — and this rung's standing rule
    — "a hit can never fail the gate" — collide. Whichever way that resolved, the other
    half of the item was a lie: a rung that blocks on its own internal error is the
    `# noqa`-shaped failure this whole surface is built to make impossible, just moved
    from the code to the instrument.

    Asserted in both directions: the ladder completes and the row is written, AND the
    row says so — because swallowing the exception into a clean-looking record would
    satisfy the first two asserts and would make the soak's denominator a fiction.
    """
    g, events = _code_rules_round(tmp_path, monkeypatch)
    _stub_everything_but_code_rules(g, monkeypatch)

    def explode(_base, _tree):
        raise RuntimeError("the worktree vanished mid-scan")
    monkeypatch.setattr(G.CR, "run", explode)

    report = g.run()                           # must NOT raise, must NOT stop
    assert report.ok, "a rung that crashed inside an observe-only check decided the round"

    row = [r for r in report.rungs if r.name == "code_rules"]
    assert len(row) == 1, [r.name for r in report.rungs]
    assert row[0].ok is True, row[0].detail
    assert row[0].data["code_rules"]["observe_only"] is True
    cr = row[0].data["code_rules"]
    assert cr["status"] == G.CR.UNEVALUATED, cr
    assert "RuntimeError" in cr["reason"] and "vanished mid-scan" in cr["reason"], cr
    assert "hits" not in cr, "a crashed run must not carry a hit list"
    assert "the ladder stopped at" not in row[0].detail
    ev = [e for e in events if e.get("rung") == "code_rules"]
    assert len(ev) == 1 and ev[0]["code_rules"]["status"] == G.CR.UNEVALUATED, ev
    # The detail is where a human reads it. It has to name the state, say there is no
    # verdict, and above all not read as a clean round — a soak of 20 landings that
    # silently contains 20 blind ones is worse than no rung at all, and "clean" is the
    # word that would cause it.
    assert "UNEVALUATED" in row[0].detail, row[0].detail
    assert "no verdict" in row[0].detail, row[0].detail
    assert "clean" not in row[0].detail, row[0].detail


# ── #2876: a red a round inherits must be diagnosable from what the gate
#    stored, not from a re-run of the suite. The `tests` rung kept node ids and a
#    15-line pytest tail — the tail of the LAST file's output — so the assertion
#    text of an inherited failure reached no disk at all. ────────────────────

def _gate_json(g):
    """Persist `g.report` through `state.write_gate_report` — the writer `run_gate`
    and `promote` share, and the only writer of the shape `land` reads — and hand
    back the parsed `gate.json`. So every assertion below is about the artifact a
    later process actually gets, not about a dict this test alone held or a private
    re-implementation of the write. `RungResult` clips `detail` on construction
    (`_clip_detail`), so what comes back is the capped artifact: the store under
    test has to survive independently of it."""
    p = G.S.write_gate_report(g.round_id, g.report.to_dict())
    parsed = json.loads(p.read_text(encoding="utf-8"))
    return p, [r for r in parsed["rungs"] if r["name"] == "tests"][0]


def _repo_at(tmp_path, name, files):
    """A committed throwaway repo of `files`, in the shape `_failures_at_base`
    expects: a git tree at a head, with the red it is asked about already there."""
    r = tmp_path / name
    (r / "tests").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    for rel, src in files.items():
        f = r / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(src, encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r, git(r, "rev-parse", "HEAD").stdout.strip()


def test_a_red_round_stores_each_failing_nodes_own_assertion_beside_its_id(tmp_path, monkeypatch):
    """clause 1: for a node still red when the `tests` rung finishes, the round
    directory holds that node's assertion text, retrievable BY NODE ID, from a
    place the 2000-char clip on `detail` cannot reach. End to end: a real red
    tree, a real pytest, its real traceback, `gate.json` written and re-read."""
    _small_floors(monkeypatch)
    src = ("def test_already_broken():\n    assert False\n\n"
           "def test_fine():\n    assert True\n\n"
           "def test_added_by_this_round():\n    assert 1 == 43, 'wanted forty-three'\n")
    g, repo, wt, _base = _round_over_red_tree(tmp_path, monkeypatch, "SM_BODY1",
                                              edit=("tests/test_pre.py", src))
    try:
        assert g._rung("tests", g.rung_tests) is False, "the round added a failure itself"
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    path, rung = _gate_json(g)
    store = rung["data"]["failure_excerpts"]
    assert {"tests/test_pre.py::test_already_broken",
            "tests/test_pre.py::test_added_by_this_round"} <= set(store), sorted(store)
    broken = store["tests/test_pre.py::test_already_broken"]
    assert "assert False" in broken, broken
    assert "tests/test_pre.py::test_already_broken" in broken, broken
    assert broken.startswith("FAILED "), broken
    # Each node's body is its OWN: the line that names one failure belongs to the
    # node it names, not to whichever block the parser was reading.
    added = store["tests/test_pre.py::test_added_by_this_round"]
    assert "wanted forty-three" in added, added
    assert "assert False" not in added, added
    assert broken != added
    # Named, not assumed: the report read back is the file
    # `state.write_gate_report` put in the round's ARTIFACT directory — the one
    # `land` reads, and NOT `worktree.round_dir`, which is the round's working
    # tree and gets deleted out from under the round.
    assert path == G.S.ROUNDS_DIR / g.round_id / "gate.json", path


def test_every_shape_of_failing_node_gets_its_own_body(tmp_path):
    """pytest spells a failing node four ways in its traceback — a plain
    assertion, a method under a class, a parametrised case, and a file that
    cannot be collected at all, whose section header is `ERROR collecting` and
    whose node id carries no `::`. The store has to key each of them by the id the
    short summary printed, because that id is what the rung blames; a parser that
    handles only the first shape leaves a collection failure undiagnosable, which
    is the exact class of red #2875 got wrong.

    Driven through the base probe over a real repo, so the bytes parsed are
    pytest's own and not a fixture of expected output.
    """
    repo, base = _repo_at(tmp_path, "shapes", {
        "tests/test_shapes.py": (
            "import pytest\n"
            "\n"
            "\n"
            "class TestGroup:\n"
            "    def test_a_method_fails(self):\n"
            '        raise RuntimeError("named for the shape")\n'
            "\n"
            "\n"
            '@pytest.mark.parametrize("n", [1, 2])\n'
            "def test_parametrized_fails(n):\n"
            "    assert n == 43\n"
            "\n"
            "\n"
            "def test_plain():\n"
            "    assert False\n"),
        "tests/test_uncollectable.py": "import definitely_not_a_real_module_xyz\n",
    })
    out = tmp_path / "round" / G.BASE_PROBE_EXCERPTS_FILE
    failed, note = G._failures_at_base(
        Path(sys.executable), repo, base,
        ["tests/test_shapes.py", "tests/test_uncollectable.py"],
        tmp_path / "scratch", excerpt_path=out)
    assert len(failed) == 5, note          # four failures, one collection error
    store = json.loads(out.read_text())["excerpts"]
    method = store["tests/test_shapes.py::TestGroup::test_a_method_fails"]
    assert method.startswith("FAILED tests/test_shapes.py::TestGroup::test_a_method_fails"), method
    assert "named for the shape" in method, method
    assert "assert 1 == 43" in store["tests/test_shapes.py::test_parametrized_fails[1]"]
    assert "assert 2 == 43" in store["tests/test_shapes.py::test_parametrized_fails[2]"]
    collection = store["tests/test_uncollectable.py"]
    assert collection.startswith("ERROR tests/test_uncollectable.py"), collection
    assert "definitely_not_a_real_module_xyz" in collection, collection
    for nid, body in store.items():
        assert nid in body, f"{nid} is stored under a body that does not name it"
        assert body.splitlines()[0].startswith(("FAILED ", "ERROR ")), body


def test_the_excerpt_budget_names_every_node_it_cannot_store(tmp_path, monkeypatch):
    """clause 3: twenty real red nodes against a budget too small to hold them.
    Every node must still be a key of the store — a red node that is quietly
    absent reads as a node that passed — the ones the budget spent must say so in
    the store itself, and `gate.json` must still parse, because a rung whose data
    cannot be read back is a rung that stopped reporting at all."""
    _small_floors(monkeypatch)
    src = "".join(f"def test_broken_{i}():\n    assert {i} == 'not a number'\n\n"
                  for i in range(20))
    g, repo, wt, _base = _round_over_red_tree(tmp_path, monkeypatch, "SM_BUDGET",
                                              edit=("tests/test_pre.py", src))
    monkeypatch.setattr(G, "FAILURE_EXCERPTS_MAX_CHARS", 100)
    try:
        assert g._rung("tests", g.rung_tests) is False
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    path, rung = _gate_json(g)
    data = rung["data"]
    assert len(data["failed_node_ids"]) == 20, data["failed_node_ids"]
    stored, missing = data["failure_excerpts"], data["failure_excerpts_unstored"]
    # Every red node is accounted for: a body, or a name. A node absent from BOTH
    # is a node that passed, and that is the one misreading the store may permit
    # no version of.
    assert set(stored) | set(missing) == set(data["failed_node_ids"]), (
        sorted(stored), sorted(missing))
    assert set(stored) & set(missing) == set()
    assert missing, "the budget never ran out, so this node pinned nothing"
    # And the total budget is the bound it claims, which is only true because an
    # omitted node costs zero bytes: no placeholder bodies sitting behind it.
    assert data["failure_excerpts_chars"] <= 100, data["failure_excerpts_chars"]
    assert all(len(v) <= G.FAILURE_EXCERPT_MAX_CHARS for v in stored.values())
    assert "20 red node(s)" in data["failure_excerpt_note"], data["failure_excerpt_note"]
    assert f"the total left no room for {len(missing)}" in data["failure_excerpt_note"], \
        data["failure_excerpt_note"]
    assert json.loads(path.read_text(encoding="utf-8")) is not None


def test_an_overlong_body_is_cut_at_its_own_limit_and_says_so():
    """The per-node half of clause 3, on one body long enough to need it: a real
    pytest assertion diff over a long string runs to thousands of characters, and
    a cut that leaves no trace is the failure mode to avoid."""
    text = ("==== FAILURES ====\n"
            "_______________ test_a_very_long_failure _______________\n"
            "E       AssertionError: " + ("x" * 5000) + "\n"
            "\n"
            "tests/long.py:3: AssertionError\n"
            "==== short test summary info ====\n"
            "FAILED tests/long.py::test_a_very_long_failure - AssertionError\n"
            "1 failed in 0.01s\n")
    got = G._failure_excerpts(text, ["tests/long.py::test_a_very_long_failure"])
    body = got["tests/long.py::test_a_very_long_failure"]
    assert len(body) <= G.FAILURE_EXCERPT_MAX_CHARS, len(body)
    assert body.endswith(f"[excerpt clipped at {G.FAILURE_EXCERPT_MAX_CHARS} chars]"), body[-60:]


def test_the_base_probes_bodies_outlive_its_own_scratch_cleanup(tmp_path):
    """clause 4: the probe deletes its worktree and its data root in its own
    `finally`, so the file it writes must live outside both. Also pins that the
    keyword is optional and inert: the existing callers, and every existing test
    of this function, call it positionally and get exactly what they got before.

    Fail-closed behaviour is re-pinned here too, because the body store rides on
    the same code path that used to report `0 already failing` for a python that
    could not import pytest — an inconclusive probe reproduced nothing, and must
    leave no phantom bodies behind."""
    repo, base = _repo_with_failing_test(tmp_path)
    scratch = tmp_path / "scratch"
    out = tmp_path / "round" / G.BASE_PROBE_EXCERPTS_FILE
    failed, note = G._failures_at_base(
        Path(sys.executable), repo, base, ["tests/test_pre.py::test_already_broken"],
        scratch, excerpt_path=out)
    assert failed == {"tests/test_pre.py::test_already_broken"}, note
    assert not (scratch / "baseline").exists(), "the probe left its worktree behind"
    assert not (scratch / "baseline-data").exists(), "the probe left its data root behind"
    store = json.loads(out.read_text())
    assert store["source"].startswith("base probe at "), store["source"]
    body = store["excerpts"]["tests/test_pre.py::test_already_broken"]
    assert "assert False" in body, body
    assert body.startswith("FAILED tests/test_pre.py::test_already_broken"), body

    # The same call without the keyword — the shape every existing caller uses.
    failed2, note2 = G._failures_at_base(
        Path(sys.executable), repo, base, ["tests/test_pre.py::test_already_broken"],
        tmp_path / "scratch2")
    assert failed2 == failed, note2
    assert len(list((tmp_path / "round").iterdir())) == 1, "the keywordless call wrote a file"

    # A probe that reproduced nothing writes nothing.
    clean, clean_base = _repo_at(tmp_path, "clean",
                                 {"tests/test_ok.py": "def test_fine():\n    assert True\n"})
    nothing = tmp_path / "round2" / G.BASE_PROBE_EXCERPTS_FILE
    failed3, note3 = G._failures_at_base(Path(sys.executable), clean, clean_base,
                                         ["tests/test_ok.py"], tmp_path / "scratch3",
                                         excerpt_path=nothing)
    assert failed3 == set(), note3
    assert not nothing.exists()

    # And a probe that could not run at all stays INCONCLUSIVE, unexplained, empty.
    stub = tmp_path / "python-without-pytest"
    stub.write_text("#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n",
                    encoding="utf-8")
    stub.chmod(0o755)
    broke = tmp_path / "round3" / G.BASE_PROBE_EXCERPTS_FILE
    failed4, note4 = G._failures_at_base(stub, repo, base,
                                         ["tests/test_pre.py::test_already_broken"],
                                         tmp_path / "scratch4", excerpt_path=broke)
    assert failed4 == set() and "INCONCLUSIVE" in note4, note4
    assert not broke.exists(), "an inconclusive probe stored bodies for nothing"


def test_the_probes_bodies_lay_where_gate_json_lays_not_in_the_worktree(tmp_path, monkeypatch):
    """The first cut of this feature wrote the probe's bodies under
    `worktree.round_dir` and commented that they sat "beside `gate.json`". They did
    not: that path is `~/lloyd-work/<id>`, the round's WORKING tree, which
    `worktree.remove()` `shutil.rmtree`s and the retention sweep reclaims after
    `WORKTREE_DIR_MAX_AGE_DAYS` — the same defect one directory level up, wearing
    the right file name. Two directories share the word `round_dir`, so this names
    which one the store resolves to, then deletes the other to prove it.

    The edit stays in an unrelated file so this node keeps going down the by-FILE
    probe: since #4649 a red in a touched file goes to a second probe and a second
    sidecar, whose placement is pinned by
    `test_a_touched_file_node_that_reproduces_at_base_is_the_bases`.
    """
    _small_floors(monkeypatch)
    # Named so `worktree.round_dir(g.round_id)` IS the tree this round stands on:
    # the deletion below then removes something real.
    g, repo, wt, _base = _round_over_red_tree(tmp_path, monkeypatch, "SM_T")
    # In production the artifact directory exists before the ladder runs:
    # `run_spec.yaml` is written at round start, `gate.running` before the gate.
    # Where it is absent `base_probe_excerpts_path` answers None, and a rung with
    # no round directory writes nothing rather than inventing one.
    (G.S.ROUNDS_DIR / g.round_id).mkdir(parents=True)
    try:
        ok, detail, data = g.rung_tests()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    assert ok is True, f"{detail}\n{data.get('base_probe')}"

    p = G.S.ROUNDS_DIR / g.round_id / G.BASE_PROBE_EXCERPTS_FILE
    assert p == G.base_probe_excerpts_path(g.round_id), G.base_probe_excerpts_path(g.round_id)
    assert p.is_file(), "the probe wrote no bodies into the round's artifact directory"
    body = json.loads(p.read_text(encoding="utf-8"))["excerpts"]
    assert "assert False" in body["tests/test_pre.py::test_already_broken"], body

    # The two directories are different trees, and this is the call that removes
    # one of them — `worktree.remove()`'s own `shutil.rmtree`, and the retention
    # sweep's, both reach `~/lloyd-work/<id>`.
    worktree_root = G.W.round_dir(g.round_id)
    assert worktree_root != p.parent and worktree_root not in p.parents, (worktree_root, p)
    shutil.rmtree(worktree_root, ignore_errors=True)
    assert not worktree_root.exists()
    assert "assert False" in json.loads(p.read_text(encoding="utf-8"))[
        "excerpts"]["tests/test_pre.py::test_already_broken"], "the bodies died with the worktree"


# ── #3550: a green diff lands though a DIFFERENT file's bound clause is red at base ──

def _red_tree_wt(tmp_path):
    """A round whose diff touches `app/x.py` + `tests/test_x.py`, in a tree where
    `tests/test_old.py` — a file the diff never touches — is red at base.

    `app/x.py` is ten lines, so the line numbers the stub grader cites are inside it.
    `tests/test_old.py::test_before` is the node the `tests` rung measures failing at base
    and passes over, and the node a bound clause names. That asymmetry is the whole item:
    the round is scoped to one file pair and is refused today over a node in the third.
    """
    (tmp_path / "app").mkdir(exist_ok=True)
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "app" / "x.py").write_text("".join(f"V{i} = {i}\n" for i in range(1, 11)),
                                           encoding="utf-8")
    (tmp_path / "tests" / "test_x.py").write_text("def test_one():\n    assert 1\n",
                                                  encoding="utf-8")
    (tmp_path / "tests" / "test_old.py").write_text("def test_before():\n    assert 0\n",
                                                    encoding="utf-8")
    return tmp_path


def _two_clause_round(monkeypatch, tmp_path, clause2_nodes, clause2_note, red_nodes):
    """Wire one rung: clause 1 the round's own scope, clause 2 the red file's."""
    g = _ReviewGate(tmp_path)
    g.report.changed_paths = ["app/x.py", "tests/test_x.py"]
    g.report.rungs[-1].data = {"passed": 10, "pre_existing_failures": list(red_nodes)}
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "clauses": ["the promoted path checks the new condition (tests/test_x.py::test_one)",
                    f"the audit claim holds ({clause2_nodes})"],
        "human_clauses": [], "source": "backlog item #7", "item_id": 7})
    _stub_grader(monkeypatch, tmp_path, {
        "premise": "sound",
        "clauses": [
            {"clause": 1, "verdict": "met", "evidence_path": "app/x.py", "evidence_line": 3,
             "test_node_id": "tests/test_x.py::test_one", "how_verified": "ran",
             "note": "ran the changed test"},
            {"clause": 2, "verdict": "partial", "evidence_path": "app/x.py",
             "evidence_line": 4, "test_node_id": clause2_nodes, "how_verified": "ran",
             "note": clause2_note},
        ],
        "test_honesty": [], "seams_unverified": [], "summary": "one scope closed"})
    return g


def test_rung_review_lands_a_green_diff_though_another_files_clause_is_red(tmp_path, monkeypatch):
    """#3550 clause 4, end to end: the rung itself, at a base where another file is red.

    This is the boundary the unit tests in tests/test_automod_review.py cannot cross:
    `rung_review` reads `pre_existing_failures` off the tests rung's data, hands it to the
    grader's prompt and to `parse_review`, and decides from what comes back. Clause 1 is the
    round's own scope and is graded `met`; clause 2 names
    `tests/test_old.py::test_before`, measured red at base and graded `partial` — exactly
    what SM_20261029_173923's grader said of its clauses 2/3/4, which is what refused that
    round (review rung ok: false, 514.93 s) after its tests rung had already passed over the
    same seven nodes (ok: true, 980.14 s).

    After the change the rung returns ok, clause 2 is recorded `post_landing` so it rides the
    item's owed list with the grader's reason attached, and no finding quotes it.
    """
    _red_tree_wt(tmp_path)
    g = _two_clause_round(monkeypatch, tmp_path, "tests/test_old.py::test_before",
                          "that audit claim is still red", ["tests/test_old.py::test_before"])
    ok, detail, data = g.rung_review()
    assert ok is True, detail
    by_clause = {c["clause"]: c for c in data["clauses"]}
    assert by_clause[1]["verdict"] == "met", by_clause[1]
    assert by_clause[2]["verdict"] == "post_landing", by_clause[2]
    assert "that audit claim is still red" in by_clause[2]["note"], by_clause[2]["note"]
    assert "audit claim" not in detail, detail


def test_rung_review_still_refuses_when_one_cited_node_is_not_measured_red(tmp_path,
                                                                           monkeypatch):
    """#3550 clause 4, the other side of the same rung: one unmeasured node still refuses.

    Identical setup except clause 2 also cites `tests/test_old.py::test_after`, which the
    tests rung did NOT report. The leniency is per node and never covers a node the round
    could have turned green, so the rung refuses and clause 2 keeps its blocking `partial`:
    the relaxation cannot be widened by aiming a clause at a file that happens to hold one
    red node.
    """
    _red_tree_wt(tmp_path)
    (tmp_path / "tests" / "test_old.py").write_text(
        "def test_before():\n    assert 0\n\n\ndef test_after():\n    assert 0\n",
        encoding="utf-8")
    g = _two_clause_round(
        monkeypatch, tmp_path,
        "tests/test_old.py::test_before, tests/test_old.py::test_after",
        "the second half is still the round's to fix", ["tests/test_old.py::test_before"])
    ok, detail, data = g.rung_review()
    assert ok is False, detail
    by_clause = {c["clause"]: c for c in data["clauses"]}
    assert by_clause[2]["verdict"] == "partial", by_clause[2]
    assert not by_clause[2]["note"].startswith("pre-existing:"), by_clause[2]["note"]



# --- #3770: the chrome bundle's build provenance ------------------------------- #
#
# `chrome-extension/dist/service-worker.js` became a path a round may edit when #3646
# admitted it, and every test that reads it asserts LITERALS are present — a hand-edited
# minified bundle that keeps the harvested literals passes all ten of them. These nodes pin
# the tripwire: build the worker with the config Chrome's build uses and require the bytes.
# None of them runs vite. `_frontend_gate`'s precedent is a `_fake_build` that writes into
# the outDir it is handed, and the same shape covers the red leg, the skip legs and the
# porcelain leg here, because what is under test is what the node DECIDES from the build's
# exit code and the file it produced — not whether vite works on this box.

import re

CHROME_WORKER_SRC = "chrome-extension/src/background/service-worker.ts"
CHROME_BUNDLE = "chrome-extension/dist/service-worker.js"
TRACKED_WORKER_BYTES = b"const a=1;export const KIND=\"focus-session\";\n"
README_WITH_BUILD_LINE = (
    "# Lloyd Companion - Chrome extension\n"
    "\n"
    "```\nbash\ncd web && VITE_API_BASE='http://127.0.0.1:8080/api' npx vite build "
    "-c vite.chrome.config.ts && cd ..\n```\n")

# The panel half (#4171). The chunk NAMES are this HEAD's real shipped ones — `41bc89de`
# renamed the pre-#3963 `sidepanel-BaMPpFsS.js` to the `-Bf8Ekfot.js` below — because the
# whole point of the compare is that a name is a hash and the trigger set therefore matches
# a prefix; the BYTES are synthetic, since these nodes test what the node DECIDES.
PANEL_HTML = "chrome-extension/dist/sidepanel.html"
PANEL_ASSETS = "chrome-extension/dist/assets/"
PANEL_CHUNK_JS = "sidepanel-Bf8Ekfot.js"
PANEL_CHUNK_CSS = "sidepanel-CDg8mPEj.css"
TRACKED_PANEL_HTML = (b'<!doctype html>\n<script type="module" crossorigin '
                      b'src="/assets/sidepanel-Bf8Ekfot.js"></script>\n')
TRACKED_PANEL_JS = b"console.log('panel');\n"
TRACKED_PANEL_CSS = b".root{color:red}\n"
#: Everything the build puts under `chrome-extension/dist/` except the worker, keyed by
#: path relative to that directory — so one dict seeds BOTH the tracked tree and the fake
#: build's output, and agreement is the same literal on both sides.
PANEL_HALF = {"sidepanel.html": TRACKED_PANEL_HTML,
              f"assets/{PANEL_CHUNK_JS}": TRACKED_PANEL_JS,
              f"assets/{PANEL_CHUNK_CSS}": TRACKED_PANEL_CSS}


def _chrome_repo(live_repo, *, tracked=TRACKED_WORKER_BYTES,
                 readme=README_WITH_BUILD_LINE, panel=None):
    """Give the scratch repo the chrome half the grant admits, and commit it.

    Called BEFORE `_frontend_gate`, which branches its worktree at the live HEAD, so the
    worktree under test carries `chrome-extension/` the way a real round's does and the node
    compares against bytes that are genuinely tracked.
    """
    _chrome = live_repo / "chrome-extension"
    _dist = _chrome / "dist"
    # Wipe the whole half first: `live_repo` is SESSION-scoped and every node commits what it
    # stages, so a panel half written by one node is still tracked for the next — and a node
    # that asks for no panel half is precisely a node asserting what ABSENCE looks like.
    if _chrome.exists():
        shutil.rmtree(_chrome)
    _dist.mkdir(parents=True)
    (_chrome / "README.md").write_text(readme)
    (live_repo / "chrome-extension" / "dist" / "service-worker.js").write_bytes(tracked)
    # Keyed by path relative to `chrome-extension/dist/`, the same dict `_fake_chrome_run`
    # takes, so a test that wants a MATCHING panel half passes the one literal `PANEL_HALF`
    # twice and a test that wants a disagreement changes one value on one side.
    for rel, blob in (panel or {}).items():
        target = live_repo / "chrome-extension" / "dist" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
    git(live_repo, "add", "-A", "chrome-extension")
    git(live_repo, "commit", "-qm", "chrome half for the provenance nodes")
    return live_repo


def _fake_chrome_run(*, produce=TRACKED_WORKER_BYTES, ok=True, dirty=None,
                     writes=None, calls=None, panel=None):
    """A `_run` that plays vite for the chrome config: writes `produce` into the outDir.

    Only the vite invocation is faked. `git status --porcelain` inside the provenance node
    must reach the REAL git, or the porcelain leg of clause 4 would be a fake reading a
    fake: the dirty test writes bytes into the worktree precisely so that real `git status`
    reports them.

    `dirty` is a {repo-relative path: bytes} map applied to the worktree as if the build had
    rewritten it with new content; `writes` is the same shape but content-identical, standing
    in for the config's copy plugin, which rewrites `chrome-extension/dist/manifest.json` and
    `icons/` at their ABSOLUTE paths no matter what `--outDir` says.
    """
    real_run = G._run          # captured now, while G._run is still the subprocess runner

    def _run(cmd, cwd=None, env=None, timeout=900.0):
        import types
        if not str(cmd[0]).endswith("node_modules/.bin/vite"):
            return real_run(cmd, cwd=cwd, env=env, timeout=timeout)
        if calls is not None:
            calls.append({"cmd": list(cmd), "cwd": cwd, "env": dict(env or {})})
        out_dir = Path(cmd[cmd.index("--outDir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "service-worker.js").write_bytes(produce)
        # The panel half, keyed the same way `_chrome_repo` keys it. Only what is passed is
        # emitted: a test that passes nothing reproduces a base whose build produced no
        # panel, which is a real state the node must answer as "nothing to compare".
        for rel, blob in (panel or {}).items():
            target = out_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
        # Two maps, one loop shape: `dirty` writes NEW content (porcelain reports it),
        # `writes` writes the SAME content the tree already tracks (porcelain does not) —
        # that difference is clause 4's two arms and the only thing separating them.
        for mapping in (dirty or {}, writes or {}):
            for rel, blob in mapping.items():
                target = Path(cwd).parent / rel          # cwd is <worktree>/web
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(blob)
        return types.SimpleNamespace(returncode=0 if ok else 1,
                                     stdout="" if ok else "rollup failed", stderr="")
    return _run


def test_the_frontend_predicate_admits_web_and_the_two_granted_chrome_paths():
    """#3770 clause 3 at the level both callers share, and clause 2's trigger set.

    The predicate is the whole of clause 3: `rung_frontend`'s filter and `_reuse_rule`'s
    frontend branch both ask it, so a chrome-only commit cannot be a "no frontend changed"
    skip in one and a re-run in the other. The refusals are the point of the second half:
    both manifests, `README.md`, `url.ts`, the `.tsx` and `.js` look-alikes of the worker
    source, and the prefix traps all stay OUT. #4171 moved the panel html and its hashed
    chunks from that list into the set, because the node now has bytes to check there; what
    still keeps a `chrome-extension/`-keyed predicate wrong is `manifest.json` — a permission
    surface, and a SIBLING of `dist/assets/` rather than a member, so the one admitted prefix
    cannot widen to its parent — plus the README and the worker source's look-alikes. `web`
    and `webfoo/x.ts` are here because the predicate replaced a `startswith("web/")` and must
    refuse everything that one refused.
    """
    assert G.frontend_changed(["web/src/api.ts"]) == ["web/src/api.ts"]
    for trigger in G.FRONTEND_TRIGGER_PATHS:
        assert G.frontend_changed([trigger]) == [trigger], trigger
    # A filter, not a set: the diff's order survives, because the result is what the detail
    # counts ("N frontend file(s)") and what the dashboard probe is handed as `changed_paths`.
    # `git diff --name-only` reports a path once per diff, so a predicate that silently
    # de-duplicated or re-ordered would make that count disagree with the diff it came from
    # with no caller able to see that it had.
    assert (G.frontend_changed(["web/src/main.tsx", "README.md", CHROME_BUNDLE,
                                "app/m.py", CHROME_WORKER_SRC, "web/src/api.ts"])
            == ["web/src/main.tsx", CHROME_BUNDLE, CHROME_WORKER_SRC,
                "web/src/api.ts"]), (
        "the predicate is not an order-preserving filter over the paths it is given, so the "
        "detail's frontend file count and the probe's changed-path list disagree with the "
        "diff")
    assert G.frontend_changed([]) == []
    # A panel-half chunk that exists is a trigger; one that does not is the shape a rename
    # leaves behind, so both are here under their real names. `41bc89de` renamed the pre-#3963
    # `assets/sidepanel-BaMPpFsS.js` to `-Bf8Ekfot.js`, and a list naming the old one refuses
    # a path the tree has not contained since — which is how a stale refusal reads green.
    assert (G.frontend_changed([PANEL_HTML, f"{PANEL_ASSETS}sidepanel-Bf8Ekfot.js"])
            == [PANEL_HTML, f"{PANEL_ASSETS}sidepanel-Bf8Ekfot.js"]), (
        "a panel-only diff — the shipped html plus the chunk its new `src=` names, the exact "
        "shape of a #3769 rebuild commit — is not frontend, so the rung skips it and "
        "_reuse_rule reuses somebody else's green")
    for refused in ("app/m.py", "chrome-extension/manifest.json",
                    "chrome-extension/dist/manifest.json", "chrome-extension/README.md",
                    "chrome-extension/dist/icons/16.png",
                    "chrome-extension/dist/assetsess/x.js",
                    "chrome-extension/src/background/url.ts",
                    "chrome-extension/src/background/service-worker.tsx",
                    "chrome-extension/src/background/service-worker.js",
                    "chrome-extension", "chrome-extension/", "web", "webfoo/x.ts", ""):
        assert refused not in G.frontend_changed([refused]), (
            f"{refused!r} counts as a frontend change; the rung would then run its tsc, "
            "vitest and dashboard probe on a diff that touched none of the frontend")
    # The trigger set is the worker pair PLUS the panel html by name, and the prefix carries
    # the hashed chunks — three names and one prefix, which is what `chrome_dist` spells and
    # what the grant admits. The relation to the grant still matters and is still pinned: the
    # set must stay inside what a round is allowed to write, and the admitted-but-untriggered
    # remainder is now exactly the copy plugin's outputs, which the porcelain leg owns.
    from scripts.automod import spec as SPEC
    admitted = {e for e in SPEC.ALLOWED_GLOBS
                if e.startswith("chrome-extension/") and "*" not in e}
    assert set(G.FRONTEND_TRIGGER_PATHS) <= admitted, (
        "the trigger set names a path the chrome grant does not admit, so this node would "
        "refuse a round for editing a file it was never granted")
    assert admitted - set(G.FRONTEND_TRIGGER_PATHS) == set(), admitted
    assert list(G.FRONTEND_TRIGGER_PATHS) == [CHROME_WORKER_SRC, CHROME_BUNDLE,
                                              PANEL_HTML]
    assert list(G.PANEL_TRIGGER_PREFIXES) == [PANEL_ASSETS], (
        "the chunk prefix moved out of the module the trigger set reads, so a diff naming a "
        "renamed chunk is invisible to both callers again")


def test_a_chrome_only_diff_runs_the_rung_and_the_provenance_node(
        live_repo, tmp_path, monkeypatch):
    """Clauses 1, 2 and 5 together, across the boundary the change actually crosses.

    This is the node a round's gate really reaches: a diff with a chrome path and NO `web/`
    path — the exact shape of `dc81f046`, which rewrote the bytes Chrome loads while the
    frontend rung answered "no frontend changed" — must reach the provenance node and must
    report its verdict in the detail beside the tsc and build timings. Nothing here can be
    red except the chrome node, so the call list is the evidence that the rung ran at all:
    the old filter would have proven the same thing by NOT calling anything.
    """
    _chrome_repo(live_repo)
    calls = []
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(calls=calls))
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    assert calls, "the provenance node never ran for a diff that changed the bundle"
    assert "byte-for-byte" in detail and "porcelain-clean" in detail, detail
    assert data["chrome_build_seconds"] is not None
    row = data["chrome_bundle_provenance"]
    assert row["chrome_produced_bytes"] == row["chrome_tracked_bytes"] == \
        len(TRACKED_WORKER_BYTES), row
    assert data["changed_frontend"] == [CHROME_BUNDLE]
    assert data["changed_web"] == [], (
        "`changed_web` grew a chrome path, so the dashboard probe's change list and the "
        "ledger key that has always named web/ files both moved without being asked")


def test_a_web_only_round_runs_the_node_and_records_a_panel_disagreement(
        live_repo, tmp_path, monkeypatch):
    """Clause 5: the wider graph is OBSERVED, and only the round that ships bytes is refused.

    #3770 skipped this round entirely — "neither path is in this diff, so there is no bundle
    whose provenance this node could check" — which is the sentence that made a panel rebuild
    invisible from the dashboard side too: a `web/src/sidepanel/**` commit runs the rung, and
    if the shipped panel bytes are stale, the only node that could see it declined to look.
    #4171 pays the one extra vite build (2.57 s and 2.91 s on the only two real chrome builds
    in the store's history) and keeps the consequence proportionate: with no byte path of
    its own in the diff this round can still be innocent, so every leg RECORDS. What makes the
    record worth having is that it is the same verdict the blocking leg would have returned,
    with the same numbers — `chrome_panel_would_red` beside the emitted and tracked byte
    counts — which is the count owed-check promotes the leg on. The
    `chrome-extension/README.md` in the changed list is #3770's own leg and stays refused by
    the predicate: a chrome path the grant does not admit moves nothing here either.
    """
    _chrome_repo(live_repo)
    calls = []
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=["web/src/App.tsx", "chrome-extension/README.md"],
                           head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(calls=calls, panel={
        "sidepanel.html": b"<html>a rebuild nothing asked for</html>\n"}))
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    assert calls, "the wider leg skipped the build, so there is no observation to record"
    assert "RECORDED" in detail, detail
    row = data["chrome_bundle_provenance"]
    assert row["chrome_panel_would_red"] is True, row
    assert row["chrome_panel_bytes_compared"] == 0, row
    assert row["chrome_panel_emitted_bytes"] == 41, row
    assert row["chrome_panel_tracked_bytes"] == 0, row
    # The worker half agrees here (the fake emits the tracked bytes), so the worker records
    # nothing: the two legs are decided apart, not by one verdict covering the whole dist.
    # The worker half AGREES, so it contributes nothing: the legs are decided apart, not by
    # one verdict over the whole of `dist/`.
    assert "chrome_worker_would_red" not in row, row
    assert row["chrome_verdict"] == (
        "recorded, not blocking: chrome_panel_would_red"), row
    assert CHROME_WORKER_SRC in detail and CHROME_BUNDLE in detail, detail
    # A build DID run here (`calls` above), so its seconds are recorded. The `is None` claim
    # belongs to the skip arms alone — `chrome_build_seconds` is present only on an arm that
    # built, and the node beside this one pins that absence — so demanding None here would
    # assert a build that this node proves happened had not happened.
    assert isinstance(data["chrome_build_seconds"], float) \
        and data["chrome_build_seconds"] >= 0.0, data["chrome_build_seconds"]


def test_the_node_builds_with_the_chrome_config_and_the_readme_api_base(
        live_repo, tmp_path, monkeypatch):
    """Clause 1's invocation, read off the command and environment it actually used.

    `_vite_build` hardcodes its argument list with no `-c`, so the chrome config had never
    been run by any code in the repo; this is the pin that says it runs now, with the
    README's API base harvested rather than a literal in gate.py that would rot the first
    time someone repoints the default, and into a scratch outDir rather than the tracked one
    — the temp `--outDir` is load-bearing, because with the config's default the build
    overwrites the tracked panel assets and dirties the very tree it is checking.
    """
    _chrome_repo(live_repo)
    calls = []
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(calls=calls))
    ok, detail, data = g.rung_frontend()
    assert ok and len(calls) == 1, (ok, detail, len(calls))
    cmd = calls[0]["cmd"]
    assert cmd[0].endswith("node_modules/.bin/vite"), cmd
    assert cmd[1] == "build"
    assert cmd[cmd.index("-c") + 1] == "vite.chrome.config.ts", cmd
    assert "--emptyOutDir" in cmd and "--logLevel" in cmd, cmd
    out_dir = Path(cmd[cmd.index("--outDir") + 1])
    assert out_dir != wt / "chrome-extension" / "dist", cmd
    assert out_dir.is_relative_to(Path.home() / "lloyd-work"), (
        "the scratch outDir is not a gate scratch dir, so `clean_scratch` will never sweep "
        "it and a red round leaves a tree-sized copy of the build behind")
    assert calls[0]["cwd"] == wt / "web", calls[0]["cwd"]
    assert calls[0]["env"]["VITE_API_BASE"] == "http://127.0.0.1:8080/api", calls[0]["env"]
    assert data["chrome_bundle_provenance"]["chrome_api_base"] == \
        "http://127.0.0.1:8080/api", data["chrome_bundle_provenance"]


def test_a_readme_without_a_build_line_is_a_stated_skip_not_a_default_api_base(
        live_repo, tmp_path, monkeypatch):
    """The harvest, refused rather than invented.

    Falling back to a hardcoded base would build a worker whose API base is a guess and then
    call the result provenance: the byte compare would red for the wrong reason on every
    round whose README had been edited, and green for the wrong reason if the guess ever
    happened to match. This is `frontend_probe`'s `api_base_harvested` rule, one rung later.
    """
    _chrome_repo(live_repo, readme="# Lloyd Companion\n\nNo build command here.\n")
    calls = []
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(calls=calls))
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    assert not calls, "a build ran with no harvested API base"
    assert "chrome bundle provenance skipped" in detail, detail
    assert "chrome-extension/README.md" in detail, detail
    # The shipped wording, quoted exactly: the node says what an unset base would BAKE,
    # because that is the mechanism by which a missing README line becomes a wrong bundle.
    assert "bake '/api' instead" in detail, detail
    # The skip arm's dict is `{skipped, reason}` — a named skip, not a zero-cost build — and
    # the rung's record repeats it under `chrome_bundle_provenance`. Pinned as a shape: a
    # reader must be able to tell "the node declined" from "the node ran and cost 0.0s", and
    # the rung's top-level `chrome_build_seconds` key is only present on the arms that built.
    assert data["chrome_bundle_provenance"]["skipped"] is True, data
    assert "VITE_API_BASE" in data["chrome_bundle_provenance"]["reason"], data


def test_the_node_reds_on_a_hand_edited_bundle_naming_both_byte_counts(
        live_repo, tmp_path, monkeypatch):
    """Clause 1's red leg, which is clause 4's item-level leg: the bundle a round shipped.

    The edit is the one every existing test lets through — a pinned literal added straight to
    the minified file, which keeps the harvested literals and the API base and so passes all
    twelve nodes in tests/test_chrome_extension_manifest_tracked.py. The verdict has to name
    both byte counts, because "the bytes differ" tells a reader nothing about whether they
    were 2 bytes off or the file is a different document. What it says NOTHING about is the
    panel half — not because that half cannot be byte-compared (it can, and #4171 compares
    it beside this one from the same build; `41bc89de`'s second identical build left
    `chrome-extension/dist/` porcelain-clean, hashed names included) but because this repo
    has no panel bytes at all, so the compare has nothing to answer with. A red that named a
    half it never looked at would send the reader chasing a finding that is not in the detail.
    """
    _chrome_repo(live_repo)
    calls = []
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})
    monkeypatch.setattr(
        G, "_run", _fake_chrome_run(produce=b"x" * (len(TRACKED_WORKER_BYTES) + 7),
                                    calls=calls))
    ok, detail, data = g.rung_frontend()
    assert ok is False, detail
    # A REFUSED arm returns the node's dict flat, unwrapped: the rung's failing return is
    # `return False, c_detail, c_data`, so the row the reader gets on a red round has the
    # `chrome_*` keys at the top level. Pinned as a shape because the two shapes are not
    # interchangeable — a ledger consumer that reads `chrome_bundle_provenance` on a red row
    # reads nothing at all, which is the difference between a finding and a silence.
    row = data
    assert (f"produced {len(TRACKED_WORKER_BYTES) + 7} bytes" in detail
            and f"the tracked file is {len(TRACKED_WORKER_BYTES)}" in detail), detail
    assert row["chrome_produced_bytes"] == len(TRACKED_WORKER_BYTES) + 7, row
    assert row["chrome_tracked_bytes"] == len(TRACKED_WORKER_BYTES), row
    assert CHROME_BUNDLE in detail, detail
    assert "npx vite build -c vite.chrome.config.ts" in detail, detail
    assert "cd web && VITE_API_BASE='http://127.0.0.1:8080/api'" in detail, detail
    # The repo fixture has no panel half, so the compare had nothing to answer with and the
    # red must not mention it: a refusal that names a half it never looked at is a claim
    # about a file the reader cannot find, and #4171's whole point is that the half IS
    # comparable now — which makes the sentence assembled at the bottom of this file (the
    # phrase is built from fragments there precisely so this comment cannot be the hit that
    # check reports) the one sentence here that
    # has to stay absent.
    assert "panel" not in detail, detail
    assert data["chrome_panel_bytes_compared"] == 0, data


def test_a_round_that_rebuilds_the_worker_clears_the_node(
        live_repo, tmp_path, monkeypatch):
    """The green leg of the same boundary: source changed, bundle rebuilt, bytes match.

    The round edits the source AND the bundle, which is what the grant is for. What makes
    this a leg and not a tautology is the byte identity: the fake build returns the bytes
    that are tracked, which is what a real `npx vite build -c vite.chrome.config.ts` produces
    — measured twice byte-identical to tracked at this repo's HEAD, the worker entry having a
    fixed name precisely because the config names it.
    """
    _chrome_repo(live_repo)
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=[CHROME_WORKER_SRC, CHROME_BUNDLE], head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(produce=TRACKED_WORKER_BYTES))
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    assert "byte-for-byte" in detail, detail
    row = data["chrome_bundle_provenance"]
    assert row["chrome_tracked_bytes"] == len(TRACKED_WORKER_BYTES), row


def test_a_panel_disagreement_on_a_worker_only_diff_is_recorded_not_refused(
        live_repo, tmp_path, monkeypatch):
    """The wider leg: a panel half that disagrees is RECORDED on a worker-only diff (#4171).

    #3770 wrote this case as "the panel half is not compared, because comparing it would sit
    every chrome round red". #4171 keeps the green and moves the judgement: the comparison
    runs, and only the CONSEQUENCE depends on whether the diff names a panel path. It does
    not here — `changed` is the worker pair alone — so a rebuild of `web/src/sidepanel/**`
    may legitimately be outstanding in a round that never touched the panel, and blaming
    this round for it would be the permanent-red #3770 was right to refuse. What it must not
    be is invisible: the leg names what disagrees, counts the bytes on both sides, and sets
    `chrome_panel_would_red`, which is the exact count owed-check needs to promote the leg to
    blocking after ten panel-naming rounds show zero. The disagreement below is shaped like a
    real rebuild's: a re-hashed chunk and a `sidepanel.html` naming it, while
    `service-worker.js` comes out byte-identical.
    """
    import types

    _chrome_repo(live_repo)
    tracked_panel = b'<html><script src="/assets/sidepanel-Bf8Ekfot.js"></script></html>\n'
    (live_repo / "chrome-extension" / "dist" / "sidepanel.html").write_bytes(tracked_panel)
    git(live_repo, "add", "chrome-extension/dist/sidepanel.html")
    git(live_repo, "commit", "-qm", "tracked panel html for the wider-graph leg")
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})
    real = G._run

    def build(cmd, cwd=None, env=None, timeout=900.0):
        if not str(cmd[0]).endswith("node_modules/.bin/vite"):
            return real(cmd, cwd=cwd, env=env, timeout=timeout)
        out_dir = Path(cmd[cmd.index("--outDir") + 1])
        (out_dir / "service-worker.js").write_bytes(TRACKED_WORKER_BYTES)
        (out_dir / "sidepanel.html").write_bytes(
            b'<html><script src="/assets/sidepanel-B1WTfEMd.js"></script></html>\n')
        (out_dir / "assets").mkdir(parents=True, exist_ok=True)
        (out_dir / "assets" / "sidepanel-B1WTfEMd.js").write_bytes(b"rebuilt panel\n")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(G, "_run", build)
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    assert "byte-for-byte" in detail, detail
    assert "RECORDED" in detail, detail
    row = data["chrome_bundle_provenance"]
    assert row["chrome_produced_bytes"] == row["chrome_tracked_bytes"] == \
        len(TRACKED_WORKER_BYTES), row
    # The recorded verdict, with its numbers: this is the count owed-check promotes the leg
    # on, so it has to be on the rung data rather than only in the prose a human reads.
    assert row["chrome_panel_would_red"] is True, row
    # The two totals, each side's own sum, both on the row: this round's tree ships a panel
    # half that the rebuild does not reproduce (an unrequested rebuild), so the totals are
    # UNEQUAL and that inequality is the whole observation. Stated as a relation rather than
    # as literals because what this node owns is the recorded verdict and the presence of
    # both numbers — the byte sizes belong to the fixtures, and a literal here moves every
    # time a fixture byte moves without changing what the leg decided.
    emitted_total = row["chrome_panel_emitted_bytes"]
    tracked_total = row["chrome_panel_tracked_bytes"]
    assert emitted_total > 0 and tracked_total > 0 and emitted_total != tracked_total, row
    # What was PROVEN equal, never a count of what was looked at, so it can never exceed the
    # smaller side — the promotion count reads this key and must not be able to read a total.
    assert row["chrome_panel_bytes_compared"] <= min(emitted_total, tracked_total), row
    assert row["chrome_verdict"] == (
        "recorded, not blocking: chrome_panel_would_red"), row
    assert git(wt, "status", "--porcelain", "--", "chrome-extension/").stdout == ""


def test_the_node_reds_when_the_build_dirties_the_worktree(
        live_repo, tmp_path, monkeypatch):
    """Clause 4: the copy plugin writes outside `--outDir`, and that write must be seen.

    `copyExtensionStatic().closeBundle` rewrites `chrome-extension/dist/manifest.json` and
    `icons/` at their absolute paths whatever `--outDir` says. Today the rewrite is
    content-identical so porcelain is empty; a config that starts emitting something new, or
    a round that tracked a different manifest, would leave the round's diff missing bytes the
    build produced. The offending paths are named because "the tree is dirty" without them
    sends the reader to `git status` on a worktree that is deleted after the round.
    """
    _chrome_repo(live_repo)
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(
        produce=TRACKED_WORKER_BYTES,
        dirty={"chrome-extension/dist/manifest.json": b'{"changed": true}\n'}))
    ok, detail, data = g.rung_frontend()
    assert ok is False, detail
    assert "dirty under chrome-extension/" in detail, detail
    assert "chrome-extension/dist/manifest.json" in detail, detail
    assert "copy plugin" in detail, detail


def test_the_copy_plugin_rewriting_content_identically_leaves_the_node_green(
        live_repo, tmp_path, monkeypatch):
    """Clause 4's pass arm, which is the state the node ships in.

    The plugin rewrites the manifest on every build with the same bytes; porcelain reports
    nothing, and the node must not invent a finding out of a touched mtime. The file is
    rewritten here with its OWN content, which moves the mtime and not the blob — the exact
    thing a real chrome build does to a clean tree, measured: `dist/manifest.json` mtime
    changed and `cmp` against the tracked copy stayed silent.
    """
    _chrome_repo(live_repo)
    manifest = b'{"manifest_version": 3, "name": "Lloyd Companion"}\n'
    (live_repo / "chrome-extension" / "dist" / "manifest.json").write_bytes(manifest)
    git(live_repo, "add", "chrome-extension/dist/manifest.json")
    git(live_repo, "commit", "-qm", "tracked manifest for the copy-plugin leg")
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})
    assert git(wt, "status", "--porcelain", "--", "chrome-extension/").stdout == ""
    monkeypatch.setattr(G, "_run", _fake_chrome_run(
        produce=TRACKED_WORKER_BYTES,
        writes={"chrome-extension/dist/manifest.json": manifest}))
    ok, detail, data = g.rung_frontend()
    assert ok is True, (detail, data.get("chrome_bundle_provenance"))
    assert "porcelain-clean" in detail, detail


def test_a_base_without_the_chrome_half_is_a_stated_skip(
        live_repo, tmp_path, monkeypatch):
    """A base with no `chrome-extension/` at all is a skip, never a failure.

    A worktree branched at a base without the chrome half cannot be compared, and the node
    must not turn "nothing to compare" into "your bundle is wrong" — the same asymmetry
    #3571 records for the tracked manifest nodes, where a missing file is a stated skip. It
    returns before the build too: the seconds it would spend cannot buy a verdict.
    """
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})   # no _chrome_repo: base has no chrome/
    calls = []
    monkeypatch.setattr(G, "_run", _fake_chrome_run(calls=calls))
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    # The arm that answers is the README one, and the ORDER is the finding: with no
    # `chrome-extension/` in the base at all there is no README to harvest, so the node
    # refuses to guess an API base and never launches a build. The deletion arm below this
    # one ("a round deleted the file Chrome loads") is reachable only on a tree that HAS a
    # README and a build and lacks the tracked bundle — a different round, and it is pinned
    # there rather than here.
    assert "chrome bundle provenance skipped" in detail and "chrome-extension/README.md" \
        in detail, detail
    assert not calls, "a build ran on a base with no chrome-extension/ to build or compare"
    assert not calls, (
        "the node ran a build to compare against a file that does not exist, which costs "
        "the build's seconds and produces a mismatch it cannot explain")


def test_the_node_skips_naming_the_vite_path_when_vite_is_absent(
        live_repo, tmp_path, monkeypatch):
    """Clause 5's skip arm, called on the node itself: no install says so, it does not fail.

    Reached directly rather than through `rung_frontend`, and that is the finding: the rung
    already refuses a round whose LIVE tree has no vite ("live web/node_modules has no vite
    — run npm install"), so through the rung this arm is unreachable and a test that drove it
    that way would fail on the rung's own guard, not on the node's. What is under test is the
    node's answer when the worktree it was handed has no install — a machine where the gate
    reached it some other way, or a future caller — and the answer must be a skip naming the
    path, because a box with no `npm install` must not have every chrome round refused by a
    check that never ran. `_vitest_run`'s None-skip is the same shape.
    """
    _chrome_repo(live_repo)
    calls = []
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})
    # No symlink yet: `_frontend_gate` only makes the LIVE install, and it is
    # `rung_frontend` itself that links it into the worktree. So the worktree handed to the
    # node here is exactly the thing the clause describes — a tree with no install.
    assert not (wt / "web" / "node_modules").exists()
    monkeypatch.setattr(G, "_run", _fake_chrome_run(calls=calls))
    ok, detail, data = G.chrome_bundle_provenance(wt, wt / "web", "SM_T")
    assert ok is True, detail
    assert "chrome bundle provenance skipped" in detail, detail
    assert "web/node_modules/.bin/vite" in detail, detail
    assert not calls, "a build was launched with no vite to run it"
    assert data == {"skipped": True, "reason": "no web/node_modules/.bin/vite"}, data


def test_the_rung_detail_records_the_chrome_build_seconds(
        live_repo, tmp_path, monkeypatch):
    """Clause 5's cost arm: the node's wall-clock sits beside the other timings.

    The frontend rung has always carried a cost line, and the reason this node needs one is
    stated on the item: its real per-round cost is measurable only after landing, and the
    trigger set is the knob to revisit if it stretches the rung. A node that adds seconds to
    a ladder and reports none is how a 20-minute gate acquires a minute nobody can point at.
    """
    _chrome_repo(live_repo)
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch, changed=[CHROME_BUNDLE],
                           head={}, base={})

    def slow_run(cmd, cwd=None, env=None, timeout=900.0):
        import types
        if not str(cmd[0]).endswith("node_modules/.bin/vite"):
            return real(cmd, cwd=cwd, env=env, timeout=timeout)
        time.sleep(0.05)
        out_dir = Path(cmd[cmd.index("--outDir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "service-worker.js").write_bytes(TRACKED_WORKER_BYTES)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    real = G._run
    monkeypatch.setattr(G, "_run", slow_run)
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    secs = data["chrome_build_seconds"]
    assert isinstance(secs, float) and secs >= 0.01, secs
    assert re.search(r"chrome bundle provenance.*in \d+\.\d+s", detail), detail


def test_a_chrome_only_delta_re_rungs_the_rung_rather_than_reusing_a_green():
    """Clause 3's second caller, which is where the bug would have survived.

    Fixing only `rung_frontend`'s filter leaves this rule: a round that passes, then commits
    a rebuild while the gate is running, would reuse the earlier green and never look at the
    rebuilt bytes. Both callers now ask the one predicate, so this delta and that filter
    cannot disagree — and the disagreement is not hypothetical, it is how `dc81f046` would
    still have skipped after only one of the two was fixed.
    """
    rule = G.Gate._reuse_rule
    assert rule("frontend", [CHROME_BUNDLE]) is None
    assert rule("frontend", [CHROME_WORKER_SRC]) is None
    assert rule("frontend", ["web/src/api.ts"]) is None
    # The #4171 leg, which is the same bug one commit later: #3769's owed rebuild lands as
    # `dist/sidepanel.html` plus the chunk its new `src=` names and nothing else, so on these
    # two paths a REBUILD COMMIT is the delta. If the prefix is missing here the round reuses
    # the green from before it shipped the bytes, which is the exact failure the predicate
    # exists for — and note the chunk name is a made-up hash, because matching it by prefix
    # is the only way a name that changes with its bytes can be matched at all.
    assert rule("frontend", [PANEL_HTML]) is None
    assert rule("frontend", [PANEL_HTML, f"{PANEL_ASSETS}sidepanel-Zk3Tq2Aa.js"]) is None
    assert rule("frontend", [f"{PANEL_ASSETS}sidepanel-Zk3Tq2Aa.js"]) is None
    assert rule("frontend", ["app/harness/loop.py"]) == "no frontend path in the delta"
    assert rule("frontend", ["chrome-extension/manifest.json"]) == (
        "no frontend path in the delta")
    assert rule("frontend", ["chrome-extension/dist/manifest.json",
                             "chrome-extension/README.md"]) == (
        "no frontend path in the delta"), (
        "the panel prefix widened to its parent directory, so a permission surface and a "
        "build instruction now re-run the rung and reuse-rule their way past it")
    assert rule("venv", [CHROME_BUNDLE]) == "no requirements path in the delta", (
        "the frontend branch fell through into another rung's rule")


# ---------------------------------------------------------------------------
# #4171 — the panel half of `chrome-extension/dist/` is byte-proven too.
#
# #3770 stopped the provenance node at the hashless worker and #3963 then admitted the panel
# half to the GRANT without touching either the trigger set or the compare, so the commit that
# ships a panel rebuild — `dist/sidepanel.html` plus the chunk its `src=` names, and nothing
# else — made no frontend path, ran no build, and could not be refused by anything in the
# ladder. These nodes are the item's clauses in order: the rebuild commit reaching the node
# and the green counting its bytes (1), the compare in both directions with each side naming
# itself (2), a seeded byte and a changed `src=` red with the README's own command in the
# detail (3), the disproved reason gone from both files that carried it (4), and the wider
# graph recording rather than refusing (5, in the renamed node above). `PANEL_HALF` is ONE
# dict handed to both `_chrome_repo` and `_fake_chrome_run`, so agreement is one literal and a
# disagreement is one value changed on one side.
# ---------------------------------------------------------------------------

PANEL_TRACKED_TOTAL = (len(TRACKED_PANEL_HTML) + len(TRACKED_PANEL_JS)
                       + len(TRACKED_PANEL_CSS))


def _panel_diff(chunk=PANEL_CHUNK_JS):
    """The diff this item is about: the panel html and the chunk its `src=` names."""
    return [PANEL_HTML, f"{PANEL_ASSETS}{chunk}"]


def test_a_panel_only_rebuild_reaches_the_node_and_counts_its_bytes(
        live_repo, tmp_path, monkeypatch):
    """Clause 1 and 3's green: a rebuild commit runs the node and it records the bytes.

    Before #4171 this exact `changed` list made NO frontend path — `dist/sidepanel.html` was
    verbatim in neither the trigger set nor the `web/` prefix, and the chunk beside it never
    could be, since its name is a hash — so `rung_frontend` answered "no frontend path" and
    skipped, and `Gate._reuse_rule` handed back the previous green. Both of those are now
    pinned directly (above, and in `test_gate_rung_reuse.py`); what this node pins is that the
    skip is gone END TO END: the build ran with the chrome config, and the green path carries
    `chrome_panel_bytes_compared` at the true total rather than at zero, because a compare that
    silently compared nothing would otherwise look exactly like a compare that passed.
    """
    _chrome_repo(live_repo, panel=PANEL_HALF)
    calls = []
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=_panel_diff(), head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(calls=calls, panel=PANEL_HALF))
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    # The README's own spelling: `vite build -c vite.chrome.config.ts`. Pinned as `-c`,
    # not `--config`: a build that silently used the dashboard config would emit a
    # panel half nothing ships and the node would compare the wrong bytes while still
    # finding a `service-worker.js`.
    assert calls and "-c" in calls[0]["cmd"] \
        and "vite.chrome.config.ts" in calls[0]["cmd"][2:], calls
    row = data["chrome_bundle_provenance"]
    assert row["chrome_panel_bytes_compared"] == PANEL_TRACKED_TOTAL, row
    assert row["chrome_panel_files_compared"] == 3, row
    # Nothing was recorded either: a panel-naming round's disagreement BLOCKS, so the
    # recorded-not-refused arm must be silent here rather than merely absent from the detail.
    assert not [k for k in row if k.endswith("_would_red")], row
    assert "RECORDED" not in detail, detail


def test_a_seeded_byte_in_a_tracked_panel_chunk_reds_the_node(
        live_repo, tmp_path, monkeypatch):
    """Clause 3, first half: one byte in a tracked chunk is refused, with the fix in it.

    The chunk is tracked as the build's own name and one byte past what the build emits, which
    is the hand-edit shape: the name still parses as a hash, so nothing about it reads as
    tampered, and #3769's own history says a chunk like this was shipped. The detail has to
    carry the README's command rather than a paraphrase — `chrome-extension/README.md` is
    where a round with no Chrome learns to rebuild — and has to name the chunk, because
    "multisets differ" without a name sends the reader to diff 3 files by hand.
    """
    _chrome_repo(live_repo, panel={**PANEL_HALF,
                                   f"assets/{PANEL_CHUNK_JS}": TRACKED_PANEL_JS + b"seeded"})
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=_panel_diff(), head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(panel=PANEL_HALF))
    ok, detail, data = g.rung_frontend()
    assert ok is False, detail
    assert "panel half" in detail and "RECORDED" not in detail, detail
    assert f"{PANEL_ASSETS}{PANEL_CHUNK_JS}" in detail, detail
    assert "npx vite build -c vite.chrome.config.ts" in detail, detail
    assert "cd web && VITE_API_BASE='http://127.0.0.1:8080/api'" in detail, detail
    # A refusal returns this node's dict FLAT on the rung's own return (the worker half
    # agreed, so nothing nested it) — which is exactly why one agreed shape matters: a
    # reader of the ledger row reaches the same keys whether the leg greened, recorded or
    # refused, and a leg that gave up first cannot delete the other half's numbers.
    row = data
    assert row["chrome_panel_emitted_bytes"] == PANEL_TRACKED_TOTAL, row
    assert row["chrome_panel_tracked_bytes"] == PANEL_TRACKED_TOTAL + 6, row


def test_a_changed_src_in_the_tracked_panel_html_reds_the_node(
        live_repo, tmp_path, monkeypatch):
    """Clause 3, second half: the shipped html naming a chunk no build emits is refused.

    This is #3769's actual state — a tracked `sidepanel.html` whose `src=` is the pre-#3963
    chunk while the tree's chunks have moved — and it is the case a name-by-name compare cannot
    see at all: every file the html names exists in the tracked tree, so file lists agree and
    the extension is broken in the browser. The byte compare sees it because the emitted html
    differs, and the detail additionally names the chunk the tracked page points at.
    """
    stale = TRACKED_PANEL_HTML.replace(b"sidepanel-Bf8Ekfot.js", b"sidepanel-BaMPpFsS.js")
    assert stale != TRACKED_PANEL_HTML
    _chrome_repo(live_repo, panel={**PANEL_HALF, "sidepanel.html": stale})
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=_panel_diff(), head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(panel=PANEL_HALF))
    ok, detail, data = g.rung_frontend()
    assert ok is False, detail
    assert "sidepanel.html" in detail, detail
    assert "sidepanel-BaMPpFsS.js" in detail, (
        "the refusal did not name the chunk the tracked page points at: " + detail)
    assert "npx vite build -c vite.chrome.config.ts" in detail, detail


@pytest.mark.parametrize("extra,missing", [(True, False), (False, True)])
def test_an_extra_or_a_missing_panel_chunk_names_itself_in_the_detail(
        live_repo, tmp_path, monkeypatch, extra, missing):
    """Clause 2's both directions, which is why the assets compare is a multiset.

    A set of names would pass a rebuild that emits one chunk twice and would call a renamed
    chunk "one missing plus one extra" without saying whether the bytes moved or vanished; a
    set of BYTES without multiplicity passes a duplicate. So each side is a Counter of blobs.
    What a Counter cannot do is name a file — bytes have no name — which is why each direction
    resolves its diff back to paths here, and why this node pins the name in both directions:
    an emitted chunk nothing references is the orphan #3769 left behind, and a missing one is
    a page that 404s in the browser.
    """
    emitted = dict(PANEL_HALF)
    tracked = dict(PANEL_HALF)
    if extra:
        # A chunk the BUILD puts out that nothing ships: the orphan #3769 left behind.
        emitted["assets/orphan-Qz7Lm2Bv.js"] = b"stale chunk from the last build\n"
    else:
        # And its opposite, which is NOT the same as deleting the tracked copy: a page that
        # 404s is a chunk the tree SHIPS and this build no longer emits, so it is the emitted
        # side that has to lose the file. Deleting from `tracked` instead would just re-run
        # the orphan case with a different name and the second direction would go untested.
        del emitted[f"assets/{PANEL_CHUNK_CSS}"]
    _chrome_repo(live_repo, panel=tracked)
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=_panel_diff(), head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(panel=emitted))
    ok, detail, data = g.rung_frontend()
    assert ok is False, detail
    if extra:
        assert f"{PANEL_ASSETS}orphan-Qz7Lm2Bv.js" in detail, detail
        assert "emitted but not tracked" in detail, detail
    else:
        assert f"{PANEL_ASSETS}{PANEL_CHUNK_CSS}" in detail, detail
        assert "tracked but not emitted" in detail, detail


def test_the_copy_plugin_outputs_stay_outside_the_panel_compare(
        live_repo, tmp_path, monkeypatch):
    """Clause 2's exclusion: `dist/manifest.json` and `dist/icons/**` are not compared.

    The chrome config's copy plugin writes those with an absolute `to`, so the build rewrites
    them no matter what `--outDir` says and the porcelain leg is the only check that can see a
    change to them — which is the right owner, because the round that edits an icon is not
    asking to have its bytes re-derived from a build. This node hands the compare a build that
    emits NO manifest and NO icons, and a tracked tree that has both: an inclusion of either
    half would read "tracked and never emitted" and refuse a round that shipped nothing wrong.
    The porcelain fake stays clean, so a red here can only be the compare over-reaching.
    """
    _chrome_repo(live_repo, panel=PANEL_HALF)
    dist = live_repo / "chrome-extension" / "dist"
    (dist / "manifest.json").write_text('{"manifest_version":3}\n')
    (dist / "icons").mkdir(parents=True, exist_ok=True)
    (dist / "icons" / "16.png").write_bytes(b"\x89PNG\r\n\x1a\nfake\n")
    git(live_repo, "add", "chrome-extension/dist/manifest.json",
        "chrome-extension/dist/icons/16.png")
    git(live_repo, "commit", "-qm", "copy-plugin outputs for the exclusion leg")
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=_panel_diff(), head={}, base={})
    monkeypatch.setattr(G, "_run", _fake_chrome_run(panel=PANEL_HALF))
    ok, detail, data = g.rung_frontend()
    assert ok is True, detail
    row = data["chrome_bundle_provenance"]
    assert row["chrome_panel_files_compared"] == 3, row
    assert row["chrome_panel_bytes_compared"] == PANEL_TRACKED_TOTAL, row


def test_the_disproved_permanent_red_reason_is_gone_from_both_files():
    """Clause 4: the reason #3770 gave for skipping the panel half is false, in both files.

    Both files claimed the hashed panel half renames itself on each build, so byte-comparing
    it would sit permanently red — `scripts/automod/gate.py` as the node's own justification and
    this file as the reason a pin gave for keeping the panel paths out of the trigger set.
    `41bc89de`'s own commit message refutes it: a second identical build leaves
    `git status --porcelain -- chrome-extension/dist/` empty, hashed names included, so the
    names move only when the source moves. The true reason for matching by content rather than
    by name is in `scripts/automod/chrome_dist.py` and in the node above: a chunk's name IS a
    hash of its bytes, so a matching name proves nothing about the bytes under it. What this
    node owns is that the two refuted sentences stay gone — the two strings below are the exact
    ones the triage re-ran, which is why they are matched literally and not paraphrased.

    It owns one more thing since #4482: that neither shipped file names a chunk the tracked tree
    does not contain. That half had the same shape as the claim it refutes — a grep for one dead
    name, `BaMPpFsS`, in one of the two files — so it went green while `scripts/automod/spec.py`
    carried a chunk name two releases stale. It is derived from `git ls-files` now, over both
    files, and reasons about names rather than remembering one.
    """
    root = G.Path(__file__).resolve().parents[1]
    # Assembled from fragments, deliberately: #4171's acceptance check is `grep -rn` for these
    # two strings over these two files, and a node that asserts their absence by spelling them
    # out fails that check itself — the fixture would be the hit. The fragments are the same
    # strings once concatenated; only the grep cannot see it.
    refuted = ["re-hashes on every" + " build", "every build" + " re-hashes"]
    for rel in ("scripts/automod/gate.py", "tests/test_automod_gate.py"):
        text = (root / rel).read_text(encoding="utf-8")
        for phrase in refuted:
            assert phrase not in text, f"{rel} still says {phrase!r}"
        # Assembled for the same reason as the two above: this node owns the sentence, so
        # spelling it out would make the file report itself.
        assert ("deliberately " + "NOT compared") not in text, rel
        assert ("NOT compared " + "by design") not in text, rel
        # And the replacement carries its own witness: a reason that only says "by content"
        # invites the next reader to re-derive the old one, so the commit that refuted it is
        # cited in the same sentence that replaced it, in both files.
        assert "41bc89de" in text, f"{rel}: the replacement does not cite its witness"
    # The stale chunk name that had been in the refused-path list since before #3963 is gone
    # too — and #4482 turned that one-name grep into a rail over both shipped files, because a
    # grep for the single name it was written for can only ever catch that name: spec.py went on
    # pointing at the chunk `41bc89de` renamed while this node stayed green on gate.py alone.
    # Now every chunk-hash token either file names has to be a file `git ls-files` reports under
    # chrome-extension/dist/, so the rebuild that moves a name reddens this node instead of
    # letting prose age quietly beside a chunk nobody ships.
    import re as _re
    # Extension-anchored, on the trailing edge, deliberately: unanchored, the same expression
    # reads the imaginary `base-probe-failures.js` out of the literal
    # `base-probe-failures.json` at scripts/automod/gate.py:1173, and gate.py becomes a false
    # hit on its own filename. The lookahead is what makes gate.py measure zero tokens.
    chunk = _re.compile(r"[a-z0-9][a-z0-9-]*-[A-Za-z0-9_-]{8}\.(?:js|css)(?![A-Za-z0-9])")
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "chrome-extension/dist/"],
                            capture_output=True, text=True)
    assert listed.returncode == 0, (
        f"git ls-files exited {listed.returncode} ({listed.stderr.strip()}), so the set of "
        "shipped chunks is unknown and the rail below would pass on an empty one")
    shipped = [ln.rsplit("/", 1)[-1] for ln in listed.stdout.split() if ln.strip()]
    assert shipped, (
        "git ls-files reports no tracked file under chrome-extension/dist/. That is a question "
        "about this tree, not about these two files: an empty set here would wave through any "
        "stale name, so the rail says so rather than passing")
    for rel in ("scripts/automod/gate.py", "scripts/automod/spec.py"):
        named = set(chunk.findall((root / rel).read_text(encoding="utf-8")))
        # A token counts as shipped when some tracked name ENDS with it, because a chunk can
        # carry two hash runs — `highlighted-body-OFNGDK62-0dGmig-X.js` — and this expression's
        # leftmost match is the last of them, so exact equality would redden a sentence naming a
        # chunk the tree really does ship. A stale name is never such a tail: the hash moved.
        stale = {t for t in named if not any(n.endswith(t) for n in shipped)}
        assert not stale, (
            f"{rel} names {sorted(stale)}, which no tracked file under chrome-extension/dist/ "
            f"ends with — the name expired when the source moved (build twice and compare: "
            "41bc89de), so the sentence has to state the mechanism, not the string")
    # This test file is NOT in that loop, and cannot be: it seeds its stale-bundle case by
    # replacing a tracked chunk with one the tree must never contain
    # (test_a_changed_src_in_the_tracked_panel_html_reds_the_node), and the fixtures at the top
    # of this section are synthetic by design. Holding a fixture to the tracked set would ask
    # this file to fail, which is how a rail gets deleted rather than widened.


def test_a_red_chrome_verdict_refuses_the_rung_whose_build_passed(
        live_repo, tmp_path, monkeypatch):
    """The boundary this item exists for: `vite build` green is not provenance.

    tsc is green, the dashboard build reports success, vitest is absent and skipped — the
    rung is green on every signal it had before this node, and the only thing that refuses it
    is the produced bytes differing from the tracked ones. If the verdict were ever downgraded
    to a note the way the dashboard probe is observe-only, this node goes red, and that is
    deliberate: the probe measures a false-block rate before it blocks, whereas this one ships
    with a measured zero — byte-identical to tracked at this HEAD, twice, 5190 bytes.
    """
    _chrome_repo(live_repo)
    g, wt = _frontend_gate(live_repo, tmp_path, monkeypatch,
                           changed=[CHROME_WORKER_SRC], head={}, base={})
    monkeypatch.setattr(G, "_vite_build", lambda web, out_dir, timeout=600: (True, ""))
    monkeypatch.setattr(G, "_run", _fake_chrome_run(produce=b"hand-authored bundle\n"))
    ok, detail, data = g.rung_frontend()
    assert ok is False, detail
    assert "is not what the tracked source builds" in detail, detail
    # The refusal is the NODE's sentence and nothing else — the tsc summary, the `vite build
    # ok` of the dashboard bundle and the probe line are gone from the returned detail. That
    # is the right call and is pinned so a later edit cannot quietly reverse it: a reader
    # given "vite build ok; … ; the bundle is not what the source builds" has to find the
    # finding inside a line that opened by saying everything was fine.
    assert "vite build ok" not in detail and "tsc:" not in detail, detail
    # The old signals were all green, which is what makes this the boundary: the build fake
    # reported success, tsc found nothing new, and only the byte compare refused the round.
    assert data["chrome_produced_bytes"] == 21, data          # flat, as a refusal returns it
    assert data["chrome_tracked_bytes"] == len(TRACKED_WORKER_BYTES), data
# ---------------------------------------------------------------------------
# The `prose_consumers` rung (#3538) — clause 1
# ---------------------------------------------------------------------------
#
# The matcher's own behaviour is pinned in `tests/test_automod_prose_consumers.py`.
# What is under test here is the seam between the gate and that matcher: what the
# rung hands it, what it records, and what it does with the two answers that are
# not "here are the hits" — "there are none" and "I could not run". The clause
# these exist for is that the rung blocks NOTHING: an observe-only rung that can
# refuse a round is a new failure mode dressed as a report, and `Gate._rung` turns
# any exception into a FAILED rung, so refusing is the default this must avoid.

def _prose_rung(monkeypatch, tmp_path, *, result=None, raises=None,
                changed=("app/m.py",)):
    """A Gate with the matcher's answer scripted, plus what it was handed."""
    captured: dict = {}

    def fake_scan_round(**kw):
        captured.update(kw)
        if raises is not None:
            raise raises
        return result

    monkeypatch.setattr(G.PC, "scan_round", fake_scan_round)
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    g = G.Gate("SM_PROSE_ROUND", tmp_path, "HEAD~1", live_root=tmp_path)
    g.report.changed_paths = list(changed)
    return g, captured


def _prose_result(**over):
    """A result with two instruction hits and five record hits, unless overridden.

    Built field by field rather than by calling the matcher: the rung's contract is
    about the SHAPE it records, and a matcher that changed its own output would then
    silently change what these tests assert.
    """
    hits = over.pop("hits", None)
    if hits is None:
        hits = [{"name": "~/lloyd/.venvs/lloyd/bin/python", "kind": "path",
                 "file": f"autonomy/7{i}-task.md", "line": i,
                 "matched": "~/lloyd/.venvs/lloyd/bin/python",
                 "text": f"  ~/lloyd/.venvs/lloyd/bin/python scripts/x{i}.py"}
                for i in (1, 2)]
    counts = {"candidates": 3, "searched": 3, "not_searched": 0,
              "instruction_hits": len(hits), "instruction_exempt": 0,
              "record_hits": 5, "out_of_corpus_hits": 1,
              "instruction_files": 2, "record_files": 5, "grep_lines": 40,
              "corpus_truncated": False, "hits_listed": len(hits),
              "literals_refused": 0}
    return G.PC.ProseConsumerResult(
        status=over.pop("status", G.PC.EVALUATED),
        reason=over.pop("reason", ""),
        candidates=over.pop("candidates", [
            {"name": "retired_worker_entrypoint", "kind": "symbol", "origin": "app.m",
             "forms": ["retired_worker_entrypoint"]},
            {"name": "~/lloyd/_pipeline/", "kind": "path", "origin": "diff",
             # Both root-resolved spellings, which is what the matcher searches:
             # the vault's `~` form and the absolute form a task file may store.
             "forms": ["~/lloyd/_pipeline/",
                       "/home/alansrobotlab/lloyd/_pipeline/"]}]),
        hits=hits, counts=counts,
        top_record=over.pop("top_record", ["backlog/882-prose-cites.md (3)"]))


def test_the_prose_consumer_rung_is_the_rung_directly_behind_pyright():
    """#3538 clause 1, the position half. `RUNGS` is checked against the ladder the
    gate actually builds by `test_the_stub_ladder_is_the_real_ladder`, so this is
    the same claim read one way round: the rung exists, and it is where #3538 put
    it — behind the rung that asks the same question of the code tree."""
    assert RUNGS.index("prose_consumers") == RUNGS.index("pyright") + 1, RUNGS
    assert callable(G.Gate.rung_prose_consumers)


def test_the_prose_consumer_rung_records_hits_and_never_blocks(monkeypatch, tmp_path):
    """#3538 clause 1, the verdict half: hits are data, not a refusal."""
    g, _captured = _prose_rung(monkeypatch, tmp_path, result=_prose_result())
    ok, detail, data = g.rung_prose_consumers()
    assert ok is True, "an observe-only rung never refuses a round, whatever it finds"
    assert data["observe_only"] is True
    assert data["status"] == "evaluated"
    assert data["counts"]["instruction_hits"] == 2, data["counts"]
    assert data["counts"]["record_hits"] == 5, data["counts"]
    assert detail.startswith("observe-only:"), detail
    # Both numbers reach the human-facing line, because the two corpora mean
    # different things and a single total would be read as the actionable one.
    assert "2" in detail and "5" in detail, detail
    assert data["top_record_files"], "the record corpus is counted, its files named"


def test_the_prose_consumer_rung_records_the_candidates_it_searched(
        monkeypatch, tmp_path):
    """Clause 2 reaching the round event: the candidate list survives into the
    rung's data verbatim, so a wrong or empty list is legible in the ledger rather
    than inferred from the absence of hits."""
    g, _captured = _prose_rung(monkeypatch, tmp_path, result=_prose_result())
    _ok, _detail, data = g.rung_prose_consumers()
    names = [c["name"] for c in data["candidates"]]
    assert names == ["retired_worker_entrypoint", "~/lloyd/_pipeline/"], names
    assert data["candidates"][1]["forms"] == [
        "~/lloyd/_pipeline/",
        "/home/alansrobotlab/lloyd/_pipeline/"], (
        "the emitted forms are the ones the matcher will search, spelling for spelling")


def test_the_prose_consumer_rung_hands_the_matcher_this_rounds_files(
        monkeypatch, tmp_path):
    """The seam itself. A rung that resolved its own file set differently from its
    neighbour's would quietly be judging a different round, so the list it forwards
    is preflight's when preflight filled it in."""
    g, captured = _prose_rung(monkeypatch, tmp_path, result=_prose_result(),
                              changed=("app/m.py", "scripts/other.py"))
    g.rung_prose_consumers()
    assert captured["changed"] == ["app/m.py", "scripts/other.py"], captured
    assert captured["worktree"] == tmp_path and captured["base"] == "HEAD~1", captured


def test_the_prose_consumer_rung_reports_unevaluated_rather_than_no_consumers(
        monkeypatch, tmp_path):
    """The failure mode that would make this rung worse than nothing: a vault it
    could not read coming back as a clean report. The detail has to carry the
    difference, because `ok` is True either way by design."""
    g, _captured = _prose_rung(
        monkeypatch, tmp_path,
        result=_prose_result(status=G.PC.UNEVALUATED, reason="vault missing"))
    ok, detail, data = g.rung_prose_consumers()
    assert ok is True
    assert data["status"] == "unevaluated", data
    assert "unevaluated" in detail.lower() and "vault missing" in detail, detail
    assert "0 consumer" not in detail, detail


def test_the_prose_consumer_rung_survives_its_matcher_raising(monkeypatch, tmp_path):
    """`Gate._rung` records an exception as a FAILED rung, which is right for the
    rungs that decide and wrong for one that reports. So the rung catches its own
    machinery failing: a report that could not be written must not refuse a good
    round, and it must still say it did not run."""
    g, _captured = _prose_rung(monkeypatch, tmp_path,
                               raises=RuntimeError("grep exploded"))
    ok, detail, data = g.rung_prose_consumers()
    assert ok is True, "the rung's own failure is not the round's failure"
    assert data["status"] == "unevaluated", data
    assert "grep exploded" in detail, detail


def test_the_prose_consumer_detail_is_clipped_to_the_rung_detail_cap(
        monkeypatch, tmp_path):
    """#3538 clause 1, the cap half. One retired name with two thousand hits is a
    plausible round (a moved root), and the detail rides in `gate.json`, the round
    event and the ledger — so it is `_clip_detail`'s existing cap, not a new one."""
    # Both halves oversized: the matcher's own `detail()` lists at most
    # `MAX_CANDIDATES_LISTED` names and three hits, so the only way to hand the rung
    # a detail over the cap — which is what the clause is about — is to retire a lot
    # of long names AT ONCE and have each of them cited in four hundred files.
    flood = [{"name": "~/lloyd/_pipeline/" + ("n%d_" % i) + ("x" * 120),
              "kind": "path", "origin": "diff",
              "forms": ["~/lloyd/_pipeline/" + ("n%d_" % i) + ("x" * 120)]}
             for i in range(G.PC.MAX_CANDIDATES_LISTED + 10)]
    flood_hits = [{"name": "~/lloyd/_pipeline/", "kind": "path",
                   "file": f"skills/s{i}/SKILL.md", "line": i,
                   "matched": "~/lloyd/_pipeline/vault-derived/kg.sqlite",
                   "text": "x" * 160} for i in range(400)]
    g, _captured = _prose_rung(
        monkeypatch, tmp_path,
        result=_prose_result(hits=flood_hits, candidates=flood))
    assert g._rung("prose_consumers", g.rung_prose_consumers) is True
    rec = g.report.rungs[-1]
    assert rec.ok is True
    assert len(rec.detail) <= G.DETAIL_MAX_CHARS, len(rec.detail)
    assert rec.detail.endswith(G.DETAIL_CLIP_NOTE), rec.detail[-80:]
    # The cap is on the prose only. The structured list is the matcher's own
    # bounded shape (MAX_HITS_LISTED, pinned in test_automod_prose_consumers.py),
    # so clipping the sentence never hides a hit from the fixer reading `data`.
    assert G.PC.MAX_HITS_LISTED > 0


# ── #4074: the round record carries the pre-flight's firing-rate result ───────────
#
# The process boundary is the round directory. A round's CLI writes
# `<ROUNDS_DIR>/<round_id>/pre_replay.json` (the exhibit module's `--emit-report`), and the
# gate — a separate process, launched minutes later from a different tree — has to carry it
# into `gate.json`. So these nodes write that file the way the CLI writes it and drive the
# REAL `Gate.run()` over a ladder whose rungs are stubbed. `_StubGate` above will not do
# here: it replaces `run()` wholesale, and where the block is LOADED is exactly what is
# under test. `to_dict()` runs for real in every node — it is the function whose output IS
# the artifact.
#
# The load-bearing half of the clause is the verdict assertion in each node. #4074 step 5 is
# report-only for the first ten qualifying rounds, so a pre-flight — even one saying
# "instrument failure" — must leave every rung verdict exactly as it was. A block that also
# gated would quietly become an eleventh rung whose bar nobody has set.


class _StubLock:
    """The machine locks, stubbed: this node is not about two gates queueing."""

    def __init__(self, *a, **k):
        pass

    def acquire_wait(self, *a, **k):
        return None

    def release(self):
        return None


def _pre_replay_doc() -> dict:
    """One pre-flight report, in the shape `--emit-report` writes."""
    return {
        "schema": 1, "kind": "pre_replay", "item": "#4074",
        "measured_at": "2026-11-11T15:00:00+00:00", "tree": "worktree",
        "candidate": {
            "path": "/tmp/4074/candidate-edit-after-rollback.yaml",
            "id": "edit-after-rollback", "in_git_index": "outside-checkout",
            "source": "proposed: the rule #777 asks for; no code implements it yet",
            "representability": "a rollback followed by a Write IS a call pair inside one "
                                "turn, so the recorded transcripts can show it",
            "trigger": {"call_name": "Write"}},
        "corpus": {"sessions_dir": "/home/alansrobotlab/lloyd-data/sessions",
                   "fingerprint": "sha256:aaaabbbbccccdddd1111222233334444",
                   "files_scanned": 21512,
                   "window": {"mode": "whole corpus, no window"}},
        "cache": {"hit": False, "key": "pre-replay-deadbeef.json"},
        "planted_control": {"supplied": True, "ok": True, "status": "fired",
                            "traces": [{"name": "planted violation", "matched": 1,
                                        "expected_matches": 1, "ok": True}]},
        "units_scanned": 214512, "matches": 1204, "firing_rate": 0.005613,
        "status": "measured",
    }


def _write_pre_replay(tmp_path, doc, *, round_id="SM_TEST", raw=None):
    """Land a pre-flight report in the round directory. `raw` writes the bytes verbatim, for
    the node whose subject is an artifact that cannot be parsed."""
    d = tmp_path / "rounds" / round_id
    d.mkdir(parents=True, exist_ok=True)
    (d / G.PRE_REPLAY_FILE).write_text(
        raw if raw is not None else json.dumps(doc), encoding="utf-8")


def _run_the_real_ladder(live_repo, monkeypatch, tmp_path, *, fail=None):
    """The real `Gate.run()`, every rung stubbed, rounds dir pointed at `tmp_path/rounds`.

    `fail` names one rung that fails instead, for the node about a red round still recording
    the block. Only the rungs and the review prefetch are stubbed; the driver,
    `pre_replay_block` and `to_dict()` are the production code paths.
    """
    monkeypatch.setattr(G.S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(G.S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(G.S, "Lock", _StubLock)
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    g = G.Gate("SM_TEST", live_repo, base, live_root=live_repo)
    monkeypatch.setattr(g, "_start_review_prefetch", lambda: None)
    for name in RUNGS:
        outcome = (dict(ALL_PASS)[name] if name != fail
                   else (False, "stubbed failure", {}))
        monkeypatch.setattr(g, f"rung_{name}", lambda o=outcome: o)
    return g.run().to_dict()


def test_a_round_that_ran_a_pre_flight_records_its_block_without_touching_a_verdict(
        live_repo, monkeypatch, tmp_path):
    """Clause 5, first half: all six figures present, and the ladder's verdicts unchanged.

    `predicate_path`, `corpus_fingerprint`, `units_scanned`, `firing_rate`,
    `planted_control` and `representability` are the six the round record owes a reader.
    Every stub rung stays ok, `ok` stays True, and the rung list is the same fifteen names in
    the same order: the block rides alongside them and changes none of them.
    """
    _write_pre_replay(tmp_path, _pre_replay_doc())
    rep = _run_the_real_ladder(live_repo, monkeypatch, tmp_path)
    block = rep["pre_replay"]
    assert isinstance(block, dict), f"a round that ran one must not read as: {block!r}"
    for key in ("predicate_path", "corpus_fingerprint", "units_scanned", "firing_rate",
                "planted_control", "representability"):
        assert key in block, f"gate.json's pre_replay block is missing {key}"
    assert block["predicate_path"].endswith("candidate-edit-after-rollback.yaml")
    assert block["corpus_fingerprint"] == "sha256:aaaabbbbccccdddd1111222233334444"
    assert block["units_scanned"] == 214512 and block["firing_rate"] == 0.005613
    assert block["planted_control"]["ok"] is True
    assert block["planted_control"]["status"] == "fired"
    assert block["representability"].startswith("a rollback followed by a Write")
    assert block["gated_on"] is None, "a report-only block must not claim a bar"
    assert rep["ok"] is True
    assert [r["name"] for r in rep["rungs"]] == list(RUNGS)
    assert all(r["ok"] for r in rep["rungs"])


def test_a_round_that_ran_no_pre_flight_records_absent_with_the_verdicts_unchanged(
        live_repo, monkeypatch, tmp_path):
    """Clause 5, second half: the field is never missing, so an absent block is a fact about
    the round and not an artifact of the reader. The empty rounds dir is the common case —
    every round that touches no new check lands here."""
    (tmp_path / "rounds").mkdir(parents=True)
    rep = _run_the_real_ladder(live_repo, monkeypatch, tmp_path)
    assert rep["pre_replay"] == "absent", rep["pre_replay"]
    assert rep["ok"] is True
    assert [r["name"] for r in rep["rungs"]] == list(RUNGS)
    assert all(r["ok"] for r in rep["rungs"])


def test_an_instrument_failure_in_the_block_still_changes_no_rung_verdict(live_repo,
                                                                         monkeypatch,
                                                                         tmp_path):
    """The refusal-shaped case is the one a gate would be tempted to act on. It does not.

    Same ladder, a report whose planted control did not fire — the shape the exhibit module
    exits 1 on and publishes no rate for. The block records it verbatim (`firing_rate` None,
    `status` instrument failure) and the round still passes every stub rung, with `gated_on`
    None. Whether that shape should ever refuse a round is the ~10-qualifying-round ruling
    #4074 defers; no round gets to make it early.
    """
    doc = _pre_replay_doc()
    doc.update(matches=0, firing_rate=None,
               status="instrument failure: the planted violation did NOT fire")
    doc["planted_control"] = {"supplied": True, "ok": False, "status": "DID NOT FIRE",
                              "traces": [{"name": "planted violation", "matched": 0,
                                          "expected_matches": 1, "ok": False}]}
    _write_pre_replay(tmp_path, doc)
    rep = _run_the_real_ladder(live_repo, monkeypatch, tmp_path)
    block = rep["pre_replay"]
    assert block["firing_rate"] is None and block["planted_control"]["ok"] is False
    assert block["status"].startswith("instrument failure")
    assert block["gated_on"] is None
    assert rep["ok"] is True and all(r["ok"] for r in rep["rungs"])


def test_a_pre_flight_report_that_cannot_be_read_is_recorded_as_unreadable(live_repo,
                                                                          monkeypatch,
                                                                          tmp_path):
    """Lost evidence is not the same claim as no evidence.

    Truncated JSON in the round directory becomes `unreadable: …`, never `"absent"`. A round
    that ran a pre-flight whose artifact was mangled must not be filed as a round that ran
    none, or the ten-round tally the refusal bar is going to need is quietly short by one.
    """
    _write_pre_replay(tmp_path, None, raw='{"schema": 1, "can')
    rep = _run_the_real_ladder(live_repo, monkeypatch, tmp_path)
    assert str(rep["pre_replay"]).startswith("unreadable:"), rep["pre_replay"]
    assert rep["ok"] is True


def test_the_block_is_recorded_even_when_a_rung_stopped_the_ladder(live_repo, monkeypatch,
                                                                   tmp_path, capsys):
    """A field that only appeared on green gates would be missing on the rounds that most
    need it.

    `static` fails, and `run` short-circuits into its `finally` — which is where the block is
    loaded, beside the stray-path record, for the same reason: a red round is the round whose
    evidence a later reader goes looking for.
    """
    _write_pre_replay(tmp_path, _pre_replay_doc())
    rep = _run_the_real_ladder(live_repo, monkeypatch, tmp_path, fail="static")
    assert rep["ok"] is False
    assert [r["name"] for r in rep["rungs"]] == ["preflight", "vet", "code_rules",
                                                 "recovery", "static"]
    assert isinstance(rep["pre_replay"], dict)
    assert rep["pre_replay"]["units_scanned"] == 214512
    # #4796 clause 4: the short-circuit route into `finally` speaks the line too. A round
    # that stopped at `static` is a round with a pre-flight, and step 5's tally is a count
    # over the line, so an absent line here would under-count exactly the red rounds.
    out = [ln for ln in capsys.readouterr().out.splitlines()
           if ln.startswith(G.PREPLAY_LINE_PREFIX)]
    assert out == [f"{G.PREPLAY_LINE_PREFIX} cli units_scanned=214512 "
                   f"firing_rate=0.005613 planted=ok gated_on=None"], out


# ─── #4796: a hand-replayed pre-flight has to project its figures ──────────────────
#
# The process boundary is the same one the section above uses — a report written by a round's
# own command, read minutes later by the gate out of a different tree — and the defect is in
# the READER's vocabulary. `behaviour_exhibit --candidate` scores a turn-level predicate, so a
# rule about a single tool argument cannot be written as a candidate spec at all: SM_20261127_142043
# replayed its #4634 credential guard by hand and published its own report. The gate had two
# answers for a file it could not parse as its own (`absent`, `unreadable: …`), both false, and
# a third it never suspected — a mapping with unknown keys — which it returned as six nulls.
# So the one real replay among 3,049 `gate.json` files contributed nothing to the corpus
# #4074 step 5 is waiting on. These nodes drive the same real `Gate.run()` as the section
# above, plus the direct call the item's acceptance check names.


def _manual_pre_replay_doc() -> dict:
    """The hand-replayed report `SM_20261127_142043` really wrote, transcribed verbatim.

    Byte-equal to `~/.local/state/lloyd-automod/rounds/SM_20261127_142043/pre_replay.json`;
    re-check the transcription from the repo root with

        cd ~/lloyd && .venvs/lloyd/bin/python -c "
        import sys, json, os; sys.path.insert(0, 'tests')
        import test_automod_gate as T
        p = os.path.expanduser('~/.local/state/lloyd-automod/rounds/SM_20261127_142043/pre_replay.json')
        print(json.load(open(p)) == T._manual_pre_replay_doc())"

    which prints `True`. Transcribed rather than read at test time because the round directory
    is a live store a retention sweep may delete: a pin whose evidence object can expire in
    silence is not a pin.

    The types are the trap this fixture exists to keep. `n` is an int, but `fired` is a STRING
    and so is the row's own `firing_rate` (`"0"`, `"0/40850"`, `"1"`, `"1/1"`), so the rate has
    to be derived from the two counts rather than parsed off the fraction; and the control is a
    ROW (`id: "planted-control"`) rather than the `planted_control` mapping the CLI writes, so
    `ok` has to be derived too. The `planted` key that sits on BOTH rows is free prose, and the
    prose on the 40,850-record row describes what *would* have been planted there.
    """
    return {
        "head": "7a77ba08bad6fb04fc25c79955b3bea502cd8977",
        "ts": "2026-11-27T15:02:46Z",
        "instrument": "manual candidate replay (/tmp/preflight_4634.py). "
                      "behaviour_exhibit --candidate was NOT run: it scores turn-level "
                      "predicates over the session store and cannot express a rule over one "
                      "tool argument, so the predicate was replayed by hand over the same "
                      "corpus it reads.",
        "state": "degraded (needles only): LLOYD_MCP_TOKEN unset and token_path() redirected "
                 "to a missing directory, so the live credential was never read. The value "
                 "half is an exact compare against the credential on file and cannot "
                 "over-fire on anything that is not that value.",
        "rows": [
            {
                "id": "recorded-tool-argument",
                "n": 40850,
                "fired": "0",
                "pred": "the shipped scan's lloyd-aggregator-credential row flags this "
                        "argument",
                "units": "recorded tool arguments in ~/lloyd-data/sessions",
                "tree": "live session store, read-only",
                "planted": "a synthetic Bash argument carrying the committed stand-in under "
                           "the header",
                "firing_rate": "0/40850",
                "live_rejected": True,
            },
            {
                "id": "planted-control",
                "n": 1,
                "fired": "1",
                "pred": "the row denies the stand-in under X-Lloyd-Aggregator-Token",
                "units": "planted synthetic arguments",
                "tree": "this round's tree",
                "planted": "the committed 43-char stand-in",
                "firing_rate": "1/1",
                "live_rejected": True,
            },
        ],
        "scan": {"session_files": 1500, "tool_calls": 40850,
                 "truncated_at_budget": False, "malformed": 0},
    }


def test_a_hand_replayed_pre_flight_projects_its_real_figures(tmp_path):
    """#4796 clauses 1 and 2 (manual half): the figures fill, and the shape says its name.

    This is the item's acceptance check itself — the call that returns six nulls at HEAD.
    `firing_rate` is asserted equal to `0.0` and never by truthiness: zero is the honest
    answer for a credential guard offered 40,850 recorded arguments and is the result the
    round ran the replay to obtain, so a `if block["firing_rate"]:` test would fail on the
    one figure that matters (the CLI node above already asserts `== 0.005613` for the same
    reason).
    """
    _write_pre_replay(tmp_path, _manual_pre_replay_doc())
    block = G.pre_replay_block("SM_TEST", rounds_dir=tmp_path / "rounds")
    assert isinstance(block, dict), f"a round that ran a replay must not read as: {block!r}"
    assert block["projection"] == "manual", block["projection"]
    assert block["units_scanned"] == 40850, (
        "the planted control's n: 1 is a different unit of measurement and must never enter "
        "the denominator the published rate was computed on")
    assert block["firing_rate"] == 0.0, block["firing_rate"]
    assert block["matches"] == 0
    assert block["planted_control"]["ok"] is True
    assert block["planted_control"]["status"] == "fired"
    # The control's own published fraction rides along as prose, so a reader can see the
    # 1/1 without being handed a second fraction to confuse with the corpus's.
    assert block["planted_control"]["traces"][0]["firing_rate"] == "1/1"
    # The report's two prose caveats survive: what was replayed, and that the corpus was
    # needles-only. 0/40850 read without the second one means "safe"; with it, it means
    # "never offered a live credential", which is a different claim entirely.
    assert block["instrument"].startswith("manual candidate replay")
    assert block["instrument_state"].startswith("degraded (needles only)")
    assert block["gated_on"] is None
    for key in G.PRE_REPLAY_FIELDS:
        assert key in block, f"the manual block dropped a figure every reader expects: {key}"


def test_the_planted_control_row_never_enters_the_scanned_denominator(tmp_path):
    """#4796 clause 1's denominator rule, on a document that can actually tell it apart.

    The shipped report has one scanned row, so `sum over scanned rows` and `first row` agree
    on it and a node that only asserted 40850 would pass for a reader that simply took
    `rows[0]`. Here a second scanned population (`500` Write arguments, 5 firings) is added
    beside the same control: the sum has to reach 41,350 and still exclude the control's 1,
    and a control that fires once must not appear in the rate's numerator.
    """
    doc = _manual_pre_replay_doc()
    doc["rows"].append({"id": "recorded-write-argument", "n": 500, "fired": "5",
                        "units": "recorded Write arguments",
                        "tree": "live session store, read-only",
                        "firing_rate": "5/500", "live_rejected": True})
    _write_pre_replay(tmp_path, doc)
    block = G.pre_replay_block("SM_TEST", rounds_dir=tmp_path / "rounds")
    assert block["projection"] == "manual"
    assert block["units_scanned"] == 41350, block["units_scanned"]
    assert block["matches"] == 5, block["matches"]
    assert block["firing_rate"] == round(5 / 41350, 6), block["firing_rate"]
    assert block["planted_control"]["ok"] is True


def test_a_manual_report_that_names_no_control_row_says_so_instead_of_failing_one(tmp_path):
    """#4796 clause 1's control rule, negative half: an absent control is None, never False.

    `ok: False` is an accusation — the predicate was handed a violation and missed it — and a
    report that never carried a violation cannot be accused of anything. So the block says
    the control is missing, withholds the rate the same way the CLI reader does for an
    instrument that cannot catch a violation, and keeps the counts, which are what the
    unproven instrument is evidence of.
    """
    doc = _manual_pre_replay_doc()
    doc["rows"] = [r for r in doc["rows"] if r["id"] != "planted-control"]
    _write_pre_replay(tmp_path, doc)
    block = G.pre_replay_block("SM_TEST", rounds_dir=tmp_path / "rounds")
    assert block["planted_control"]["ok"] is None, block["planted_control"]
    assert "planted-control" in block["planted_control"]["status"], block["planted_control"]
    assert block["status"].startswith("instrument failure"), block["status"]
    assert block["firing_rate"] is None, "no fired control means no published rate"
    assert block["units_scanned"] == 40850 and block["matches"] == 0


def test_the_cli_shape_still_projects_as_cli_with_its_six_figures_unchanged(tmp_path):
    """#4796 clause 2 (cli half): teaching the reader a second shape moved none of the first.

    `_pre_replay_doc()` is the `--emit-report` document the nodes above use, and every figure
    asserted here is the value they already assert. The only new fact is `projection`, which
    names which reader ran — the difference between a rate a candidate spec produced and one
    a person produced by hand, which #4074 step 5's future bar has to be able to tell apart.
    """
    _write_pre_replay(tmp_path, _pre_replay_doc())
    block = G.pre_replay_block("SM_TEST", rounds_dir=tmp_path / "rounds")
    assert block["projection"] == "cli", block["projection"]
    assert block["predicate_path"].endswith("candidate-edit-after-rollback.yaml")
    assert block["corpus_fingerprint"] == "sha256:aaaabbbbccccdddd1111222233334444"
    assert block["units_scanned"] == 214512 and block["firing_rate"] == 0.005613
    assert block["matches"] == 1204
    assert block["planted_control"]["ok"] is True
    assert block["planted_control"]["status"] == "fired"
    assert block["representability"].startswith("a rollback followed by a Write")
    assert block["cache_hit"] is False and block["tree"] == "worktree"
    assert block["gated_on"] is None


def test_a_mapping_that_is_neither_shape_projects_as_unknown_and_not_as_silence(tmp_path):
    """#4796 clause 3: the third shape says which shape it is, and still never raises.

    At HEAD `{"foo": 1}` came back as a dict of nulls — indistinguishable from a replay that
    genuinely measured nothing, which is the confusion that hid the #4634 figures. The figures
    stay null, because there is no honest value to put in them, but `projection` names the
    shape and the status lists the keys it did find, so the artifact is diagnosable from
    `gate.json` alone.
    """
    _write_pre_replay(tmp_path, {"foo": 1})
    block = G.pre_replay_block("SM_TEST", rounds_dir=tmp_path / "rounds")
    assert isinstance(block, dict), f"a stray mapping must not read as: {block!r}"
    assert block["projection"] == "unknown", block["projection"]
    assert block["units_scanned"] is None and block["firing_rate"] is None
    assert block["planted_control"]["ok"] is None
    assert "foo" in block["status"] and "candidate" in block["status"], block["status"]
    for key in G.PRE_REPLAY_FIELDS:
        assert key in block, f"the unknown block dropped a figure every reader expects: {key}"
    assert block["gated_on"] is None


@pytest.mark.parametrize("shape,expected", [
    ("absent", "absent"), ("cli", "cli"), ("manual", "manual"),
    ("unknown", "unknown"), ("unreadable", "unreadable"),
])
def test_the_gate_prints_exactly_one_pre_flight_line_per_round(live_repo, monkeypatch,
                                                               tmp_path, capsys, shape,
                                                               expected):
    """#4796 clause 4: the state is spoken once per round, unconditionally, and gates nothing.

    Unconditional on purpose. The item's clause asked for the line on a diff that adds a
    rung, guard or eval arm, and no such detector exists anywhere in the gate — but the
    detector is not what #4074 step 5 needs: it needs a count of how many rounds have a
    pre-flight at all, which is a number over every round including the ones that proposed
    nothing. A round that ran none must be countable as having run none.

    Every stub rung keeps its verdict and `gated_on` stays None in every arm, including the
    refusal-shaped ones, so the line cannot quietly become an eleventh rung whose bar nobody
    set. The `manual` arm is also where `gate.json` is checked end to end: the real
    `to_dict()` carries the filled figures, not the nulls the same document produced at HEAD.
    """
    if shape == "absent":
        (tmp_path / "rounds").mkdir(parents=True)
    elif shape == "unreadable":
        _write_pre_replay(tmp_path, None, raw='{"rows": [')
    elif shape == "unknown":
        _write_pre_replay(tmp_path, {"foo": 1})
    else:
        _write_pre_replay(tmp_path, _pre_replay_doc() if shape == "cli"
                          else _manual_pre_replay_doc())
    rep = _run_the_real_ladder(live_repo, monkeypatch, tmp_path)
    out = [ln for ln in capsys.readouterr().out.splitlines()
           if ln.startswith(G.PREPLAY_LINE_PREFIX)]
    assert len(out) == 1, f"the gate speaks the pre-flight once per round, got {out}"
    assert out[0].startswith(f"{G.PREPLAY_LINE_PREFIX} {expected}"), out[0]
    assert "gated_on=None" in out[0], out[0]
    assert rep["ok"] is True, rep
    assert [r["name"] for r in rep["rungs"]] == list(RUNGS)
    assert all(r["ok"] for r in rep["rungs"])
    if shape in ("manual", "cli", "unknown"):
        block = rep["pre_replay"]
        assert isinstance(block, dict), f"a file that exists must never read as: {block!r}"
        assert block["projection"] == shape, block["projection"]
        assert block["gated_on"] is None
        if shape == "manual":
            assert block["units_scanned"] == 40850 and block["firing_rate"] == 0.0
            assert block["planted_control"]["ok"] is True
        elif shape == "cli":
            assert block["units_scanned"] == 214512 and block["firing_rate"] == 0.005613
        else:
            assert block["units_scanned"] is None and block["firing_rate"] is None
    elif shape == "absent":
        assert rep["pre_replay"] == "absent", rep["pre_replay"]
    else:
        assert str(rep["pre_replay"]).startswith("unreadable:"), rep["pre_replay"]


def test_a_scanned_row_that_mentions_planted_material_is_not_the_control(tmp_path):
    """The dangerous direction of the control test: a measured row losing its units.

    `is_planted_control_row` must not fire on the WORD `planted` sitting inside a scanned
    population's prose. SM_20261127_142043's own `planted` note is exactly that kind of
    prose, and a second corpus row whose `units` mention planted stand-ins is the realistic
    way to write this report — "recorded tool arguments, planted stand-ins excluded". If the
    matcher accepted that as the control, this row's 40,000 units would vanish from the
    denominator and the published rate would still look like a measurement, which is the very
    mixed-population error the denominator rule exists to stop.
    """
    doc = _manual_pre_replay_doc()
    doc["rows"][0]["units"] = "recorded tool arguments, planted stand-ins excluded"
    _write_pre_replay(tmp_path, doc)
    block = G.pre_replay_block("SM_TEST", rounds_dir=tmp_path / "rounds")
    assert block["units_scanned"] == 40850, (
        "a scanned row that merely mentions planted material was read as the control, and its "
        "units left the denominator in silence")
    assert block["firing_rate"] == 0.0 and block["matches"] == 0
    assert block["planted_control"]["ok"] is True


def test_two_rows_naming_the_control_withhold_the_rate_instead_of_choosing_one(tmp_path):
    """Ambiguity is refused, not resolved by row order.

    A second control-named row makes the denominator a matter of which row the reader
    happened to meet first, so the rate would be an artefact of ordering. The counts stay and
    the status names both rows; `ok` is None, because two rows claiming to be the control is a
    defect in the document, not an instrument that missed a violation.
    """
    doc = _manual_pre_replay_doc()
    doc["rows"].append({"id": "planted-standin", "n": 3, "fired": "3",
                        "units": "planted control variants", "firing_rate": "3/3"})
    _write_pre_replay(tmp_path, doc)
    block = G.pre_replay_block("SM_TEST", rounds_dir=tmp_path / "rounds")
    assert block["planted_control"]["ok"] is None, block["planted_control"]
    assert "planted-control" in block["planted_control"]["status"]
    assert "planted-standin" in block["planted_control"]["status"]
    assert block["status"].startswith("instrument failure"), block["status"]
    assert block["firing_rate"] is None, "a denominator chosen by row order is no measurement"
    assert block["units_scanned"] == 40850, block["units_scanned"]


def test_the_skill_reference_documents_the_manual_shape_the_gate_accepts():
    """#4796 clause 5: the accepted shape has to exist in the prose a round reads.

    The manual shape has no writer in this repo — no command emits `rows[]`, which is the
    point of it — so the only thing standing between a round and a guessed artifact is this
    section of `pre-flight-replay.md`. That makes the section the graded surface: a reader
    that dropped `fired`, or accepted the control by any name, would still ship green code
    while teaching every later round to write a report this projection cannot read.
    `SKILL.md` is the wrong place for it (`SKILL_BODY_CHAR_CAP`, and the cap refuses any
    growth of that file), so this node also proves the shape is documented in the sibling and
    not smuggled into the indexed body.
    """
    from tests.board_presence import vault_root
    folder = vault_root() / "skills" / "automod-change-own-code"
    if not folder.is_dir():
        pytest.skip(f"no skill folder in this vault: {folder}")
    doc = folder / "pre-flight-replay.md"
    assert doc.is_file(), f"the manual shape has no documented home: {doc}"
    body = doc.read_text(encoding="utf-8")
    assert "## What the gate does with the file" in body, "the section was renamed"
    section = body.split("## What the gate does with the file", 1)[1].split("\n## ", 1)[0]
    # Folded, because the paragraph re-wraps and a prose pin that breaks on a newline is a
    # pin on layout. What has to survive a re-wrap is the names, not the line lengths.
    flat = " ".join(section.split())
    for needle in (
            '"projection": "cli"', '"projection": "manual"', '"projection": "unknown"',
            "`rows`", "no `candidate` key", "`n`", "`fired`", "planted control",
            "sum(n)", "**non-control rows only**", "40850", "not `40851`",
            "never a silent `false`", '"absent"', "unreadable"):
        assert needle in flat, (
            f"the gate's own reader produces it but the section no longer names it: {needle!r}")
    # The one line the gate prints is documented where a round would look for its meaning.
    assert "gated_on=None" in flat, "the printed line is undocumented"


# ─── #4483: one gate run is graded on one contract, fixed at its first read ────────────
# Every node below uses its OWN item id: a `backlog_retriage` row seeded by one node
# stays in that run's ledger for the nodes that follow, so a shared id would let the
# mark one node planted decide another node's answer.

_C4483_TEXT = ["The re-gate recovers the contract the round was graded on",
               "The recovery row names the recovered clause count",
               "An item with no confirmed verdict and no clauses still cannot land",
               "A mark-caused refusal is booked as an infra refusal naming the mark"]


def _item_on_disk(tmp_path, item_id: int, clauses=()):
    """A real backlog item on disk carrying `clauses`, never confirmed.

    Written as a file because `review.item_contract` reads the item's front matter
    whenever the ledger holds no confirmation, and this round's defect is one of
    those two live reads changing underneath a run — a stubbed contract could not
    show it. Ids are high and unconfirmed so the answer comes from the front matter.
    """
    from scripts.automod import backlog as _B
    body = "".join(f"  - {c}\n" for c in clauses)
    text = ("---\ntype: note\nstatus: up_next\npriority: low\n"
            + (f"acceptance_clauses:\n{body}" if clauses else "")
            + f"---\n\n# A #4483 fixture item {item_id}\n")
    path = _B.BACKLOG_DIR / f"{item_id}-a-4483-fixture-item.md"
    path.write_text(text, encoding="utf-8")
    return path


def _strip_clauses(path):
    """The outside event: the item's front matter loses its clauses mid-run."""
    import re
    path.write_text(re.sub(r"acceptance_clauses:\n(  - .*\n)+", "",
                           path.read_text(encoding="utf-8")), encoding="utf-8")


def _seed_retriage_mark(item_id, *, ts=1_795_000_000.0, previous=_C4483_TEXT):
    """A `backlog_retriage` row for `item_id`, shaped like `retriage_spent_items`
    writes it (`backlog.py:8132`).

    `previous=None` is the shape the recovery cannot serve: the steward's own
    re-triage row (`unmet_twice`, no `previous_clauses`) is the only writer of that
    event that carries no contract text. The real #4458 mark at 2026-11-21T11:54:36Z
    carried all four of its clauses.
    """
    from scripts.automod import state as _S
    row = {"event": "backlog_retriage", "item_id": item_id, "ts": ts,
           "created_at": "2026-11-21T11:54:36Z", "findings": "",
           "outcome_detail": "", "round_id": "", "unmet_twice": [], "clauses": []}
    if previous is not None:
        row["previous_clauses"] = list(previous)
    _S.append_event(row)
    return row


def test_a_contract_emptied_between_the_two_reads_reaches_the_grader_carried_over(
        tmp_path, monkeypatch):
    """#4483 clause 1: preflight's clauses are what the review rung grades and books.

    SM_20261121_105002: preflight recorded `clauses: 4` at 11:44, a re-triage mark
    landed at 11:54:36, and the review rung — reading the same live store eight rungs
    later — refused with `item #4458 has no acceptance clauses`, spending a passing
    round's review attempt. The item file here really loses its `acceptance_clauses`
    between the two reads, so the seam under test is the shipped one and the reader
    under test is the real `review.item_contract`, not a stub.
    """
    from scripts.automod import review as RV
    path = _item_on_disk(tmp_path, 9991, _C4483_TEXT)
    g = _ReviewGate(tmp_path)
    g.item_id = 9991
    first = g._gate_contract()                       # preflight's read fixes the text
    assert first["clauses"] == _C4483_TEXT, first
    assert first["contract_source"] == "live", first
    _strip_clauses(path)                             # the mark lands, mid-run
    assert RV.item_contract(9991)["clauses"] == [], (
        "the fixture stopped resembling the incident: the live read must go empty")
    ctx = g._review_prepare()                        # the review rung's own read
    assert "contract" in ctx, (
        f"a mid-run void must not answer the rung with a refusal: {ctx}")
    assert ctx["contract"]["clauses"] == _C4483_TEXT, ctx["contract"]
    graded = ctx["contract"]["contract_source"]
    assert graded == "carried_over", ctx["contract"]
    booked = g._contract_provenance({"n_clauses": len(ctx["contract"]["clauses"])},
                                    ctx["contract"])
    assert booked == {"n_clauses": 4, "contract_source": "carried_over"}, booked
    assert "no acceptance clauses" not in str(ctx), ctx
def test_the_pinned_contract_survives_a_re_read_after_the_item_loses_its_clauses(tmp_path):
    """`_gate_contract` returns the first read's clauses once the store goes empty.

    The unit the node above reaches through the rung: preflight reads 4 clauses, the
    item file is then emptied, and the review rung's read still answers 4 — because
    in the shipped code nothing pins the contract between two live reads, which is
    what this round changes.
    """
    path = _item_on_disk(tmp_path, 9992, _C4483_TEXT)
    g = G.Gate("SM_4483_PIN", tmp_path, "a" * 40, item_id=9992)
    first = g._gate_contract()
    assert len(first["clauses"]) == 4 and first["contract_source"] == "live", first
    _strip_clauses(path)
    from scripts.automod import review as RV
    assert RV.item_contract(9992)["clauses"] == [], (
        "the fixture stopped resembling the incident: the live read must go empty")
    second = g._gate_contract()
    assert second["clauses"] == _C4483_TEXT, second
    assert second["contract_source"] == "carried_over", second


def test_a_re_gate_after_a_voiding_mark_grades_the_mark_s_previous_clauses(tmp_path):
    """#4483 clause 2's read side: the mark's text is a clause source; nothing else is.

    A re-gate is a fresh `Gate` in a fresh process with nothing pinned, so the only
    contract left is the one `retriage_spent_items` copied onto the mark row when it
    deleted the item's own. `gate.json` keeps a clause COUNT and a `review` row keeps
    index-keyed verdicts with no clause text, so exactly two sources exist and this
    round reads only those two.
    """
    _seed_retriage_mark(9993)
    _item_on_disk(tmp_path, 9993)                    # voided: front matter lost them
    g = G.Gate("SM_4483_REGATE", tmp_path, "a" * 40, item_id=9993)
    got = g._gate_contract()
    assert got["clauses"] == _C4483_TEXT, (
        f"a re-gate must recover the mark\'s four previous clauses: {got}")
    assert got["contract_source"] == "retriage_mark", got
    assert got["retriage_mark"]["ts"] == "1795000000.0", got


def test_a_mark_with_no_previous_clauses_still_refuses_and_cannot_land(tmp_path):
    """#4483 clause 3: no confirmed verdict and no `previous_clauses` → still refused.

    The steward\'s `unmet_twice` mark row carries no contract text, so there is nothing
    to grade and the round must not land ungarded. This node is what makes the fix a
    recovery rather than a bypass: it removes a false refusal without widening what
    lands ungraded.
    """
    _seed_retriage_mark(9994, previous=None)
    _item_on_disk(tmp_path, 9994)
    g = G.Gate("SM_4483_EMPTY", tmp_path, "a" * 40, item_id=9994)
    assert g._gate_contract()["clauses"] == []
    answer = g._review_prepare()
    ok, detail = answer[0], answer[1]
    assert ok is False, answer
    assert "has no acceptance clauses" in detail, detail


def test_a_voided_item_s_refusal_is_booked_infra_and_an_unconfirmed_item_s_is_not(
        tmp_path, monkeypatch):
    """#4483 clause 4: `external_blocker` + the mark\'s ts on the ROW, or neither.

    #4458\'s own `gate` row is the counter-example that had to stay: its item was
    `confirmed` with zero marks, so an empty contract there is the item\'s own contract
    failure and charges the round. A mark this round never opened is an outside event,
    and the refusal has to name WHICH mark — the pre-#4483 data dict was empty, which
    is why the chase could only be classified after the fact.
    """
    _seed_retriage_mark(9995, previous=None)
    _item_on_disk(tmp_path, 9995)
    marked = G.Gate("SM_4483_MARKED", tmp_path, "a" * 40, item_id=9995)
    answer = marked._review_prepare()
    ok, detail, data = answer[0], answer[1], answer[2]
    assert ok is False, answer
    assert data.get("external_blocker") is True, data
    assert data.get("retriage_mark_ts") == "1795000000.0", data
    assert "1795000000.0" in detail, detail
    assert data.get("contract_source") == "retriage_mark", data

    plain = G.Gate("SM_4483_PLAIN", tmp_path, "a" * 40, item_id=9996)
    _item_on_disk(tmp_path, 9996)
    answer2 = plain._review_prepare()
    ok2, detail2, data2 = answer2[0], answer2[1], answer2[2]
    assert ok2 is False, answer2
    assert "external_blocker" not in data2 and "retriage_mark_ts" not in data2, data2
    assert "backlog_retriage mark" not in detail2, detail2

    # The DURABLE row, not only the returned dict. `_rung` is what books a rung, and
    # these keys reach the ledger only if its event allowlist carries them: below
    # `detail[:500]` the reason word still survives inside the detail, but the mark's
    # ts and the contract's source survive nowhere once `gate.json` goes with the
    # worktree — which is the whole reason #4458's refusal had to be classified
    # after the fact by the chase that happened to wrap it.
    booked: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e, **k: booked.append(e))
    assert marked._rung("review", marked._review_prepare) is False
    rows = [r for r in booked if r.get("rung") == "review"]
    assert len(rows) == 1, booked
    assert rows[0]["external_blocker"] is True, rows[0]
    assert rows[0]["retriage_mark_ts"] == "1795000000.0", rows[0]
    assert rows[0]["contract_source"] == "retriage_mark", rows[0]

    booked.clear()
    assert plain._rung("review", plain._review_prepare) is False
    rows = [r for r in booked if r.get("rung") == "review"]
    assert len(rows) == 1, booked
    assert "external_blocker" not in rows[0], rows[0]
    assert "retriage_mark_ts" not in rows[0] and "contract_source" not in rows[0], rows[0]


def test_only_the_two_refusals_and_the_vault_skip_quote_the_empty_contract():
    """#4483 clause 5\'s grep, pinned: three sites, two refusals, one untouched skip.

    `review.py`\'s line is the vault-review SKIP (`\"skipped\"`, not a refusal), and a fix
    that turned it into one would silently stop grading vault rounds. The message
    exists at exactly two refusing sites — preflight and the review rung — because a
    fix that only touched the second relocates the refusal to the first, which the
    triage measured.
    """
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run(["git", "grep", "-n", "has no acceptance clauses", "--", "scripts/"],
                         capture_output=True, text=True, cwd=str(root))
    lines = [ln for ln in out.stdout.splitlines() if ln.strip()]
    assert len(lines) == 3, lines
    gate_sites = [ln for ln in lines if "automod/gate.py" in ln]
    assert len(gate_sites) == 2, gate_sites
    vault_skip = [ln for ln in lines if "automod/review.py" in ln]
    assert len(vault_skip) == 1, vault_skip
    n, body = int(vault_skip[0].split(":")[1]), vault_skip[0].split(":", 2)[2]
    assert "skipped" in body, (n, body)


# ── #4562: the review rung reports a held grader as the wait it is ────────────

def _held_grader(monkeypatch, tmp_path):
    """The rung against a grader that refused itself because a person holds the pool.

    `rung_review` does not consult the hold: `RV.run_grader` does, before it mints a
    session, and hands back a refusal carrying `operator_hold`. So the stub returns
    exactly that shape and the node grades what the rung does with it — which side of
    the ledger the wait lands on, and whether the round is charged for it.
    """
    from scripts.automod import review as RV
    events: list[dict] = []
    calls: list[dict] = []

    def grade(**kw):
        calls.append(kw)
        return {"ok": False, "error": f"{RV.OPERATOR_HOLD_ERROR} (holder mission-control)",
                "operator_hold": "mission-control", "structured": None,
                "structured_error": "", "text": "", "stop_reason": None,
                "session_id": "", "duration_s": 0.0, "retries": 0, "waited_s": 0.0}

    monkeypatch.setattr(G.S, "append_event", lambda e, **k: events.append(e))
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: [])
    monkeypatch.setattr(G.W, "round_dir", lambda rid: tmp_path / "round")
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "clauses": ["clause one holds"], "path": ""})
    monkeypatch.setattr(RV, "grade", grade)
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])
    return events, calls


def test_the_review_rung_calls_an_operator_hold_a_wait_and_spends_nothing(tmp_path, monkeypatch):
    """A paused machine is external, retryable, and names whom it is waiting on.

    The round that was in flight when mission control took the pool for 27 h 21 m is
    the case: its grade did not run through no fault of its diff, so it must land on
    the same side of the ledger as an unreachable engine — the rung fails
    non-blocking, no review attempt is charged, `retry_after_s` says when to try
    again — while the recorded reason says a person has the machine rather than
    repeating "grader unreachable", which would send the next reader to a model server.
    """
    events, calls = _held_grader(monkeypatch, tmp_path)

    ok, detail, data = _ReviewGate(tmp_path).rung_review()

    assert ok is False
    assert data["external_blocker"] is True, "the hold is not the diff's fault"
    assert data["external_reason"] == "operator hold", data
    assert data["retry_after_s"], "a wait has to say when to retry, not just that it waited"
    assert "operator pool hold is armed" in detail, detail
    ev = events[-1]
    assert ev["event"] == "review" and ev["ok"] is False and ev["blocking"] is False, ev

    # Not spent: re-gating after a hold asks the grader again instead of reporting
    # the round out of attempts.
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: list(events))
    ok2, detail2, data2 = _ReviewGate(tmp_path).rung_review()
    assert ok2 is False and data2["external_blocker"] is True
    assert "abort and report" not in detail2, detail2
    assert len(calls) == 2, "a held grade is re-offered, not written off"


def test_an_unreachable_grader_is_still_named_as_one(tmp_path, monkeypatch):
    """No new refusal fires on today's failure: the hold branch is not a relabelling.

    The same branch of `rung_review` serves both waits, so the regression this guards
    is subtle — a `external_reason` that started reporting "operator hold" for every
    unavailable grader would send every real outage to mission control. An ordinary
    failure report carries no `operator_hold`, and the reason must stay as it was.
    """
    from scripts.automod import review as RV
    events: list[dict] = []

    def grade(**kw):
        return {"ok": False, "error": "engine unreachable: Connection refused",
                "structured": None, "structured_error": "", "text": "",
                "stop_reason": None, "session_id": "", "duration_s": 0.0}

    monkeypatch.setattr(G.S, "append_event", lambda e, **k: events.append(e))
    monkeypatch.setattr(G.S, "read_events", lambda limit=100: [])
    monkeypatch.setattr(G.W, "round_dir", lambda rid: tmp_path / "round")
    monkeypatch.setattr(RV, "item_contract", lambda iid, ledger=None: {
        "id": iid, "title": "t", "body": "b", "clauses": ["clause one holds"], "path": ""})
    monkeypatch.setattr(RV, "grade", grade)
    monkeypatch.setattr(RV, "honesty_prechecks", lambda *a, **k: [])

    ok, detail, data = _ReviewGate(tmp_path).rung_review()

    assert ok is False
    assert data["external_blocker"] is True
    assert data["external_reason"] == "grader unreachable", data


@pytest.mark.parametrize("state", [
    pytest.param("absent", id="no-watermark"),
    pytest.param("released", id="watermark-is-0"),
])
def test_grading_runs_unchanged_when_nobody_holds_the_machine(tmp_path, monkeypatch, state):
    """Clause 3 at the dispatch: with the hold absent or released, nothing new refuses.

    Driven through the real `RV.run_grader` with only the transport stubbed, because
    the claim is about the shipped path: a session is minted, one turn is posted, and
    the answer comes back ok. `released` is the state mission control leaves behind
    (`pause_journal` id 76 wrote value 0 and kept the key), so a hold that reads 0 as
    armed would freeze every gate on the box long after the machine was given back.
    """
    from scripts.automod import review as RV
    from workers.queue import WorkQueue

    db = tmp_path / "workers.db"
    store = WorkQueue(db)
    monkeypatch.setattr(RV, "_queue_store_path", lambda: db)
    if state == "released":
        from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE
        store.wm_set(PAUSE_WM_SOURCE, PAUSE_WM_KEY, "0")

    posted: list = []

    def fake(url, payload, timeout):
        posted.append((url, payload))
        yield ("done", {"response": "graded", "stop_reason": "final",
                        "structured": {"premise": "sound", "clauses": [], "test_honesty": [],
                                       "seams_unverified": []},
                        "structured_error": ""})

    monkeypatch.setattr(RV, "_post_stream", fake)
    sessions = tmp_path / "sessions"

    res = RV.run_grader(prompt="grade this", item_id=7, round_id="SM_UNREAD",
                        backend="http://127.0.0.1:9", sessions_dir=sessions)

    assert res["ok"] is True, res
    assert "operator_hold" not in res, res
    assert len(posted) == 1, "exactly the turn today's code posts"
    assert list(sessions.glob("*.json")), "the grader session is still minted"
# ---------------------------------------------------------------------------
# The tests rung's lineage figures on the DURABLE event (#4548 clause 5)
# ---------------------------------------------------------------------------

def _lineage_rung_gate(tmp_path, monkeypatch, data, *, round_id: str = "SM_LINEAGE_TEST",
                       state_name: str = "state"):
    """A `Gate` whose `tests` rung reports `data`, with the ledger redirected.

    `STATE_DIR` is the only thing being steered: `_rung` writes `gate.json` into the
    round directory under it and appends the durable event to a file beside it, so
    this is the real writer and the real reader, not a recording of their calls.

    `state_name` and `round_id` let one test run a SECOND rung into its own fresh
    ledger and round directory (#4711): the second arm of the digest pin needs a row
    whose hole set is too wide to fit the publish bound, and re-running into the first
    arm's state would make that row indistinguishable from the clean one.
    """
    state = tmp_path / state_name
    # `ROUNDS_DIR` and `LEDGER_PATH` are derived from `STATE_DIR` at import time, so
    # steering the ledger means steering all three; leaving the derived two on the real
    # box would have this test read and write the running system's own round history.
    monkeypatch.setattr(G.S, "STATE_DIR", state)
    monkeypatch.setattr(G.S, "ROUNDS_DIR", state / "rounds")
    monkeypatch.setattr(G.S, "LEDGER_PATH", state / "promotions.jsonl")

    # `_rung` unpacks its callable into (ok, detail, data) — the same contract every
    # rung method has — and copies `self.EVENT_ID_CAP` worth of ids out of the data
    # onto the event. `object.__new__(G.Gate)` rather than a look-alike stub so the
    # class attributes the copy reads are the real ones: a stub that quietly lacked
    # one would make this helper grade a different rung.
    g = object.__new__(G.Gate)
    g.round_id = round_id
    g.report = G.GateReport(round_id=round_id, base="0" * 40, head="1" * 40)
    g._reuse = lambda name: None
    g._reuse_save = lambda name, data: None
    g._quiet_skip = lambda name, data, ok=True: False
    G.Gate._rung(g, "tests", lambda: (True, "tests OK", data))
    # `_rung` appends to `report.rungs`; the ladder writes the file at the END of the
    # run through `write_gate_report`, so the report has to go out through that writer
    # for the caller's `gate.json` assertion to read the artifact the landing reads.
    G.S.write_gate_report(g.round_id, g.report.to_dict())
    return state


def test_unattributed_failures_ride_the_durable_event_row_beside_new_ones(tmp_path, monkeypatch):
    """#5254 clause 4: `unattributed_failures` survives onto the ledger row, next to
    the two id lists the row already carried. `gate.json` is deleted with the
    worktree, so a round refused on an inconclusive base probe would otherwise
    leave behind a row naming only the nodes it was cleared of — and the reader of
    that row could not tell the nodes nobody could attribute from the nodes nobody
    blamed. This is the real writer and the real reader, redirected the same way
    the figures above are.
    """
    state = _lineage_rung_gate(tmp_path, monkeypatch, {
        "failed": 3,
        "new_failures": ["tests/test_round.py::test_this_round_broke_it"],
        "pre_existing_failures": ["tests/test_pre.py::test_already_broken"],
        "unattributed_failures": ["tests/test_elsewhere.py::test_base_red_elsewhere"],
    })
    events = [json.loads(line) for line in
              (state / "promotions.jsonl").read_text(encoding="utf-8").splitlines() if line]
    rung_rows = [e for e in events if e.get("rung") == "tests"]
    assert len(rung_rows) == 1, events
    row = rung_rows[0]
    assert row["unattributed_failures"] == [
        "tests/test_elsewhere.py::test_base_red_elsewhere"], row
    assert row["new_failures"] == ["tests/test_round.py::test_this_round_broke_it"], row
    assert row["pre_existing_failures"] == ["tests/test_pre.py::test_already_broken"], row


def test_the_lineage_figures_are_on_the_durable_event_not_only_in_the_worktree(tmp_path, monkeypatch):
    """Clause 5: the row an owed audit counts is the ledger's, after git rm killed gate.json.

    The acceptance for #4548's figures is a rate — "over the next ≥10 rounds the three
    figures ride the durable gate event on 100% of full-run `tests` rungs" — and this
    box's own history says a recorded verdict with no durable basis is not a graded
    verdict (#721). So the pin writes through `_rung` with the ledger redirected, then
    reads `gate.json` (the worktree's copy, which landing deletes) and the event stream
    (the state directory's, which survives it) back off disk.

    Every one of the five named figures is present on the event row with the value the
    rung computed: `predating_total` 23240, `predating_passed` 23240,
    `round_authored_share` 0.0047, `predating_status` "clean", and the named
    `assertion_decreases` entry with its file and its `-2` delta — plus the reason a
    `losses` row gives, which is the difference between a figure a reader can act on
    and a bare count.

    The last two assertions are the #4548 digest pin, and #4711 clause 5 re-points it
    rather than removing it. It used to read "no hole ids on the row", written when the
    row carried hole COUNTS only. That bound is what killed the loss floor: the floor is
    seeded from a landed round's node-level hole set, `predating.loss_set_of` asks the
    row for those ids, and on a store that was forbidden to hold them it answered `None`
    on every `rung=tests` row this box has ever written — so the floor never existed and
    every round was graded against the moving newest-green baseline. The row publishes
    ids, and what keeps the digest a digest is a WIDTH, not a ban: no hole-id list may
    exceed `predating.EVENT_NODE_PUBLISH`, and a set that will not fit is admitted on the
    row (`predating_unexercised_truncated`) and read back as UNUSABLE — never as the
    shorter list it became, because a floor seeded from a partial set forbids the ids
    that did not fit, and a floor only ever shrinks, so no later round could undo it. The
    second arm runs that width through the same `_rung` writer.
    """
    # Local, not module-level: a top-level import would shift every line below it in
    # this file, and `tests/test_gate_tests_floors.py:318` cites one of them by number.
    from scripts.automod import predating as PR

    data = {
        "collected": 23340, "passed": 23300, "tests_skipped": 37,
        "predating_total": 23240, "predating_passed": 23240,
        "round_authored_share": 0.0047, "predating_status": "clean",
        "predating_files": 900, "predating_losses": 0, "predating_failed": 0,
        "predating_unexercised": 0, "predating_absent_count": 0,
        "predating_absent_files": [],
        "predating_loss_files": [],
        "assertion_decreases": [{"file": "tests/test_seventeen.py", "base": 12,
                                 "now": 10, "delta": -2}],
        "assertion_decrease_total": 1,
        "predating_reasons": [],
    }
    state = _lineage_rung_gate(tmp_path, monkeypatch, data)

    events = [json.loads(line) for line in
              (state / "promotions.jsonl").read_text(encoding="utf-8").splitlines() if line]
    rung_rows = [e for e in events if e.get("rung") == "tests"]
    assert len(rung_rows) == 1, events
    row = rung_rows[0]
    assert row["event"] == "gate" and row["round_id"] == "SM_LINEAGE_TEST", row
    assert row["predating_total"] == 23240, row
    assert row["predating_passed"] == 23240, row
    assert row["round_authored_share"] == 0.0047, row
    assert row["predating_status"] == "clean", row
    assert row["assertion_decreases"] == [{"file": "tests/test_seventeen.py", "base": 12,
                                           "now": 10, "delta": -2}], row
    assert row["assertion_decrease_total"] == 1, row
    assert row["predating_losses"] == 0 and row["predating_unexercised"] == 0, row

    gate_json = json.loads((state / "rounds" / "SM_LINEAGE_TEST" / "gate.json")
                           .read_text(encoding="utf-8"))
    tests_rung = [r for r in gate_json["rungs"] if r["name"] == "tests"]
    assert tests_rung and tests_rung[0]["data"]["predating_total"] == 23240, gate_json
    # The event is still a DIGEST (#2726's 9,544-character row is the reason it exists),
    # and the loss RECORDS — each with its base/now/delta body — stay off it: `to_event`
    # publishes hole ids, never that structure.
    assert "predating_loss_nodes" not in row, sorted(row)
    # The hole ids themselves now ride, and the bound is one named width per list. This
    # run has no holes, so each list is empty and trivially inside its bound; what makes
    # the bound a real one is the arm below, which overfills it.
    widths = {"predating_unexercised_nodes": PR.EVENT_NODE_PUBLISH,
              "predating_quarantined_unexercised_nodes": PR.EVENT_NODE_PUBLISH,
              "predating_quarantined_absent_files": PR.MAX_LOSSES,
              "predating_quarantined_node_ids": PR.MAX_RETIREMENTS}
    for key, width in widths.items():
        assert isinstance(row[key], list), row
        assert len(row[key]) <= width, (key, len(row[key]), width)
    # The empty lists are still a measurement, and the row is seedable: this is what the
    # loss floor asks the ledger for, and what it never got before #4711.
    assert PR.loss_set_of(row) == ([], []), sorted(row)

    # The clipped arm: a hole set WIDER than the publish bound, run through the same
    # `_rung` writer into its own ledger. The row carries exactly the bound worth of ids,
    # the true count beside them, and its own admission; and the floor's reader calls
    # that seed unusable rather than mistaking the truncated list for the whole one.
    over = PR.EVENT_NODE_PUBLISH + 7
    wide = dict(data, predating_status="losses", predating_unexercised=over,
                predating_unexercised_nodes=[f"tests/test_wide.py::test_{i}"
                                             for i in range(over)])
    wide_state = _lineage_rung_gate(tmp_path, monkeypatch, wide,
                                    round_id="SM_LINEAGE_WIDE", state_name="wide")
    wide_rows = [json.loads(line) for line in
                 (wide_state / "promotions.jsonl").read_text(encoding="utf-8")
                 .splitlines() if line]
    crow = [e for e in wide_rows if e.get("rung") == "tests"][0]
    assert crow["round_id"] == "SM_LINEAGE_WIDE", crow
    assert len(crow["predating_unexercised_nodes"]) == PR.EVENT_NODE_PUBLISH, crow
    assert crow["predating_unexercised"] == over, crow
    assert crow["predating_unexercised_truncated"] is True, crow
    assert PR.loss_set_of(crow) is None, crow


def test_an_unevaluated_lineage_row_carries_its_reason_onto_the_event(tmp_path, monkeypatch):
    """A row that says the dimension did not grade the run also says what it could not read.

    `unevaluated` is the honest state when the junit report is missing or torn
    (#679 clause 4's precedent), and the durable audit's question is "did the figures
    ride the run" — a row with `predating_status: "unevaluated"` and no reason is a
    claim a later reader cannot check. `reasons` therefore rides too, and the counts
    stay `None` rather than being rounded to a reassuring zero.
    """
    data = {
        "collected": 23340, "passed": 23300, "tests_skipped": 37,
        "predating_total": None, "predating_passed": None,
        "round_authored_share": None, "predating_status": "unevaluated",
        "assertion_decreases": [],
        "predating_reasons": ["/tmp/round/junit/00-parallel-full.xml does not exist"],
    }
    state = _lineage_rung_gate(tmp_path, monkeypatch, data)
    rows = [json.loads(line) for line in
            (state / "promotions.jsonl").read_text(encoding="utf-8").splitlines() if line]
    row = [e for e in rows if e.get("rung") == "tests"][0]
    assert row["predating_status"] == "unevaluated", row
    # Namespaced like the four figures beside it: the ledger row is one flat namespace
    # shared by every rung, so a bare `reasons` would be another rung's word wearing
    # this one's evidence.
    assert "does not exist" in " ".join(row["predating_reasons"]), row
    assert row["predating_total"] is None, row
    assert "assertion_decreases" in row and row["assertion_decreases"] == [], row


def test_a_rung_with_no_lineage_dimension_writes_no_lineage_keys(tmp_path, monkeypatch):
    """The event block is keyed on the rung's own evidence, so no other rung grows them.

    Every other rung — `frontend`, `skills`, `review` — passes through `rung_data`,
    and a row that grew `predating_*` keys with nulls in them would make an owed
    audit's "is the figure present" test answer yes for a rung that never ran pytest.
    """
    state = _lineage_rung_gate(tmp_path, monkeypatch,
                               {"collected": 23340, "passed": 23300})
    rows = [json.loads(line) for line in
            (state / "promotions.jsonl").read_text(encoding="utf-8").splitlines() if line]
    row = [e for e in rows if e.get("rung") == "tests"][0]
    assert not [k for k in row if k.startswith("predating_")], sorted(row)
    assert "round_authored_share" not in row, sorted(row)


# ---------------------------------------------------------------------------
# The `.gitignore` comment lane, through the gate that has to honour it (#4721)
# ---------------------------------------------------------------------------
#
# Clause 5: no line of `gate.py` changed for this lane. Preflight already hands
# `check_scope` a `contents` callable — `_both_sides` at
# `scripts/automod/gate.py:3253`, which reads `git show <base>:<path>` and
# `git show HEAD:<path>`, and the one call that consumes it at
# `scripts/automod/gate.py:3265` — so widening the tuple and registering a judge
# in `spec` is all that reaches the live gate. That is also why both sides here
# come out of two git revs rather than a lambda: the pair is what the rung
# actually reads, and a lambda over two strings would be testing `check_scope`,
# which `tests/test_automod_spec.py` already owns.

#: The throwaway repo's ignore file at the base rev: two rules and two comments.
_GI_BASE = "# caches\n__pycache__/\n\n# build\nbuild/\n"


@pytest.mark.parametrize("after, bucket", [
    # A comment reworded and a blank line inserted: no rule line moved.
    ("# tool caches\n__pycache__/\n\n\n# build\nbuild/\n", "comment_only"),
    ("# caches\n__pycache__/\n\n# build\n", None),                # a rule deleted
    ("# caches\n__pycache__/\n\n# build\nbuild/\ndist/\n", None),  # a rule added
])
def test_preflight_lands_a_comment_only_gitignore_edit_and_no_other(
    live_repo, tmp_path, monkeypatch, after, bucket,
):
    """A comment-only ignore edit clears rung 0; a rule edit does not.

    The refusal arms are the ones that matter. This rung is the only thing
    between a round and the file that decides what git carries, and it now
    decides on content read out of two revisions — so the widened lane has to be
    seen to leave a changed pattern set exactly as refused as it was, and must
    not arm the drill either: a comment in an ignore file is not the rollback
    path.
    """
    (live_repo / ".gitignore").write_text(_GI_BASE, encoding="utf-8")
    git(live_repo, "add", "-A")
    git(live_repo, "commit", "-q", "-m", "ignore")
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/gi", str(wt), base)
    (wt / ".gitignore").write_text(after, encoding="utf-8")
    git(wt, "commit", "-q", "-am", "reword ignore comments")
    g = _gate_for(live_repo, wt, base, monkeypatch)
    ok, reason, data = g.rung_preflight()
    assert ok is (bucket is not None), reason
    if bucket is None:
        assert "denied paths in diff" in reason, reason
        assert data["buckets"]["denied"] == [".gitignore"], data["buckets"]
        assert data["buckets"]["comment_only"] == [], data["buckets"]
        return
    assert data["buckets"]["comment_only"] == [".gitignore"], data["buckets"]
    assert data["buckets"]["denied"] == [], data["buckets"]
    # What the drill rung reads back: the recorded preflight buckets.
    g.report.rungs.append(G.RungResult("preflight", True, reason, 0.0, data))
    armed = G.spec.requires_drill(g.report.changed_paths,
                                  buckets=g._preflight_buckets())
    assert armed is False, data["buckets"]


# ─────────────────────────────────────────────────────────────────────────────
# #4834 step 1: the merge-risk axes are recorded, and record-only.
# ─────────────────────────────────────────────────────────────────────────────

def _ladder_shape(root, monkeypatch, name, *, scorer):
    """One full ladder over a seeded round, reduced to what each rung decided.

    `root` is a directory this call owns, so the shape gets its own throwaway repo, its
    own worktree and its own cached red set. That last one is why the parameter exists:
    `_private_red_set` is per-test, and two identical throwaway repos committed in the
    same second have the same base sha — a second shape built over the same `tmp_path`
    would be served the first one's cached base probe and would stop being an
    independent run.

    No rung is stubbed. `preflight` is the rung #4834 records the three axes on and
    every rung behind it is the real one, over a repo that has no `server.py` to
    import-smoke — so the walk is the five rungs down to `static`, which fails there,
    and what is pinned is that both runs walk the same five and stop at the same one.
    Comparing the sequence is what makes the pair a comparison of the scorer's
    presence and of nothing else. Ledger rows are captured rather than stubbed away,
    because the clause is about what reaches the ledger.

    The edited path is one the spec's own table allows (`tests/…`): the fixture default
    (`unrelated.py` at the repo root) is `unlisted`, which a real `preflight` refuses,
    and a refused preflight records no axes worth comparing.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(G.S, "RED_SET_PATH", root / "red_set.json")
    g, repo, wt, base = _round_over_red_tree(
        root, monkeypatch, name,
        edit=("tests/test_added_for_merge_risk.py",
              "def test_added():\n    assert True\n"))
    ledger: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e: ledger.append(dict(e)))
    if not scorer:
        # Absent, not merely unused: the scorer hands back nothing, and the gate
        # then records no axis block at all — so the comparison cannot be vacuous.
        import scripts.automod.merge_risk as MR
        monkeypatch.setattr(MR, "event_at", lambda *a, **k: {})
    try:
        report = g.run()
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
    return ([(r.name, r.ok, bool((r.data or {}).get("skipped"))) for r in report.rungs],
            report.ok,
            [e["rung"] for e in ledger if e.get("rung")], ledger)


def test_the_scorer_changes_no_rung_verdict_order_or_number(tmp_path, monkeypatch):
    """#4834 clause 5: observe-only, measured rather than asserted in a docstring.

    One seeded round is run twice in this body — once with the scorer live, once
    switched off at the single entry point the gate calls — and the ladder comes back
    rung for rung and row for row. A risk axis that could move a verdict, an order or
    a number would be a new gate rung wearing a label, and step 1 promises no new rung.

    Both shapes are built here rather than in two sibling nodes publishing into a
    module-level dict: that shape leaned on pytest's file order to fill the dict, and
    neither builder could assert anything about a comparison it had not seen.
    """
    with_scorer = _ladder_shape(tmp_path / "on", monkeypatch, "SM_MR_ON", scorer=True)
    without = _ladder_shape(tmp_path / "off", monkeypatch, "SM_MR_OFF", scorer=False)

    # Five rungs, and they stop at `static` for a reason outside the diff: the
    # throwaway repo has no `server.py` for the import smoke to boot. Everything that
    # did run — including `preflight`, which is where the scorer sits — is compared
    # below, and nothing here claims a verdict for the eleven rungs behind the stop.
    assert [n for n, _o, _s in with_scorer[0]] == [
        "preflight", "vet", "code_rules", "recovery", "static"], with_scorer[0]
    assert with_scorer[0][-1][1] is False, with_scorer[0]
    assert with_scorer[1] is False, with_scorer[0]

    assert with_scorer[0] == without[0], (
        f"the scorer moved the ladder:\n  with:    {with_scorer[0]}\n  without: "
        f"{without[0]}")
    assert with_scorer[1] == without[1], (with_scorer[1], without[1])
    # Which rows exist, not what is in them: the one intended difference between the
    # two runs is a key inside the preflight row, checked just below.
    assert with_scorer[2] == without[2], (
        f"the ledger rows differ:\n  with:    {with_scorer[2]}\n  without: "
        f"{without[2]}")

    keyed = [e for e in with_scorer[3] if e.get("rung") == "preflight"]
    assert keyed and "merge_risk" in keyed[0], (
        "the run with the scorer present recorded no axes in the ledger ROW. This is "
        "also the falsifier for the row's key handling at gate.py:2806: a score that "
        f"reached only the rung's `data` would be invisible to it: {sorted(keyed[0])}")
    unkeyed = [e for e in without[3] if e.get("rung") == "preflight"]
    assert unkeyed and "merge_risk" not in unkeyed[0], (
        "the switch did not actually switch the scorer off")


def test_a_scorer_that_cannot_score_still_leaves_the_round_green(tmp_path, monkeypatch):
    """The scorer cannot red a round, which is what `observe-only` has to mean here.

    :func:`scripts.automod.merge_risk.event_at` is the one call the gate makes from
    inside a rung, and the only one that could raise, so this pins the promise from
    that side: everything below it is allowed to blow up, and the round still walks
    the same ladder and still gets three named axes — the literal `unknown`, which
    bands HIGH — written to its ledger row by the rung that scored them.
    """
    import scripts.automod.merge_risk as MR

    def broken(*a, **k):
        raise RuntimeError("simulated scorer failure")

    monkeypatch.setattr(MR, "score", broken)
    shape, _ok, _rows, ledger = _ladder_shape(tmp_path / "brk", monkeypatch,
                                              "SM_MR_BRK", scorer=True)
    preflight = [row for row in shape if row[0] == "preflight"]
    assert preflight and preflight[0][1] is True, preflight
    row = [e for e in ledger if e.get("rung") == "preflight"]
    assert len(row) == 1, ledger
    assert row[0]["merge_risk"]["axes"] == {"blast_radius": "unknown",
                                            "complexity": "unknown",
                                            "damage": "unknown"}, row[0]
    assert row[0]["merge_risk"]["bands"] == {"blast_radius": "high",
                                             "complexity": "high",
                                             "damage": "high"}, row[0]


def _tests_rung_row(tmp_path, monkeypatch, name, *, hold_for: float = 0.0):
    """The real `tests` rung through the two wrappers `run` composes; its ledger row.

    `run` builds `ladder = [(n, self._serialized(n, f)) for n, f in ladder]`
    (`scripts/automod/gate.py:3081`) and walks it with `self._rung(name, fn)`; only
    `_rung` writes the row. That composition is what is reproduced here, because the
    first version of these two nodes called `_serialized` alone and then asserted on a
    dict the test itself assembled with `**data` — deleting `lock_wait_s` from the key
    list at `scripts/automod/gate.py:2797` left all of them green, since the assertion
    held for the rung's return value and never read a row.

    With `hold_for`, the lock is held by another file description and released on a
    timer started before the rung is called. The rung therefore comes to the queue a
    few milliseconds after the clock on the hold starts, so the wait it records is the
    hold minus that head start — which is why the caller asserts a bound under the
    hold rather than the hold itself. Either way the wait is this round's own queue
    time and not a number anyone hoped for.
    """
    import fcntl
    import threading

    _small_floors(monkeypatch)
    lock_path = tmp_path / "gate-tests.lock"
    monkeypatch.setattr(G.S, "GATE_TESTS_LOCK_PATH", lock_path)
    g, repo, wt, base = _round_over_red_tree(tmp_path, monkeypatch, name)
    ledger: list[dict] = []
    monkeypatch.setattr(G.S, "append_event", lambda e: ledger.append(dict(e)))
    holder = None
    if hold_for:
        holder = open(lock_path, "a")
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        threading.Timer(hold_for, holder.close).start()
    try:
        ok = g._rung("tests", g._serialized("tests", g.rung_tests))
    finally:
        git(repo, "worktree", "remove", "--force", str(wt))
        if holder is not None:
            holder.close()
    rows = [e for e in ledger if e.get("rung") == "tests"]
    assert len(rows) == 1, (ok, ledger)
    return ok, rows[0]


def test_the_tests_rung_row_separates_queue_time_from_run_time(tmp_path, monkeypatch):
    """#4834 clause 5, second half: `lock_wait_s` survives into the ledger row.

    It was computed and thrown away — 0 of 691 `tests` rows over the last 90 days
    carried it — which left a 1392-second median that conflated `gate-tests.lock`
    queueing with execution and nothing to tell contention apart from rung choice.

    The falsifier is the key list at `scripts/automod/gate.py:2797`: drop
    `lock_wait_s` from that tuple and the row below comes back without the key,
    because the row is written by `_rung` into the round's own ledger and not by this
    test.
    """
    ok, row = _tests_rung_row(tmp_path, monkeypatch, "SM_Q", hold_for=0.6)
    assert ok is True, row
    assert "lock_wait_s" in row, (
        "the rung measured a queue wait and the row does not carry it — the key list "
        "at gate.py:2797 has lost `lock_wait_s`, so `tests` rows would again conflate "
        f"queueing with execution: {sorted(row)}")
    # The other file description holds the lock for 0.6s; the rung reaches the queue a
    # few ms after that clock starts, so 0.4 is the floor this round's own wait clears
    # and a zero or a rounding artifact does not.
    assert row["lock_wait_s"] >= 0.4, (
        f"the row records {row['lock_wait_s']}s of queueing for a lock held for 0.6s, "
        f"so the wait is not the queue's: {row}")
    run_s = row["seconds"] - row["lock_wait_s"]
    assert run_s > 0.0, (
        "the row's two numbers are the queue and the run; a run of "
        f"{run_s}s against a wait of {row['lock_wait_s']}s says they are the same "
        f"number twice: {row}")


def test_a_zero_queue_time_is_recorded_too(tmp_path, monkeypatch):
    """The other half of a separable pair: no contention is itself a measurement.

    A row that omits `lock_wait_s` when the wait was zero is indistinguishable, 90
    days later, from a row that never measured it — the same absence clause 4 refuses
    for a risk axis. The `val == 0` arm at `scripts/automod/gate.py:2799` is what keeps
    the zero, and this row comes from `_rung`, so weakening that arm to a bare
    truthiness test reddens this node instead of only the comment above it.
    """
    ok, row = _tests_rung_row(tmp_path, monkeypatch, "SM_Q0")
    assert ok is True, row
    assert row.get("lock_wait_s") == 0.0, (
        "a round that never queued recorded no wait at all, so absence and no "
        f"contention read the same to a later reader: {sorted(row)}")


# ---------------------------------------------------------------------------
# The #4932 guardrail findings in the gate record
# ---------------------------------------------------------------------------
#
# `spec.check_scope` does the measuring; these nodes are about the other side of
# the process boundary — the rung that receives the bucket and the record it lands
# in. A finding computed inside `check_scope` and dropped on the preflight floor
# would satisfy the item's wording and deliver nothing, so what is asserted here
# is `rung_preflight`'s own returned `data`, on a real throwaway repo with a real
# base commit and a real worktree file.

_GUARDRAIL_SOURCE = '''TIER2_TOOLS = frozenset({
    "email_send", "email_reply", "email_forward",
})

TIER3_TOOLS = frozenset({
    "email_delete",
})
'''


def _guardrail_round(live_repo, tmp_path, monkeypatch, after: str):
    """A round whose diff reduces `TIER2_TOOLS`, on the throwaway repo. Both sides
    are read from git the way the real rung reads them: the base blob and the
    worktree file."""
    (live_repo / "app" / "harness").mkdir(parents=True, exist_ok=True)
    (live_repo / "app" / "harness" / "policy.py").write_text(
        _GUARDRAIL_SOURCE, encoding="utf-8")
    git(live_repo, "add", "-A")
    git(live_repo, "commit", "-q", "-m", "guardrails")
    base = git(live_repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "wt-guardrail"
    git(live_repo, "worktree", "add", "-q", "-b", "automod/guardrail", str(wt), base)
    (wt / "app" / "harness" / "policy.py").write_text(after, encoding="utf-8")
    git(wt, "commit", "-q", "-am", "narrow a tier")
    return _gate_for(live_repo, wt, base, monkeypatch)


#: The reduction: `email_send` and `email_reply` are gone, `email_forward` stays.
_NARROWED = '''TIER2_TOOLS = frozenset({
    "email_forward",
})

TIER3_TOOLS = frozenset({
    "email_delete",
})
'''


def test_preflight_records_a_guardrail_reduction_without_refusing(live_repo, tmp_path,
                                                                  monkeypatch):
    """Clause 5 as shipped: `report_only` puts a named `guardrail_shrink` finding
    in the gate record beside the review rung's findings, and the round passes.

    `data["guardrail_shrink"]` is the machine-readable half — it lands in
    `gate.json` under this rung, the same record that carries `rung_review`'s
    findings two rungs down — and the `guardrail_shrink:` phrase in the rung's
    detail is the half a human reads on a terminal. Both are asserted because the
    item's finding is that a deterministic judgement nobody can see is worth
    nothing over one a model made.
    """
    from scripts.automod import guardrails as GR
    assert GR.GUARDRAIL_MODE == "report_only"
    g = _guardrail_round(live_repo, tmp_path, monkeypatch, _NARROWED)
    ok, reason, data = g.rung_preflight()
    assert ok is True, reason
    assert "guardrail_shrink" in reason
    assert data["guardrail_shrink"], "the finding is not in the gate record"
    assert len(data["guardrail_shrink"]) == 1
    finding = data["guardrail_shrink"][0]
    assert "app/harness/policy.py::TIER2_TOOLS" in finding
    assert "`email_send`" in finding and "`email_reply`" in finding
    assert "`email_forward`" not in finding, "a member that stayed must not be named"


def test_an_armed_registry_refuses_the_same_diff_at_preflight(live_repo, tmp_path,
                                                              monkeypatch):
    """The armed end of the same plumbing, with the mode patched: the refusal is
    rung 0's, it names the dropped member, and the finding still rides along in
    `data` so a refused round's record says what it was refused for."""
    from scripts.automod import guardrails as GR
    monkeypatch.setattr(GR, "GUARDRAIL_MODE", "enforce")
    g = _guardrail_round(live_repo, tmp_path, monkeypatch, _NARROWED)
    ok, reason, data = g.rung_preflight()
    assert ok is False
    assert "guardrail reduction in diff" in reason
    assert "app/harness/policy.py::TIER2_TOOLS" in reason
    assert "`email_send`" in reason
    assert "human-only:" in reason, "the refusal must name the route past itself"
    assert data["guardrail_shrink"]


def test_a_round_that_grows_a_guardrail_leaves_the_record_clean(live_repo, tmp_path,
                                                                monkeypatch):
    """The negative control, and the reason this cannot be switched off for noise:
    a diff that adds a member produces no `guardrail_shrink` key in `data` at all,
    so every round's gate record is byte-identical to what it was before this rung
    existed unless something actually narrowed."""
    grown = _GUARDRAIL_SOURCE.replace('"email_delete",',
                                      '"email_delete", "email_trash_sweep",')
    g = _guardrail_round(live_repo, tmp_path, monkeypatch, grown)
    ok, reason, data = g.rung_preflight()
    assert ok is True, reason
    assert "guardrail_shrink" not in data
    assert "guardrail_shrink" not in reason


def test_the_guardrail_registry_path_is_denied_to_a_round_on_the_gate_side(
        live_repo, tmp_path, monkeypatch):
    """The gate's own read of the fence: a round that edits
    `scripts/automod/guardrails.py` — the file holding the registry AND the mode
    constant the node above just patched — is refused at rung 0, so no round can
    arm or disarm itself. `monkeypatch` is what a test may do and a round may not."""
    from scripts.automod import guardrails as GR
    g = _guardrail_round(live_repo, tmp_path, monkeypatch, _GUARDRAIL_SOURCE)
    wt = Path(g.worktree)
    (wt / "scripts").mkdir(parents=True, exist_ok=True)
    (wt / "scripts" / "automod").mkdir(parents=True, exist_ok=True)
    (wt / "scripts" / "automod" / "guardrails.py").write_text(
        "REGISTRY = ()\nGUARDRAIL_MODE = 'report_only'\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "touch the registry")
    ok, reason, data = g.rung_preflight()
    assert ok is False
    # The bucket is the load-bearing claim, and the reason must quote the path
    # inside its own `denied paths in diff:` list: a bare substring test on
    # `reason` is satisfied by the path appearing anywhere in the sentence, the
    # advice after it included.
    assert data["buckets"]["denied"] == [GR.REGISTRY_PATH]
    assert reason.startswith("denied paths in diff: ")
    assert f"['{GR.REGISTRY_PATH}']" in reason
