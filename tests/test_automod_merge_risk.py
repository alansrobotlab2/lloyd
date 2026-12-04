"""#4834 step 1 pins the three merge-risk axes the gate records but does not act on.

The home file for clauses 1-4. The premise this change sits on is that the gate
scores nothing about a diff's risk and reaches a human only on a judgment about the
*item*; step 1 is the measurement that has to exist before step 3 can falsify it, so
what is pinned here is the shape, determinism and failure direction of the score —
never a policy that consumes it. (`tests/test_automod_gate.py` owns clause 5: that
the scorer cannot move a rung.)

The fixture repo is deliberately tiny and deliberately shaped: a module the diff
edits, a direct importer, an importer-of-an-importer, and a test file that imports
the edited module. That is the smallest tree in which depth-1 and depth-2 reverse
reach are different numbers and in which test consumers can be partitioned out of
both, so the assertions below name exact counts instead of ranges.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from scripts.automod import merge_risk as MR
from scripts.automod import spec

MOD = """\
def f(x):
    if x:
        return 1
    return 0
"""

MOD_WITH_EXTRA_BRANCH = """\
def f(x):
    if x:
        if x > 1:
            return 2
        return 1
    return 0
"""

CONSUMER = "from pkg.mod import f\n\n\ndef g(x):\n    return f(x)\n"
DEEP = "from app.consumer import g\n\n\ndef h(x):\n    return g(x)\n"
TEST_FILE = "from pkg.mod import f\n\n\ndef test_f():\n    assert f(1) == 1\n"


def _git(root: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "PATH": "/usr/bin:/bin", "HOME": str(root)}
    r = subprocess.run(["git", *args], cwd=str(root), env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


@pytest.fixture()
def seeded(tmp_path):
    """A two-commit repo: returns (root, base_sha), with head == the 2nd commit."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "mod.py").write_text(MOD, encoding="utf-8")
    (tmp_path / "app" / "consumer.py").write_text(CONSUMER, encoding="utf-8")
    (tmp_path / "app" / "deep.py").write_text(DEEP, encoding="utf-8")
    (tmp_path / "tests" / "test_pkg.py").write_text(TEST_FILE, encoding="utf-8")
    (tmp_path / "docs" / "notes.md").write_text("prose\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    return tmp_path, base


def _commit(tmp_path, edits: dict[str, str]) -> str:
    for rel, text in edits.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "head")
    return _git(tmp_path, "rev-parse", "HEAD")


def _changed(root: Path, base: str) -> tuple[list[str], list[str]]:
    paths = [p for p in _git(root, "diff", "--name-only", f"{base}...HEAD").split("\n")
             if p]
    return paths, [p for p in paths if p.endswith(".py")]


# ── clause 1: two depth counts over changed symbols, paths when there are none ──

def test_blast_radius_counts_depth_one_and_depth_two_over_the_changed_symbol(seeded):
    """`pkg/mod.py::f` is the only unit the diff moves, so its importer is depth 1
    and that importer's importer is depth 2 — and the test file that imports `f`
    is reported beside them instead of inside either count."""
    root, base = seeded
    _commit(root, {"pkg/mod.py": MOD_WITH_EXTRA_BRANCH})
    changed, changed_py = _changed(root, base)
    br, why = MR.blast_radius(root, base, changed, changed_py)

    assert br["basis"] == "symbols", br
    assert br["symbols"] == 1 and br["modules"] == 1, br
    assert br["depth1"] == 1, f"app/consumer.py imports the changed module: {br}"
    assert br["depth2"] == 1, f"app/deep.py imports app/consumer.py: {br}"
    assert br["consumers_tests"] == 1, f"tests/test_pkg.py is not production reach: {br}"
    assert why == [], why


def test_the_paths_fallback_names_the_basis_and_counts_paths(seeded):
    """The #2019 fallback wording is the point of this node: a diff that changes no
    python symbol still gets a number, and it says which basis it is. A reader who
    cannot tell 3 paths from 3 importers will price them the same, and a code-graph
    number and a file count are not the same quantity — this is exactly what risk (d)
    warns about, so the two are never allowed to look alike."""
    root, base = seeded
    _commit(root, {"docs/notes.md": "prose and more prose\n"})
    changed, changed_py = _changed(root, base)
    assert changed_py == [], "this diff must change no python file at all"
    br, why = MR.blast_radius(root, base, changed, changed_py)

    assert br == {"basis": "paths", "paths": 1}, br
    assert why == [], why


def test_a_symbol_blast_radius_is_not_a_path_count(seeded):
    """The negative of the node above, on one diff that is both kinds of change.

    Two paths changed, so the fallback would have reported 2; the graph instead
    reports 1 depth-1 consumer and 1 depth-2 consumer, and the `paths` key is absent
    rather than present-and-ignored. Had the axis been written as a file count it
    would have reported the same number for this diff and for a two-file docs-only
    diff, which are not the same risk."""
    root, base = seeded
    _commit(root, {"pkg/mod.py": MOD_WITH_EXTRA_BRANCH,
                   "docs/notes.md": "prose and more prose\n"})
    changed, changed_py = _changed(root, base)
    assert len(changed) == 2, changed
    br, _ = MR.blast_radius(root, base, changed, changed_py)
    assert br["basis"] == "symbols" and br["depth1"] == 1, br
    assert br["depth2"] == 1, br
    assert "paths" not in br, f"the two bases are never both in one row: {br}"


# ── clause 2: damage is the scope check's own worst bucket ────────────────────

def test_damage_is_the_worst_bucket_the_scope_check_assigned(seeded, monkeypatch):
    """Not a second classifier: the value comes out of `spec.check_scope`'s buckets.

    The spy is the test. `MR.spec.check_scope` is replaced with a recording proxy
    over the real function, and the assertion is that the axis equals the worst name
    in the buckets THAT call returned — so a rewrite that classified paths again
    somewhere inside `merge_risk` would either stop calling the spy or stop agreeing
    with what it returned.
    """
    root, base = seeded
    _commit(root, {"scripts/automod/gate.py": "X = 1\n", "app/m.py": "Y = 2\n"})
    changed, _ = _changed(root, base)
    calls: list[dict] = []
    real = spec.check_scope

    def spy(paths, *, contents=None):
        ok, reason, buckets = real(paths, contents=contents)
        calls.append({"ok": ok, "buckets": buckets})
        return ok, reason, buckets

    monkeypatch.setattr(MR.spec, "check_scope", spy)
    dm, why = MR.damage(changed, None)
    assert len(calls) == 1, "the axis must ask the scope check once, not re-classify"
    returned = calls[0]["buckets"]
    expected = next(n for n in MR.DAMAGE_ORDER if returned.get(n))
    assert dm["bucket"] == expected == "protected", (dm, returned)
    assert dm["counts"]["protected"] == 1, dm
    assert why == [], why


def test_damage_orders_denied_over_everything_else(seeded, monkeypatch):
    """The ladder's own order — denied > protected > config_value > allowed — pinned
    on the axis, because the gate treats those four path classes with four different
    severities and a `damage` that flattened them would report a protected-and-denied
    diff as merely protected."""
    root, base = seeded
    _commit(root, {"scripts/automod/gate.py": "X = 1\n", "app/m.py": "Y = 2\n"})
    changed, _ = _changed(root, base)
    canned = {"denied": ["secrets/token"], "protected": ["scripts/automod/gate.py"],
              "config_value": ["config.yaml"], "allowed": ["app/m.py"]}
    monkeypatch.setattr(MR.spec, "check_scope",
                        lambda paths, *, contents=None: (False, "denied", canned))
    dm, _ = MR.damage(changed, None)
    assert dm["bucket"] == "denied", dm

    # And the bottom of the order is a real measurement too, not a default: only
    # allowed paths is `allowed`, and only `allowed` bands low.
    monkeypatch.setattr(MR.spec, "check_scope", lambda paths, *, contents=None: (
        True, "", {"denied": [], "protected": [], "config_value": [],
                   "allowed": ["app/m.py"]}))
    low, _ = MR.damage(["app/m.py"], None)
    assert low["bucket"] == "allowed" and MR.band_of(low) == "low", low


def test_damage_taken_from_preflight_buckets_needs_no_second_call(seeded, monkeypatch):
    """`preflight` has already run `check_scope` by the time anything would ask this
    question, so passing its buckets in must not re-run it — the scorer and the gate
    have to be looking at one classification of one diff."""
    root, base = seeded
    _commit(root, {"app/m.py": "Y = 2\n"})
    def spy(paths, *, contents=None):
        raise AssertionError("preflight's buckets must be reused, not recomputed")

    monkeypatch.setattr(MR.spec, "check_scope", spy)
    dm, why = MR.damage(["app/m.py"], {"allowed": ["app/m.py"]})
    # Reached without the spy raising, which is the whole assertion: the buckets
    # preflight already has are the scorer's input, so there is no second
    # classification of the same diff to disagree with the gate's.
    assert dm["bucket"] == "allowed" and dm["counts"]["allowed"] == 1, dm
    assert why == [], why


# ── clause 3: deterministic AST over base and head, no model call ────────────

def test_complexity_counts_only_functions_whose_control_shape_moved(seeded):
    """One unit's branch count moved, so exactly one function is counted — and a
    second edit that preserves the control shape of the same function adds nothing,
    which is the half that makes this an AST delta rather than a diffstat."""
    root, base = seeded
    _commit(root, {"pkg/mod.py": MOD_WITH_EXTRA_BRANCH})
    cx, why = MR.complexity(root, base, ["pkg/mod.py"])
    assert cx["functions_moved"] == 1, cx
    assert cx["files"] == 1, cx
    assert cx["concurrency_sensitive"] is False, cx
    assert why == [], why

    renamed = MOD_WITH_EXTRA_BRANCH.replace("def f(x):", "def f(value):")
    _commit(root, {"pkg/mod.py": renamed})
    cx2, why2 = MR.complexity(root, base, ["pkg/mod.py"])
    assert cx2["functions_moved"] == 1, (
        f"still the one unit whose branches moved, not two: {cx2}")
    assert why2 == [], why2


def test_complexity_flags_a_concurrency_sensitive_module(seeded):
    """The one boolean the clause asks for, and the near-misses it must NOT fire on.

    The rule fires three ways — an `async def`/`await`, an import root that is about
    ordering, or a module whose own path component says so — and a boolean that is
    always true carries no information, so the negatives are the other half of the
    pin. `scripts/` is in the negative list on purpose: it is a token-boundary
    near-miss for `scripts/automod/**`, the path this loop edits most.
    """
    root, base = seeded
    _commit(root, {"app/consumer.py":
                   "import asyncio\n\n\nasync def g(x):\n    await asyncio.sleep(x)\n"
                   "    return x\n"})
    cx, why = MR.complexity(root, base, ["app/consumer.py"])
    assert cx["concurrency_sensitive"] is True, cx
    assert cx["functions_moved"] == 0, (
        f"sync to async moves no control shape, and the count says so: {cx}. That "
        "is precisely why the boolean travels beside the count — a diff the count "
        "calls trivial can still be the kind a reader cannot reason about from the "
        "text alone")
    assert why == [], why

    cases = {
        "pkg/mod.py": "def f(x):\n    return x\n",
        "app/general.py": "import os\n\n\ndef f(x):\n    return x\n",
        "scripts/automod/gate.py": "import fcntl\n\n\ndef f(x):\n    return x\n",
        "app/reorder.py": "def f(x):\n    return x\n",
        "app/serial_rerun.py": "def f(x):\n    return x\n",
        "app/locks.py": "import threading\n\n\ndef f(x):\n    return x\n",
    }
    expected = {"pkg/mod.py": False, "app/general.py": False,
                "scripts/automod/gate.py": False, "app/reorder.py": False,
                "app/serial_rerun.py": True, "app/locks.py": True}
    for rel, src in cases.items():
        got = MR._concurrency_sensitive(ast.parse(src), rel)
        assert got is expected[rel], f"{rel}: {got} != {expected[rel]}"


def test_complexity_is_the_same_twice_and_its_module_calls_no_model(seeded):
    """Determinism and the self-scoring ban, both checkable from the file itself.

    Two calls over one diff must agree — the axis is a measurement, not an opinion —
    and `merge_risk` must import nothing that could ask a model. Clause 5's argument
    is that a session which wrote the change cannot price its own risk, so the
    scorer's own imports are part of its contract, and an AST walk over its source is
    a check that cannot be satisfied by prose.
"""
    root, base = seeded
    _commit(root, {"pkg/mod.py": MOD_WITH_EXTRA_BRANCH})
    a, _ = MR.complexity(root, base, ["pkg/mod.py"])
    b, _ = MR.complexity(root, base, ["pkg/mod.py"])
    assert a == b, (a, b)

    src = Path(MR.__file__).read_text(encoding="utf-8")
    named: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            named |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            named.add(node.module)
    forbidden = {n for n in named
                 if n.split(".")[0] in {"openai", "anthropic", "ollama", "vllm",
                                        "httpx", "requests", "urllib", "http",
                                        "app", "agent_mcp"}
                 or n.startswith("app.harness")}
    assert forbidden == set(), f"the scorer reaches a model or a session: {forbidden}"


def test_complexity_of_a_non_python_diff_is_zero_with_no_files(seeded):
    """No changed python file is a measured zero, not an unknown: there is no
    function whose shape can move. Folding this into `unknown` would put every
    documentation round in the HIGH bin and train nobody to read the bins."""
    root, base = seeded
    _commit(root, {"docs/notes.md": "more prose\n"})
    cx, why = MR.complexity(root, base, [])
    assert cx == {"functions_moved": 0, "concurrency_sensitive": False,
                  "files": 0}, cx
    assert why == [], why


# ── clause 4: unknown is a value, and it groups HIGH ─────────────────────────

def test_an_uncomputable_axis_is_the_literal_unknown(seeded, monkeypatch):
    """The tracked set cannot be read, so nothing can be said about reach. The axis
    becomes the literal string, it is not dropped, and the reason says why."""
    root, base = seeded
    _commit(root, {"pkg/mod.py": MOD_WITH_EXTRA_BRANCH})
    def boom(*a, **k):
        raise RuntimeError("tracked set unreadable")
    monkeypatch.setattr(MR, "_reverse_files", boom)
    br, why = MR.blast_radius(root, base, ["pkg/mod.py"], ["pkg/mod.py"])
    assert br == MR.UNKNOWN, br
    assert why and "tracked" in why[0], why


def test_unknown_groups_high_and_zero_groups_low(seeded):
    """Both halves of clause 4 in one node, because they only mean something
    together: `unknown` must not fall in the low bin, and a real zero must not be
    allowed to look like `unknown`. A distribution that groups with `.get(axis, 0)`
    would put the unestimable round with the trivial one — the flattering direction,
    and the one his 'do not allow unknown' ruling is against."""
    unknown = MR.unknown_score("the diff is empty, so there is nothing to estimate")
    assert set(unknown) == set(MR.AXES) | {"reasons"}, unknown
    assert all(unknown[a] == "unknown" for a in MR.AXES), unknown
    assert MR.bands(unknown) == {"blast_radius": "high", "complexity": "high",
                                 "damage": "high"}, MR.bands(unknown)

    zeroed = {"blast_radius": {"basis": "paths", "paths": 0},
              "complexity": {"functions_moved": 0, "concurrency_sensitive": False,
                             "files": 0},
              "damage": {"bucket": "allowed", "counts": {"allowed": 1}}}
    assert MR.bands(zeroed) == {"blast_radius": "low", "complexity": "low",
                                "damage": "low"}, MR.bands(zeroed)


def test_the_event_always_names_all_three_axes(seeded):
    """The ledger block is the same shape whether it computed or gave up, so a
    replay can group on it without a per-axis existence check — and the reason
    survives, which is what separates 'could not estimate' from 'did not run'."""
    ev = MR.to_event(MR.unknown_score("git diff failed"))
    assert set(ev["axes"]) == set(MR.AXES), ev
    assert set(ev["bands"]) == set(MR.AXES), ev
    assert ev["reasons"] == ["git diff failed"], ev

    root, base = seeded
    _commit(root, {"pkg/mod.py": MOD_WITH_EXTRA_BRANCH})
    full = MR.to_event(MR.score(root, base))
    assert set(full["axes"]) == set(MR.AXES), full
    assert full["axes"]["blast_radius"]["basis"] == "symbols", full
    assert full["axes"]["damage"]["bucket"] in MR.DAMAGE_ORDER, full


def test_event_at_swallows_a_broken_scorer_into_unknown(tmp_path, monkeypatch):
    """Observing must never stop a round: an axis that cannot be computed is
    `unknown`, and an axis whose computation *threw* is also `unknown` with the
    exception in `reasons` — never a raised exception on the path that opens a round,
    which would make an observe-only instrument a gate rung wearing a label."""
    def boom(*a, **k):
        raise RuntimeError("scorer exploded")
    monkeypatch.setattr(MR, "score", boom)
    ev = MR.event_at(tmp_path, "deadbeef")
    assert all(ev["axes"][a] == "unknown" for a in MR.AXES), ev
    assert ev["bands"] == {a: "high" for a in MR.AXES}, ev
    assert any("scorer exploded" in r for r in ev["reasons"]), ev


def test_score_of_a_round_with_no_diff_is_unknown_on_all_three_axes(seeded):
    """No diff at round open is the common case (`automod_start` runs before the
    implementer commits), and it is clause 4's case exactly: nothing to estimate.
    A resumed round, which does have its commit at open, scores for real — the two
    arms share this one function and this one node."""
    root, base = seeded
    ev = MR.event_at(root, base)
    assert all(ev["axes"][a] == "unknown" for a in MR.AXES), ev
    assert any("empty" in r for r in ev["reasons"]), ev

    _commit(root, {"pkg/mod.py": MOD_WITH_EXTRA_BRANCH})
    scored = MR.event_at(root, base)
    assert scored["axes"]["blast_radius"]["basis"] == "symbols", scored
    assert scored["axes"]["complexity"]["functions_moved"] == 1, scored
    assert scored["bands"] == {a: MR.band_of(scored["axes"][a]) for a in MR.AXES}


# ── clause 1, the other end: what a real round actually records ───────────────

@pytest.fixture()
def checkout(tmp_path):
    """A real one-commit checkout with a `main`, enough for `R.start` to open off."""
    repo = tmp_path / "live"
    repo.mkdir()
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "mod.py").write_text(MOD, encoding="utf-8")
    (repo / "pkg" / "caller.py").write_text("from pkg.mod import f\n",
                                            encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


@pytest.fixture()
def state(tmp_path, monkeypatch):
    """`R.start`'s state and worktree seams, with the ledger captured in a list."""
    from scripts.automod import round as R

    events: list[dict] = []
    monkeypatch.setattr(R.S, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(R.S, "ROUNDS_DIR", tmp_path / "state" / "rounds")
    monkeypatch.setattr(R.S, "append_event", lambda e: events.append(dict(e)))
    monkeypatch.setattr(R.S, "LEDGER_PATH", tmp_path / "state" / "promotions.jsonl")
    monkeypatch.setattr(R.S, "require_enabled", lambda action, repo=None: None)
    for name, value in (("is_halted", lambda: False), ("is_broken", lambda: False),
                        ("write_state", lambda *a, **k: None),
                        ("read_json", lambda *a, **k: {}),
                        ("read_ledger_tail", lambda *a, **k: [])):
        if hasattr(R.S, name):
            monkeypatch.setattr(R.S, name, value)
    monkeypatch.setattr(R.W, "WORK_ROOT", tmp_path / "work")
    # `_live` is where `start` asks which checkout it is opening off — a git call
    # into the real repo on this box, so a test that runs `start` for real answers
    # it instead.
    monkeypatch.setattr(R, "LIVE_ROOT", (tmp_path / "live").resolve())
    return events


def test_a_round_started_after_the_change_records_three_named_axes(checkout,
                                                                   state):
    """#4834 clause 1, end to end: the row that opens a round carries the axes.

    `R.start` runs for real — worktree, branch and all — with the ledger captured
    instead of written, and the assertion is on the row: the three names are there,
    each value either a score or the literal `unknown`, and the block survives the
    ledger filter intact. A round opened at its base has no diff yet, so all three
    are `unknown` here; what this node pins is that the keys exist and are named,
    which is what a replay groups on.
    :func:`test_score_of_a_round_with_no_diff_is_unknown_on_all_three_axes` is the
    node that says why an empty diff cannot be scored.
    """
    from scripts.automod import round as R

    opened = R.start("record the axes")
    start = [e for e in state if e.get("event") == "round_start"]
    assert len(start) == 1, [e.get("event") for e in state]
    row = start[0]
    assert row["round_id"] == opened["round_id"], sorted(row)
    mr = row["merge_risk"]
    assert set(mr["axes"]) == set(MR.AXES), (
        f"the row names {sorted(mr['axes'])}, not {list(MR.AXES)}: a replay groups "
        "on these three names, and a missing key is not a zero")
    for axis in MR.AXES:
        value = mr["axes"][axis]
        assert value == MR.UNKNOWN or isinstance(value, dict), (axis, value)
        assert mr["bands"][axis] == MR.band_of(value), (axis, mr["bands"], value)


def test_a_resumed_round_scores_its_own_diff(checkout, state, monkeypatch):
    """A round that already has a commit is scored on that diff, not as `unknown`.

    `from_branch` is the resume path, and it is where step 1 pays for itself: the
    worktree already holds the change, so the axes are numbers when the row is
    written. This is the shape every round has by `preflight`, so having it here too
    means the recording is not only ever exercised on an empty diff.
    """
    from scripts.automod import round as R

    _git(checkout, "checkout", "-q", "-b", "automod/SM_RESUME")
    (checkout / "pkg" / "mod.py").write_text(MOD_WITH_EXTRA_BRANCH, encoding="utf-8")
    _git(checkout, "commit", "-q", "-am", "a change with one more branch")
    _git(checkout, "checkout", "-q", "main")

    opened = R.start("resume", from_branch="automod/SM_RESUME")
    mr = [e for e in state if e.get("event") == "round_start"][0]["merge_risk"]
    assert mr["reasons"] == [], mr["reasons"]
    br = mr["axes"]["blast_radius"]
    assert br["basis"] == "symbols", br
    assert br["depth1"] == 1 and br["depth2"] == 0, (
        f"the diff changes pkg.mod, whose only consumer in this checkout is "
        f"pkg.caller: {br}")
    assert mr["axes"]["complexity"]["functions_moved"] == 1, mr["axes"]
    assert mr["axes"]["damage"]["bucket"] in MR.DAMAGE_ORDER, mr["axes"]
    assert opened["round_id"]
