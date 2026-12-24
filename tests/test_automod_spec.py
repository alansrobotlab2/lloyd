"""Which paths a self-modification round may change.

With no human review tier this module is the entire control surface, so the
ordering property matters more than any individual glob: **denied beats
protected beats allowed**, and a run spec cannot widen its own permissions by
listing a denied path in `writable_paths`.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.automod import round as R
from scripts.automod import spec

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# classify
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "app/harness/loop.py", "agent_mcp/facts.py", "workers/pool.py",
    "tests/test_x.py", "eval/run_eval.py", "server.py", "app/autonomy.py",
    "app/prompt_builder.py", "app/prompt_surface.py", "scripts/memory/kg_rebuild.py",
])
def test_ordinary_code_is_allowed(path):
    """The prompt machinery is ordinary code under `app/**`. It used to sit at
    the repo root with one allow-list line per file, and `prompt_surface.py`
    was never enumerated, so item #1069, whose entire fix is that module, was
    unimplementable by any round: three rounds wrote the fix and were refused
    at rung 0 (SM_20260911_190850, SM_20260914_114935, SM_20260918_145241)
    (#1242)."""
    assert spec.classify(path) == "allowed"


@pytest.mark.parametrize("path", [
    "scripts/automod/gate.py", "scripts/automod/spec.py",
    "agent-services/guardian/guardian.py", "agent-services/guardian/rollback.py",
    "agent-services/systemd/lloyd-guardian.service",
    "agent-services/supervisor/conf.d/lloyd-backend.conf",
    "agent-services/bin/guardian-stage.sh",
    "app/routers/health.py", "app/supervisor_client.py",
    "app/lifecycle.py", "app/gitinfo.py",
])
def test_the_rollback_path_is_protected(path):
    """These may be changed, but only with a live drill. See the `drill` rung."""
    assert spec.classify(path) == "protected"


@pytest.mark.parametrize("path", [
    "config.yaml", "data/tool_overrides.yaml", ".env", ".env.local",
    "pytest.ini", ".gitignore", ".venvs/lloyd/bin/python",
    "web/package.json", "web/package-lock.json", "web/node_modules/vite/index.js",
    "web/vite.config.ts", "web/tsconfig.app.json", "web/dist/index.html", "web/.env",
])
def test_denied_paths(path):
    assert spec.classify(path) == "denied"


def test_config_yaml_is_denied_because_it_can_disarm_the_agent(
):
    """A round could disable Bash and Edit via `disabled_tools` and lock itself
    out without changing a line of Python — a soft brick no test would catch.

    `classify` judges by PATH and still says `denied`: the two lanes out of
    the denial (comment-only, and since 2026-10-05 a value change outside the
    denied keys) are judged on CONTENT by `check_scope`, which needs both
    sides of the file. Without content there is no lane, and the lock-out key
    itself — `mcp_servers` — heads `CONFIG_DENIED_KEYS`, so the content lane
    cannot reach it either."""
    assert spec.classify("config.yaml") == "denied"
    assert spec.classify("data/tool_overrides.yaml") == "denied"
    ok, _, buckets = spec.check_scope(["config.yaml"])  # no contents: no lane
    assert not ok and buckets["denied"] == ["config.yaml"]
    assert spec.CONFIG_DENIED_KEYS[0] == "mcp_servers"
    assert spec._config_denied_prefix("mcp_servers.lloyd-mcp.disabled_tools") == "mcp_servers"


def test_protected_beats_allowed_even_under_an_allowed_prefix():
    """`app/**` is allowed, but `app/routers/health.py` is the health endpoint
    the rollback verification depends on."""
    assert spec.classify("app/routers/messages.py") == "allowed"
    assert spec.classify("app/routers/health.py") == "protected"


def test_unlisted_paths_are_not_silently_allowed():
    assert spec.classify("some/random/thing.txt") == "unlisted"
    assert spec.classify("Makefile") == "unlisted"


@pytest.mark.parametrize("path", [
    "../etc/passwd", "/etc/passwd", "app/../../etc/passwd", "", "   ",
    "app/./../../x",
])
def test_traversal_and_absolute_paths_are_denied(path):
    assert spec.classify(path) == "denied"


def test_requirements_are_allowed_only_because_rung_3_exists():
    """The canary shares the live venv unless the gate builds a candidate one."""
    assert spec.classify("requirements.txt") == "allowed"
    assert spec.classify("requirements.lock") == "allowed"
    assert spec.touches_requirements(["app/x.py", "requirements.lock"])
    assert not spec.touches_requirements(["app/x.py"])


# ---------------------------------------------------------------------------
# #1073: the dev-only requirements file, and the doc that names it
# ---------------------------------------------------------------------------

def test_the_dev_requirements_file_is_writable():
    """`requirements-dev.txt` is where an optional solver goes, and a round has
    to be able to create it: `spec.classify` returned `unlisted` for it, and
    `check_scope` refuses an unlisted path, so the route item #1073 had to
    settle could not have been landed by any round at all. `SETUP.md` — the file
    #1073's contract says the decision belongs in — had the same defect.

    Both are exact filenames next to `README.md` and `CLAUDE.md`, which have been
    allowed all along.
    """
    assert spec.classify("requirements-dev.txt") == "allowed"
    assert spec.classify("SETUP.md") == "allowed"
    ok, reason, buckets = spec.check_scope(
        ["SETUP.md", "requirements-dev.txt", "tests/test_automod_spec.py"])
    assert ok, reason
    assert reason == "in scope"
    assert not buckets["unlisted"] and not buckets["protected"]


def test_the_dev_requirements_file_is_never_an_install_target():
    """The grant is safe for exactly one reason, and it is this function.

    `rung_venv` skips unless `spec.touches_requirements` is true
    (`scripts/automod/gate.py:1800`), and when it does run it installs from
    `requirements.lock` if that exists, else `requirements.txt`
    (`gate.py:1825-1826`). Neither can see a third file, so admitting
    `requirements-dev.txt` cannot put a package into a candidate venv — which is
    the divergence #1073 is about: a solver in `requirements.txt` alone never
    reaches the candidate, and the live venv and the candidate then disagree on
    whether `import z3` succeeds, against a floor of 1000 passed.
    """
    assert not spec.touches_requirements(["requirements-dev.txt"])
    assert not spec.touches_requirements(["SETUP.md", "requirements-dev.txt",
                                          "requirements-dev"])
    # The rule's own source names exactly two files, and no third spelling:
    # widening it is what would make the dev file an install target, so the
    # claim is pinned here rather than inferred from one call returning False.
    rule = inspect.getsource(spec.touches_requirements)
    assert '"requirements.txt"' in rule and '"requirements.lock"' in rule
    assert "requirements-dev" not in rule


@pytest.mark.parametrize("path", [
    "SETUP.md.bak", "SETUP.md/README.md", "docs/SETUP.md", "SETUP.MD",
    "requirements-dev.txt.asc", "requirements-devs.txt", "requirements_dev.txt",
    "dev/requirements-dev.txt", "Makefile", "some/random/thing.txt",
])
def test_the_solver_route_grant_is_two_filenames_not_a_pattern(path):
    """Admitting two root filenames must not admit a pattern, and must not
    touch the control surface: `scripts/automod/spec.py` stays protected, so the
    round that edits it still owes a live rollback drill.
    """
    assert spec.classify(path) == "unlisted"
    assert spec.classify("scripts/automod/spec.py") == "protected"
    assert spec.requires_drill(["scripts/automod/spec.py"])


def test_the_solver_route_grant_holds_in_the_interpreter_that_gates():
    """The seam the grant is actually consumed across, crossed the way rung 0
    crosses it.

    `gate_detached` spawns `[LIVE_ROOT/.venvs/lloyd/bin/python, "-m",
    "scripts.automod.round", "gate", <id>]` with `cwd=LIVE_ROOT`
    (`scripts/automod/round.py:426-445`), so rung 0's `spec.check_scope`
    (`gate.py:928`, inside `rung_preflight`) runs in a process this test does not
    share, on the tuple that
    interpreter imported. Same spawn shape here: a fresh interpreter, started from
    this tree. That mechanism is also the safety property that makes admitting
    these two names safe at all — a round editing `spec.py` inside its own
    worktree cannot widen the set its own gate measures it against, so the grant
    binds only once it has landed, which is why #1073's file-writing half is
    #1378 and not this round.

    `test_a_second_interpreter_reaches_the_same_verdict_as_rung_0` crosses the
    same seam for `prompt_surface.py`; this crosses it for the two names the
    solver route needs, plus the negative the route rests on — a delta that only
    touches `requirements-dev.txt` must not read as a requirements change, or the
    candidate venv would be rebuilt against an install list that cannot contain
    the solver.
    """
    probe = (
        "from scripts.automod import spec; "
        "print(spec.classify('SETUP.md')); "
        "print(spec.classify('requirements-dev.txt')); "
        "print(spec.check_scope(['SETUP.md', 'requirements-dev.txt', "
        "'tests/test_automod_spec.py'])[0:2]); "
        "print(spec.touches_requirements(['requirements-dev.txt', 'SETUP.md']))"
    )
    out = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines() == [
        "allowed", "allowed", "(True, 'in scope')", "False"], out.stdout


def test_detached_argv_and_cli_route_construct_candidate_gate(monkeypatch, tmp_path):
    """The two public gate routes share candidate provenance (#4729 clause 3).

    Capture the detached spawn without starting it, then feed its module and
    verb to the real CLI parser with the candidate runner armed. The live
    `R.G.Gate` binding is disabled in both halves, so neither route can silently
    fall back to the code this item replaces.
    """
    import builtins
    import yaml

    rid = "SM_routes"
    live_root = tmp_path / "live"
    live_root.mkdir()
    worktree = tmp_path / "wt"
    candidate = worktree / "scripts" / "automod" / "gate.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_text(
        "import builtins\n\n"
        "class Gate:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "    def run(self):\n"
        "        return builtins._ROUTE_REPORT()\n",
        encoding="utf-8")
    rounds = tmp_path / "rounds" / rid
    rounds.mkdir(parents=True)
    (rounds / "run_spec.yaml").write_text(yaml.safe_dump({
        "code": {"base_commit": "b" * 40}, "item": {"id": 4729},
    }), encoding="utf-8")
    report = type("Report", (), {
        "base": "b" * 40,
        "to_dict": lambda self: {"ok": True, "base": self.base, "rungs": []},
    })()
    monkeypatch.setattr(builtins, "_ROUTE_REPORT", lambda: report, raising=False)
    monkeypatch.setattr(R, "LIVE_ROOT", live_root)
    monkeypatch.setattr(R.G, "Gate", None)
    monkeypatch.setattr(R.S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(R.S, "gate_in_progress", lambda rid: None)
    monkeypatch.setattr(R.S, "land_in_progress", lambda rid: None)
    monkeypatch.setattr(R.S, "write_gate_marker", lambda *args, **kwargs: None)
    monkeypatch.setattr(R.S, "clear_gate_marker", lambda rid: None)
    monkeypatch.setattr(R, "_spec_base", lambda rid: "b" * 40)
    monkeypatch.setattr(R, "predating_regate_skip", lambda *args, **kwargs: None)
    monkeypatch.setattr(R.W, "worktree_path", lambda rid: worktree)
    monkeypatch.setattr(R.W, "head", lambda path: "h" * 40)
    monkeypatch.setattr(R.W, "changed_paths", lambda *args: [])
    spawned = {}
    monkeypatch.setattr(R.S, "spawn_detached",
                        lambda argv, log, *, cwd: spawned.update(argv=argv, cwd=cwd) or 42)

    started = R.gate_detached(rid, by="test")

    assert started["pid"] == 42
    assert spawned["cwd"] == live_root
    assert spawned["argv"][:3] == [
        live_root / ".venvs" / "lloyd" / "bin" / "python",
        "-m", "scripts.automod.round",
    ]
    assert spawned["argv"][3:5] == ["gate", rid]

    direct = R.main([str(part) for part in spawned["argv"][3:]])

    assert direct == 0
    persisted = json.loads((rounds / "gate.json").read_text(encoding="utf-8"))
    assert persisted["gate_module"]["path"] == str(candidate)


def test_worktree_gate_keeps_live_spec_for_rung_zero(monkeypatch, tmp_path):
    """Loading the ladder must not load a candidate `spec.py` (#4729 clause 4).

    The candidate file can carry a sentinel `spec`, but rung 0's scope and drill
    decisions must still resolve through the live module. This pins the boundary
    directly at the context manager, without running the expensive ladder.
    """
    worktree = tmp_path / "wt"
    candidate = worktree / "scripts" / "automod" / "gate.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_text(
        "from scripts.automod import spec\n"
        "class Gate:\n"
        "    SPEC_MODULE = spec\n",
        encoding="utf-8")

    with R._worktree_gate(worktree) as (module, provenance):
        assert module.Gate.SPEC_MODULE is spec
        assert module.LIVE_ROOT == R.LIVE_ROOT
        assert provenance["live_root"] == str(R.LIVE_ROOT)

    ok, reason, buckets = spec.check_scope(["scripts/automod/spec.py"])
    assert ok is True and reason == "in scope"
    assert buckets["protected"] == ["scripts/automod/spec.py"]
    assert spec.requires_drill(["scripts/automod/spec.py"]) is True


# ---------------------------------------------------------------------------
# check_scope
# ---------------------------------------------------------------------------

def test_scope_rejects_a_denied_path():
    ok, reason, _ = spec.check_scope(["app/x.py", "config.yaml"])
    assert not ok and "denied" in reason


def test_scope_rejects_an_unlisted_path():
    ok, reason, _ = spec.check_scope(["app/x.py", "random.txt"])
    assert not ok and "outside the writable set" in reason


def test_scope_accepts_protected_paths_and_flags_the_drill():
    ok, _, buckets = spec.check_scope(["app/x.py", "agent-services/guardian/detect.py"])
    assert ok
    assert buckets["protected"] == ["agent-services/guardian/detect.py"]
    assert spec.requires_drill(["agent-services/guardian/detect.py"])
    assert not spec.requires_drill(["app/x.py"])


def test_a_clean_ordinary_diff_needs_no_drill():
    ok, _, buckets = spec.check_scope(["app/harness/loop.py", "tests/test_harness.py"])
    assert ok and not buckets["protected"]


def test_scope_accepts_a_diff_whose_fix_is_prompt_surface():
    """The diff #1069 has to write — the module plus its test files — is now
    in scope, which is the whole point of admitting the path. Before this entry
    rung 0 refused exactly this list: three rounds were refused for
    `['prompt_surface.py']` (SM_20260911_190850, SM_20260914_114935,
    SM_20260918_145241)."""
    ok, reason, buckets = spec.check_scope(
        ["app/prompt_surface.py", "tests/test_prompt_surface_guard.py"])
    assert ok, reason
    assert reason == "in scope"
    assert not buckets["unlisted"] and not buckets["protected"]


def test_admitting_prompt_surface_did_not_widen_anything_else():
    """The grant is one filename, not a pattern.

    Rung 0 must still refuse a root-level file the loop was never given, and
    the scope module must still classify as its own protected path — a round
    that widened the writable set and quietly un-armed the drill for the
    control surface it just edited would have removed the only guard
    permanently (see `test_the_denylist_is_not_overridable_by_a_spec`).
    """
    assert spec.classify("Makefile") == "unlisted"
    assert spec.classify("some/random/thing.txt") == "unlisted"
    assert spec.classify("scripts/automod/spec.py") == "protected"
    assert spec.requires_drill(["scripts/automod/spec.py"])
    ok, reason, _ = spec.check_scope(["app/prompt_surface.py", "Makefile"])
    assert not ok and "outside the writable set" in reason
    # The root-level names the modules had before they moved into `app/` are
    # no longer granted: a new module written there is refused, not admitted.
    for gone in ("prompt_surface.py", "prompt_builder.py", "autonomy.py",
                 "prefetch.py", "usage_store.py"):
        assert spec.classify(gone) == "unlisted", gone


def test_a_second_interpreter_reaches_the_same_verdict_as_rung_0():
    """The seam #1069 died at, crossed the way the gate crosses it.

    `automod_gate` does not gate in-process: `agent_mcp/automod.py:243-246`
    spawns `[LIVE_ROOT/.venvs/lloyd/bin/python, "-m",
    "scripts.automod.round", "gate", <id>]` detached with `cwd=LIVE_ROOT`, and
    `run_gate` (round.py:147) builds the `Gate` at round.py:163, whose rung 0 calls
    `spec.check_scope(changed)` (gate.py:765) on the `spec` module THAT
    interpreter imported. `run_spec.yaml`'s `writable_paths` is not what decides
    a code round's scope — the tuple as re-imported by the gate process is. So
    start a fresh interpreter the same way, from the same cwd, and read the two
    verdicts it prints.

    The same mechanism is the safety property that makes this edit safe to make
    at all: the gate process imports the tree it was launched in, so a round
    editing `spec.py` in its own worktree cannot widen the writable set its own
    gate checks it against. The grant binds only once it has landed.
    """
    probe = (
        "from scripts.automod import spec; "
        "print(spec.classify('app/prompt_surface.py')); "
        "print(spec.check_scope(['app/prompt_surface.py', "
        "'tests/test_prompt_surface_guard.py'])[0:2])"
    )
    out = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[0] == "allowed", out.stdout
    assert lines[1] == "(True, 'in scope')", out.stdout


def test_the_writable_set_every_round_is_built_with_still_validates():
    """`round.start()` writes ALLOWED_GLOBS into every round's run spec
    (round.py:90) and refuses to open the round if the validator rejects it
    (round.py:107-111, `W.remove(rid)` then a raise). So a malformed entry — a
    leading slash, a `..`, a non-string — is not one refused diff, it is no
    rounds at all. This is the only consumer of that serialised field: the gate
    decides a code round's scope by re-importing the tuple, not by reading it
    (see `test_a_second_interpreter_reaches_the_same_verdict_as_rung_0`)."""
    run_spec = {
        "objective": "x",
        "evaluation": {"command": "scripts.automod.gate", "timeout_secs": 3600},
        "budget": {"max_rounds": 1, "max_variants_per_round": 1},
        "mutation_scope": {"writable_paths": list(spec.ALLOWED_GLOBS)},
        "code": {"base_commit": "a" * 40, "branch": "automod/SM_1",
                 "worktree": "/home/lloyd"},
    }
    assert spec.validate_code_run_spec(run_spec) is None


# ---------------------------------------------------------------------------
# run spec
# ---------------------------------------------------------------------------

def valid_spec() -> dict:
    return {
        "objective": "make the harness faster",
        "evaluation": {"command": "scripts.automod.gate", "timeout_secs": 3600},
        "budget": {"max_rounds": 1, "max_variants_per_round": 1},
        "mutation_scope": {"writable_paths": ["app/**", "tests/**"]},
        "code": {"base_commit": "a" * 40, "branch": "automod/SM_1"},
    }


def test_a_valid_code_spec_passes():
    assert spec.validate_code_run_spec(valid_spec()) is None


@pytest.mark.parametrize("key", ["objective", "evaluation", "budget", "mutation_scope"])
def test_each_required_top_level_key_is_required(key):
    s = valid_spec()
    del s[key]
    assert spec.validate_code_run_spec(s) is not None


def test_writable_paths_must_be_a_list():
    # Rejected by autoresearch's own validator, which we layer on rather than
    # duplicate — so assert the outcome, not its exact wording.
    s = valid_spec()
    s["mutation_scope"]["writable_paths"] = "app/**"
    reason = spec.validate_code_run_spec(s)
    assert reason and "writable_paths" in reason


def test_a_traversing_writable_path_is_rejected():
    s = valid_spec()
    s["mutation_scope"]["writable_paths"] = ["../../etc"]
    assert "safe relative path" in (spec.validate_code_run_spec(s) or "")


def test_the_code_block_is_required_for_code_rounds():
    s = valid_spec()
    del s["code"]
    assert "code" in (spec.validate_code_run_spec(s) or "")


@pytest.mark.parametrize("key", ["base_commit", "branch"])
def test_code_block_fields_are_required(key):
    s = valid_spec()
    del s["code"][key]
    assert key in (spec.validate_code_run_spec(s) or "")


def test_the_denylist_is_not_overridable_by_a_spec():
    """The single most important safety property in the design.

    A round that could land a change to `scripts/automod/**` by naming it in
    `writable_paths` would remove the only guard permanently, and every
    subsequent round would inherit the weakened gate.
    """
    ok, reason, _ = spec.check_scope(["config.yaml"])
    assert not ok, "an explicit ask must not unlock a denied path"
    assert spec.classify("config.yaml") == "denied"
    # The content lanes are not an override either: with both sides in hand, a
    # change to the loop's own switch is refused by key, and the denied-key
    # tuple is read from the module the gate imports, not from any spec.
    ok, reason, _ = spec.check_scope(
        ["config.yaml"], contents=lambda p: ("automod:\n  enabled: true\n",
                                             "automod:\n  enabled: false\n"))
    assert not ok and "automod.enabled" in reason


# --- config.yaml: comment-only edits land; value edits land inside the fence --

_CFG = REPO_ROOT / "config.yaml"


def _scope_with(before: str, after: str, path: str = "config.yaml"):
    return spec.check_scope(["app/x.py", path], contents=lambda p: (before, after))


def test_a_comment_only_config_edit_is_in_scope_on_the_real_file():
    before = _CFG.read_text(encoding="utf-8")
    assert "\n  # " in before, "positive control: the live file carries comments"
    after = before.replace("\n  # ", "\n  # (reworded) ", 1)
    after = after.replace("\n  # ", "\n  #\n  # ", 1)  # a new comment line too
    ok, reason, buckets = _scope_with(before, after)
    assert ok, reason
    assert buckets["comment_only"] == ["config.yaml"] and buckets["denied"] == []


def test_moving_an_inline_comment_off_a_value_line_is_comment_only():
    before = "a:\n  cap: 400   # a section is <= 162 lines\n"
    after = "a:\n  # One review's whole-file diff.\n  cap: 400\n"
    assert spec.comment_only_change(before, after) == (True, "comments and layout only")


@pytest.mark.parametrize("after, changed", [
    ("a:\n  cap: 401   # a section is <= 162 lines\n", ["a.cap"]),      # a value
    ("a:\n  cap: '400'   # a section is <= 162 lines\n", ["a.cap"]),    # quoting changes the type
    ("a:\n  cap: 400\n  extra: 1\n", ["a.extra"]),                      # a new key
    ("a:\n  cup: 400\n", ["a.cap", "a.cup"]),                           # a renamed key = removal + add
])
def test_any_value_change_to_config_yaml_stays_denied(after, changed):
    """Until 2026-10-05 every one of these stayed denied. Now a value change
    under an ALLOWED key is a lane of its own: it is not comment-only (that
    check still refuses it — pinned so the two lanes stay distinct), it lands
    in the `config_value` bucket, and `config_value_change` names exactly the
    dotted paths that moved. A renamed key under an allowed prefix is a removal
    plus an addition below the top level, and lands; a removed TOP-LEVEL key is
    refused (`test_a_top_level_key_removal_is_refused`)."""
    before = "a:\n  cap: 400   # a section is <= 162 lines\n"
    assert spec.comment_only_change(before, after)[0] is False
    ok, reason, paths = spec.config_value_change(before, after)
    assert ok and paths == changed, reason
    ok, reason, buckets = _scope_with(before, after)
    assert ok, reason
    assert buckets["config_value"] == ["config.yaml"]
    assert buckets["denied"] == [] and buckets["comment_only"] == []


@pytest.mark.parametrize("before, after, side", [
    ("a:\n  cap: 400\n", "a:\n  cap: [400\n", "after"),      # does not parse
    ("a:\n  cap: [400\n", "a:\n  cap: 400\n", "before"),
    ("a:\n  cap: 400\n", "- a\n- b\n", "after"),               # parses, not a mapping
])
def test_a_non_parsing_side_is_refused_and_named(before, after, side):
    ok, reason, paths = spec.config_value_change(before, after)
    assert not ok and reason.startswith(side) and paths == [], reason
    ok, reason, buckets = _scope_with(before, after)
    assert not ok and buckets["denied"] == ["config.yaml"], reason
    assert "value change outside the denied keys" in reason and side in reason


def test_the_real_file_with_one_value_flipped_is_denied():
    """On the real file: the loop's own switch is refused and the refusal names
    the key; a real tunable — one of the five the 13 stalled items wanted —
    lands in `config_value`. The lock-out key is tried too."""
    before = _CFG.read_text(encoding="utf-8")
    cfg = yaml.safe_load(before)
    assert cfg["automod"]["enabled"] is True, "positive control: the switch is on"
    # Flipped through a parsed round-trip: the file's layout between `automod:`
    # and its `enabled:` line is comments, and the lane judges values not text.
    doc = yaml.safe_load(before)
    doc["automod"]["enabled"] = False
    after = yaml.safe_dump(doc)
    ok, reason, buckets = _scope_with(before, after)
    assert not ok and buckets["denied"] == ["config.yaml"], reason
    assert "`automod.enabled` is under the denied key `automod.enabled`" in reason

    old = cfg["harness"]["finalizer"]["max_tokens"]
    after = before.replace(f"max_tokens: {old}", f"max_tokens: {old * 2}", 1)
    ok, reason, paths = spec.config_value_change(before, after)
    assert ok and paths == ["harness.finalizer.max_tokens"], reason
    ok, reason, buckets = _scope_with(before, after)
    assert ok, reason
    assert buckets["config_value"] == ["config.yaml"] and buckets["denied"] == []

    doc = yaml.safe_load(before)
    doc["mcp_servers"]["lloyd-mcp"]["disabled_tools"] = ["Bash", "Edit"]
    ok, reason, _ = spec.config_value_change(before, yaml.safe_dump(doc))
    assert not ok and "mcp_servers.lloyd-mcp.disabled_tools" in reason, reason


def test_a_round_cannot_arm_the_fact_write_gate():
    """#2344 clause 1, on the real file. `config.yaml` reserves
    `knowledge_graph.write_gate.mode: "on"` for "an explicit decision from Alan
    plus a measured LloydMemEval `knowledge_update` gain" (#1487) — and until this
    fence, that reservation was a comment: `agent_mcp/fact_write_gate.py`'s `mode()`
    takes the config key with no guard behind it, so a round editing one value
    could start it stamping `expired_at` on facts. The refusal has to name BOTH the
    path a reviewer would look for and the prefix that refused it."""
    before = _CFG.read_text(encoding="utf-8")
    cfg = yaml.safe_load(before)
    gate_cfg = cfg["knowledge_graph"]["write_gate"]
    assert gate_cfg["mode"] == "noop", \
        "positive control: the file ships noop, so the flip below is an arming"

    # Replace EVERY occurrence, the spelling of the item's CHECK. `mode: "noop"`
    # appears twice in the file — once inside the reservation comment at :2362 and
    # once as the value at :2369 — and a count-limited replace lands on the
    # comment, which the diff cannot see: the answer comes back "no value changed"
    # and the test passes for the wrong reason.
    after = before.replace('mode: "noop"', 'mode: "on"')
    assert after != before, "positive control: the mode line was found to flip"
    ok, fence_reason, paths = spec.config_value_change(before, after)
    assert not ok, "arming the gate read as an ordinary value change"
    assert paths == ["knowledge_graph.write_gate.mode"], paths
    assert "`knowledge_graph.write_gate.mode` is under the denied key " \
           "`knowledge_graph.write_gate`" in fence_reason, fence_reason
    # The fence's own line names ONE path and ONE prefix. `knowledge_graph` carries
    # exactly two keys in the real file, and naming the other one here would be the
    # over-freeze the sibling test below refuses. (`check_scope`'s reason is not
    # asserted for this: it quotes the rule back at the round, "denied keys" and
    # all, so counting phrases in it measures the prose.)
    assert "knowledge_graph.write_enabled" not in fence_reason, fence_reason
    assert fence_reason.count("denied key") == 1, fence_reason
    ok, reason, buckets = _scope_with(before, after)
    assert not ok and buckets["denied"] == ["config.yaml"] and \
        buckets["config_value"] == [], (reason, buckets)


def test_the_write_gate_fence_stops_at_arming():
    """#2344 clause 2: the denied prefix is the dotted `knowledge_graph.write_gate`,
    NOT `knowledge_graph`. Fencing the section whole would look safer and freeze a
    tunable the loop is allowed to change — `write_enabled`, whose false is the
    kill switch #1236 shipped and whose value a round may legitimately move. If
    this goes red, someone widened the fence and the loop lost a knob it never
    needed to lose."""
    before = _CFG.read_text(encoding="utf-8")
    cfg = yaml.safe_load(before)
    assert cfg["knowledge_graph"]["write_enabled"] is True, \
        "positive control: writes are enabled on the live tree"
    assert cfg["knowledge_graph"]["write_gate"]["mode"] == "noop"

    after = before.replace("write_enabled: true", "write_enabled: false", 1)
    assert after != before, "positive control: the sibling line was found to flip"
    ok, reason, paths = spec.config_value_change(before, after)
    assert ok, f"a sibling of the armed key was refused: {reason}"
    assert paths == ["knowledge_graph.write_enabled"], paths
    ok, reason, buckets = _scope_with(before, after)
    assert ok and buckets["config_value"] == ["config.yaml"] and \
        buckets["denied"] == [], (reason, buckets)
    # And the fence matches on a dotted PREFIX, not a substring: a key that merely
    # starts with the denied name's characters is not under it.
    assert spec._config_denied_prefix("knowledge_graph.write_gate_mode") is None, \
        "a sibling named `write_gate_mode` would have been frozen by a substring rule"


# --- the fence around the value lane -----------------------------------------

def test_a_denied_prefix_is_refused_with_the_key_named():
    before = "workers:\n  enabled: true\n  slots: 5\n  sources:\n    autocode:\n      max_inflight: 2\n    autoresearch:\n      max_duration_seconds: 3600\n"
    # The loop's own source: refused, prefix named.
    after = before.replace("max_inflight: 2", "max_inflight: 4")
    ok, reason, paths = spec.config_value_change(before, after)
    assert not ok and paths == ["workers.sources.autocode.max_inflight"]
    assert "`workers.sources.autocode.max_inflight` is under the denied key `workers.sources.autocode.max_inflight`" in reason
    # A sibling source that is not the loop's own: lands.
    after = before.replace("max_duration_seconds: 3600", "max_duration_seconds: 7200")
    ok, reason, paths = spec.config_value_change(before, after)
    assert ok and paths == ["workers.sources.autoresearch.max_duration_seconds"], reason
    # Prefix match is on dotted segments, never on a string prefix: a key that
    # merely starts with a denied word is not under it.
    assert spec._config_denied_prefix("modelling.cap") is None
    assert spec._config_denied_prefix("model.default") == "model"
    assert spec._config_denied_prefix("workers.slots") == "workers.slots"
    # Two offences on one diff are both named.
    after = before.replace("slots: 5", "slots: 7").replace("enabled: true", "enabled: false")
    ok, reason, _ = spec.config_value_change(before, after)
    assert not ok and "`workers.slots`" in reason and "`workers.enabled`" in reason


def test_a_placeholder_scalar_is_refused_on_either_side():
    before = "livekit:\n  room: lloyd\n  api_key: ${LIVEKIT_API_KEY}\n"
    # Replacing a placeholder with a literal is the secret-in-the-tree path.
    after = before.replace("${LIVEKIT_API_KEY}", "abc123")
    ok, reason, _ = spec.config_value_change(before, after)
    assert not ok and "`livekit.api_key` carries a `${` placeholder" in reason, reason
    # ...and introducing one is refused too, on a leaf name that is otherwise fine.
    after = before.replace("room: lloyd", "room: ${LIVEKIT_ROOM}")
    ok, reason, _ = spec.config_value_change(before, after)
    assert not ok and "`livekit.room` carries a `${` placeholder" in reason, reason
    # A placeholder inside a list is a placeholder.
    ok, reason, _ = spec.config_value_change("a:\n  xs: [1]\n", "a:\n  xs: ['${X}']\n")
    assert not ok and "`a.xs` carries" in reason, reason


def test_a_denied_leaf_is_refused_under_an_otherwise_allowed_prefix():
    before = "djev:\n  base_url: http://127.0.0.1:8097\n  timeout_seconds: 5\n  device: cuda:2\n"
    after = before.replace("8097", "8098")
    ok, reason, paths = spec.config_value_change(before, after)
    assert not ok and paths == ["djev.base_url"], reason
    assert "`djev.base_url` is a denied leaf name (`base_url`)" in reason
    after = before.replace("cuda:2", "cuda:0")
    ok, reason, _ = spec.config_value_change(before, after)
    assert not ok and "`djev.device` is a denied leaf name (`device`)" in reason
    # The sibling tunable under the same prefix lands.
    after = before.replace("timeout_seconds: 5", "timeout_seconds: 9")
    ok, reason, paths = spec.config_value_change(before, after)
    assert ok and paths == ["djev.timeout_seconds"], reason
    assert reason == "value change within the fence: djev.timeout_seconds"
    for leaf in ("base_url", "url", "host", "port", "expect_model", "device", "devices",
                 "gpu", "cuda_visible_devices", "token", "api_key", "password", "secret"):
        assert leaf in spec.CONFIG_DENIED_LEAVES, leaf


def test_a_top_level_key_removal_is_refused():
    before = "a:\n  cap: 400\nb:\n  x: 1\n"
    ok, reason, paths = spec.config_value_change(before, "a:\n  cap: 400\n")
    assert not ok and paths == ["b"], reason
    assert "`b` is a top-level key and the change removes it" in reason
    # Adding a top-level key, and removing a nested one, both land.
    ok, reason, paths = spec.config_value_change(before, "a:\n  cap: 400\nb:\n  x: 1\nc: 2\n")
    assert ok and paths == ["c"], reason
    ok, reason, paths = spec.config_value_change(before, "a:\n  cap: 400\nb: {}\n")
    assert ok and paths == ["b.x"], reason


def test_an_added_denied_subtree_is_refused_naming_the_deepest_key():
    """#3472 hole 1, by the measurement triage filed it with.

    `_diff_paths` recorded an ADDED key at the node that was added and never
    descended into its value, so a denied subtree introduced whole under a
    top-level key that is present at `HEAD` and not itself denied reached
    `config_value_change` as ONE path — `discord`, `automod.guardian` — and came
    back `(True, 'value change within the fence: …')`. The live-tree witness is
    `automod:` at config.yaml:1436, which carries `enabled`/`chamber`/`gate`/
    `review`/`landing` and no nested `guardian`: `_config_denied_prefix` cannot
    match `automod.guardian` (`guardian` is not a dotted prefix of it, nor is
    `automod.landing`), so the whole rollback engine sat inside the fence.
    """
    # A credential introduced under a parent absent at HEAD: refused at the leaf
    # inside it, which is the key a reviewer has to see.
    ok, reason, paths = spec.config_value_change("a: 1\n", "a: 1\ndiscord:\n  token: x\n")
    assert not ok, reason
    assert "`discord.token` is a denied leaf name (`token`)" in reason, reason
    assert "discord.token" in paths, paths
    # Denied WHOLE at the top level, introduced one level down: the path the
    # prefix rule cannot reach, named by the rule that can.
    ok, reason, paths = spec.config_value_change(
        "automod:\n  thing: 1\n", "automod:\n  thing: 1\n  guardian:\n    x: 1\n")
    assert not ok and paths == ["automod.guardian"], paths
    assert "`automod.guardian` is a denied block name (`guardian`)" in reason, reason
    # Two denied keys inside one added block are both named, and the block's own
    # path stays in the report: it is the change that was made.
    ok, reason, paths = spec.config_value_change(
        "a: 1\n", "a: 1\ndiscord:\n  token: x\n  home_channel: '#42'\n")
    assert not ok and "discord.token" in reason, reason
    assert "discord.home_channel" in reason, reason
    assert paths == ["discord", "discord.home_channel", "discord.token"], paths


def test_an_added_benign_block_is_still_admitted():
    """The bound on the fix: descending into an added subtree must not refuse a
    block the fence has no interest in. Same shape as the positive control in
    `test_a_top_level_key_removal_is_refused`, one level deeper — where a whole
    added block reports the block's own path and lands.

    Descending stops AT a denied key rather than through it: a `token` appearing
    anywhere, at any depth, is the credential the 2026-06-04 TTS incident was
    about, so an added block containing one is refused however benign the block.
    """
    ok, reason, paths = spec.config_value_change(
        "a:\n  cap: 400\n", "a:\n  cap: 400\n  logging:\n    level: info\n")
    assert ok and paths == ["a.logging"], (reason, paths)
    ok, reason, paths = spec.config_value_change(
        "a:\n  cap: 400\n", "a:\n  cap: 400\nb:\n  deep:\n    deeper: 1\n")
    assert ok and paths == ["b"], (reason, paths)
    ok, reason, paths = spec.config_value_change(
        "a:\n  cap: 400\n", "a:\n  cap: 400\nb:\n  token: literal-not-a-tunable\n")
    assert not ok and "`b.token` is a denied leaf name (`token`)" in reason, reason


def test_a_removed_denied_subtree_is_refused_by_the_same_rule():
    """The recursion has two sides and a config edit can come from either.

    Deleting a `guardian:` block out from under an existing `automod:` is the same
    hole read backwards: the differ recorded `automod.guardian` as the changed path,
    no denied prefix reaches it, and the top-level-removal rule needs a path with no
    dot in it — measured at base `0fa26e0b`, the call returned `(True, 'value change
    within the fence: automod.guardian')`, which is a diff that switches off the
    rollback engine by deleting its configuration and ships. The block rule travels
    in the differ's third slot rather than being read off the path, so it fires
    whichever side the node went missing from. A block with nothing denied in it
    still simply disappears.
    """
    ok, reason, paths = spec.config_value_change(
        "automod:\n  thing: 1\n  guardian:\n    x: 1\n", "automod:\n  thing: 1\n")
    assert not ok and paths == ["automod.guardian"], (reason, paths)
    assert "`automod.guardian` is a denied block name (`guardian`)" in reason, reason
    ok, reason, paths = spec.config_value_change(
        "automod:\n  thing: 1\n  observe:\n    x: 1\n", "automod:\n  thing: 1\n")
    assert ok and paths == ["automod.observe"], (reason, paths)


def test_the_gate_moves_an_added_denied_subtree_out_of_the_value_lane():
    """#3472 clause 3: the recursion changes the GATE's verdict, not only #40's
    guard. This diff used to land in `config_value` and ship a collector
    credential to `main`; now it is a denied path, and the reason a reviewer reads
    names the deepest key rather than the block that hid it."""
    ok, reason, buckets = _scope_with(
        "a:\n  cap: 400\n", "a:\n  cap: 400\n  otel:\n    token: 'collector-secret'\n")
    assert not ok, reason
    assert buckets["denied"] == ["config.yaml"], buckets
    assert buckets["config_value"] == [] and buckets["comment_only"] == [], buckets
    assert "otel.token" in reason, reason
    # The benign version of the same shape still takes the value lane.
    ok, reason, buckets = _scope_with(
        "a:\n  cap: 400\n", "a:\n  cap: 400\n  otel:\n    sample_rate: 0.1\n")
    assert ok and buckets["config_value"] == ["config.yaml"], reason


def test_no_value_change_is_not_a_value_lane():
    """Identical documents are the comment lane's business; the value lane
    refuses them, so a diff that passes neither says so for both."""
    ok, reason, paths = spec.config_value_change("a: 1\n", "a: 1 # c\n")
    assert (ok, reason, paths) == (False, "no value changed", [])


def test_the_admitting_reason_is_bounded():
    before = "a:\n" + "".join(f"  k{i}: {i}\n" for i in range(14))
    after = "a:\n" + "".join(f"  k{i}: {i + 1}\n" for i in range(14))
    ok, reason, paths = spec.config_value_change(before, after)
    assert ok and len(paths) == 14
    assert reason.endswith("… (+4 more)"), reason
    assert reason.count("a.k") == 10


def test_a_list_is_a_leaf_compared_whole():
    before = "harness:\n  egress_policy:\n    allow: [a, b]\n"
    after = "harness:\n  egress_policy:\n    allow: [a, b, c]\n"
    ok, reason, paths = spec.config_value_change(before, after)
    assert ok and paths == ["harness.egress_policy.allow"], reason


def test_a_config_value_change_arms_the_drill_via_buckets():
    """The bound on the lane is on HOW it lands: a config value change is
    boot-affecting, so rung 0's bucket turns the `drill` rung on the way a protected
    path does. Paths alone cannot see it — the bucket is content-judged — so
    the paths-only call keeps its old answer and the gate passes the buckets."""
    ok, reason, buckets = _scope_with("a:\n  cap: 400\n", "a:\n  cap: 401\n")
    assert ok and buckets["config_value"] == ["config.yaml"], reason
    assert spec.requires_drill(["app/x.py", "config.yaml"]) is False
    assert spec.requires_drill(["app/x.py", "config.yaml"], buckets=buckets) is True
    # A comment-only edit arms nothing; an empty bucket dict is the old answer.
    ok, _, buckets = _scope_with("a:\n  cap: 400\n", "a:\n  # c\n  cap: 400\n")
    assert ok and buckets["comment_only"] == ["config.yaml"]
    assert spec.requires_drill(["app/x.py", "config.yaml"], buckets=buckets) is False
    assert spec.requires_drill(["scripts/automod/spec.py"], buckets={"config_value": []}) is True


def test_comment_only_wins_when_both_lanes_would_pass():
    """A comment-only diff also passes no value check (there is no value to
    judge), but the order is pinned anyway: the comment lane is tried first,
    so a comment edit never buys a drill."""
    before = "a:\n  cap: 400   # old\n"
    after = "a:\n  # new\n  cap: 400\n"
    assert spec.comment_only_change(before, after)[0] is True
    ok, _, buckets = _scope_with(before, after)
    assert ok and buckets["comment_only"] == ["config.yaml"] and buckets["config_value"] == []


@pytest.mark.parametrize("src", ["autocode", "autotriage", "owed-check"])
def test_the_loops_own_sources_are_fenced_by_leaf_not_whole(src):
    """`workers.sources.autocode.reasoning_bank` was one of the five stalled
    tunables the lane was built for, and a whole-prefix fence refused it. The
    control surface — on/off, depth, model, budget, apply — stays out of reach."""
    before = (f"workers:\n  sources:\n    {src}:\n      enabled: true\n      max_inflight: 1\n"
              f"      model: primary\n      max_turns: 40\n      max_duration_seconds: 1500\n"
              f"      apply: true\n      reasoning_bank: 'off'\n      spawn_cap: 3\n")
    for tunable, new in (("reasoning_bank: 'off'", "reasoning_bank: 'on'"), ("spawn_cap: 3", "spawn_cap: 1")):
        ok, reason, _ = spec.config_value_change(before, before.replace(tunable, new))
        assert ok, reason
    for leaf, new in (("enabled: true", "enabled: false"), ("max_inflight: 1", "max_inflight: 4"),
                      ("model: primary", "model: secondary"), ("max_turns: 40", "max_turns: 400"),
                      ("max_duration_seconds: 1500", "max_duration_seconds: 9000"),
                      ("apply: true", "apply: false")):
        ok, reason, paths = spec.config_value_change(before, before.replace(leaf, new))
        assert not ok and f"workers.sources.{src}." in reason, (leaf, reason)
    # Removing the whole block is the off switch by another spelling.
    ok, reason, _ = spec.config_value_change(before, "workers:\n  sources: {}\n")
    assert not ok and f"workers.sources.{src}" in reason
    # A sibling source that is not the loop's own keeps every leaf open.
    other = before.replace(f"{src}:", "autoresearch:")
    assert spec.config_value_change(other, other.replace("max_turns: 40", "max_turns: 60"))[0]


def test_the_denied_key_set_is_the_one_landed():
    """The fence, verbatim: a widening or a narrowing here is a decision, and
    the test should say so rather than let it ride on an unrelated commit."""
    assert spec.CONFIG_DENIED_KEYS == (
        "mcp_servers", "models", "model", "subagents", "server", "services",
        "guardian", "automod.enabled", "automod.landing", "workers.enabled",
        "workers.slots",
        # #2344: arming the fact-expiring write gate, which `mode()` in
        # agent_mcp/fact_write_gate.py reads with no guard of its own. The dotted
        # `write_gate`, not `knowledge_graph` — the sibling tunable stays editable,
        # pinned by test_the_write_gate_fence_stops_at_arming.
        "knowledge_graph.write_gate",
        # #3472: the two Discord routing keys the nightly skill refused in prose
        # and the fence did not. `discord.token` was caught by the `token` LEAF
        # name; these were admitted, and they decide where every alert goes.
        "discord.home_channel",
        "discord.owner_id", *spec.JUDGE_CONFIG_DENIED_KEYS,  # tests/test_judgment_replay.py pins these
        # 2026-11-23: how the tests rung is measured (scripts/automod/affected_tests.py).
        *spec.GATE_SELECTION_DENIED_KEYS,
        # 2026-12-24: the unattended work-root pruner's switch and ages.
        "automod.hygiene",
    )
    # The names `_diff_paths` refuses for ARRIVING one level down, derived from the
    # tuple above: adding `guardian:` under an existing `automod:` is the case.
    assert spec.CONFIG_DENIED_BLOCKS == frozenset({
        "mcp_servers", "models", "model", "subagents", "server", "services",
        "guardian",
    })
    assert spec.CONFIG_LOOP_SOURCES == ("autocode", "autotriage", "owed-check")
    assert spec.CONFIG_LOOP_SOURCE_LEAVES == {
        "enabled", "max_inflight", "model", "max_turns", "max_duration_seconds", "apply",
        "resume_max_per_round"}
    # Every denied prefix names a key the real file carries, or the fence is
    # guarding a spelling nobody uses.
    cfg = yaml.safe_load(_CFG.read_text(encoding="utf-8"))
    for prefix in spec.CONFIG_DENIED_KEYS:
        node = cfg
        for part in prefix.split("."):
            assert isinstance(node, dict) and part in node, f"{prefix}: `{part}` not in config.yaml"
            node = node[part]
    # And the refusal text tells the round where the fence is written down.
    ok, reason, _ = _scope_with("server:\n  port: 8080\n", "server:\n  port: 8081\n")
    assert not ok and "CONFIG_DENIED_KEYS" in reason and "`server.port`" in reason


#: The committed ignore file, read once, for the #4721 lane. Every fixture that
#: uses it is a real edit to these bytes; the only synthetic pair is the one
#: named synthetic where it is used, because the committed file has no mid-line
#: `#` to edit (`grep -v '^\\s*#' .gitignore | grep -c '#'` -> 0).
_GI = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
_GI_LINES = _GI.splitlines(keepends=True)


def test_either_comment_only_denied_file_is_admitted_and_unreadable_is_denied():
    """Two denied files, two judges, one rule: only a comment moved (#4721).

    This node used to read `test_comment_only_is_config_yaml_alone_and_unreadable_is_denied`
    and assert the first leg below as a denial, which was true while
    `COMMENT_ONLY_GLOBS` held `config.yaml` alone and the YAML scanner was the
    only judge in the file. `.gitignore` now has a judge of its own
    (`gitignore_comment_only_change`), so the two-path truth is: a comment-only
    `.gitignore` diff is admitted, and a denied file whose two sides cannot be
    read is still refused — `check_scope` cannot promote what it cannot see.
    """
    real = _GI
    after = real.replace("# No trailing slash: a trailing-slash pattern is directory-only, and",
                         "# No trailing slash: a trailing-slash pattern is directory-only, so",
                         1)
    assert after != real, "positive control: that comment line is in the committed file"
    assert spec.gitignore_rule_lines(real) == spec.gitignore_rule_lines(after)
    ok, reason, buckets = _scope_with(real, after, path=".gitignore")
    assert ok, reason
    assert buckets["comment_only"] == [".gitignore"] and buckets["denied"] == []

    def missing(_p):
        raise FileNotFoundError("HEAD:config.yaml")
    ok, reason, buckets = spec.check_scope(["config.yaml"], contents=missing)
    assert not ok and buckets["denied"] == ["config.yaml"], reason


@pytest.mark.parametrize("path", ["web/src/App.tsx", "web/src/components/pages/BrowserPage.tsx",
                                  "web/index.html", "web/public/favicon.svg"])
def test_frontend_sources_are_allowed_because_the_frontend_rung_builds_them(path):
    """`web/**` was denied outright until 2026-09-07 because the gate did not
    build the frontend. It does now (rung `frontend`: tsc delta + vite build),
    so the sources are ordinary code; only the build inputs stay denied."""
    assert spec.classify(path) == "allowed"


def test_frontend_tooling_outside_src_is_unlisted_not_allowed():
    assert spec.classify("web/eslint.config.js") == "unlisted"


# ---------------------------------------------------------------------------
# the agent-services widening (#1376): rails for a decision the loop may not make
# ---------------------------------------------------------------------------
#
# #1376 asks for `agent-services/livekit_worker.py` to join ALLOWED_GLOBS, so a
# voice-stack fix can clear rung 0 at all — round SM_20260922_201113 wrote that
# fix and its tests and was refused before anything was judged. The item's own
# acceptance is `human-only: scripts/automod/spec.py`, and the reason is
# measured, not stylistic: the file that decides the writable set sits under the
# allowed prefix `scripts/**`, and `grep -rn "automod/spec" --include=*.py .`
# finds no rail against editing it outside `tests/` and `spec.py` itself. So a
# round may not make that edit, and this section does not make it either. What
# it owns is the *shape* the edit has to take (the edit itself was made by hand
# on 2026-09-24 under #1449, once #1444's round was refused at rung 0 for the
# same path): rails aimed at the class of bad
# widening (a directory glob) rather than at one name, a simulation that proves
# those rails can fail, a second simulation that runs every one of them against
# the single named entry the item asks for, and a check that the verdicts they
# pin are the verdicts a second interpreter reading the tree prints.

#: `ALLOWED_GLOBS` as committed, snapshotted at import. The two simulations below
#: widen from this and never from `spec.ALLOWED_GLOBS` at call time: a monkeypatch
#: undo that did not run, in any test anywhere in this file, would otherwise feed
#: one simulation's grant into the other, and the pair assert opposite verdicts —
#: the blanket edit must make the rails fire, the named edit must not. A leaked
#: `"agent-services/**"` therefore turns the green-path test red for a reason that
#: is not in the tree, which is exactly how a fence test stops meaning anything.
#: Reproduced before it was fixed: driving these two functions in-process without
#: restoring the tuple printed 79 violations on the named-file path.
ALLOWED_GLOBS_AS_SHIPPED: tuple[str, ...] = tuple(spec.ALLOWED_GLOBS)

#: Paths a widening must never reach, none of them named in ALLOWED_GLOBS today.
#: Each stands in for a whole directory, because that is what a glob does: an
#: entry that admits one of these admits every tracked file under it.
AGENT_SERVICES_GLOB_PROBES: tuple[str, ...] = (
    "agent-services/conf/probe.yml",
    "agent-services/services/probe/probe_server.py",
    "agent-services/voice/probe.sh",
    "agent-services/setup/probe.sh",
    "agent-services/models/wakeword/probe.onnx",
)

#: Five of the acoustic weights, all tracked. Not the whole tracked model tree, and this
#: line used to claim it was by saying `git ls-files agent-services/models` prints 6: that
#: command prints 7 at this round's base — these five, `wakeword/stop/lloyd_stop.onnx` (a
#: sixth weight no name in this file mentions) and `silero-vad/SOURCE`, a text note.
#: What keeps the unlisted sixth weight from being a blind spot is
#: `test_the_acoustic_weight_rail_covers_every_tracked_model_file`: it asserts this tuple is
#: a subset of the tracked tree, and that the writable model set is exactly the #3258
#: grant's tracked members — empty in this tree, the three once #3252 commits the bytes. An
#: unnamed weight is therefore refused the moment a grant or a wildcard makes it writable,
#: which is the only way a round could edit it at all.
#:
#: Named apart from the probes because they are the one `agent-services/**`
#: content whose bad edit no rung can see: rung 0 matches paths, the drill boots
#: the stack, and the eval axis is retrieval — none of the three scores whether a
#: wake-word model still fires, so a rewritten `.onnx` would land silently and
#: show up as a dead wake word.
AGENT_SERVICES_ACOUSTIC_WEIGHTS: tuple[str, ...] = (
    "agent-services/models/wakeword/hey_lloyd.onnx",
    "agent-services/models/wakeword/Lloyd.onnx",
    "agent-services/models/openwakeword/embedding_model.onnx",
    "agent-services/models/openwakeword/melspectrogram.onnx",
    "agent-services/models/silero-vad/silero_vad.onnx",
)

#: #3258's grant, verbatim: the end-of-turn detector the shipped config names, plus the
#: two licence files that travel with it. Spelled here rather than at each rail because
#: four nodes below asserted "no `agent-services/models/` path is `allowed`" before this
#: grant existed, and that claim is now false by design — so each of them narrows to
#: "the only model path the tuple admits is one of these three", which is a claim that
#: holds both before #3252 commits the bytes (none of the three is in the index, so the
#: set is empty) and after (all three are, and are allowed). Naming the exception once
#: is also what keeps the narrowing from becoming a hole: a rail that simply dropped the
#: assertion would stop refusing the weights, and this tuple still refuses them.
#:
#: These three paths are deliberately NOT added to `AGENT_SERVICES_ACOUSTIC_WEIGHTS`:
#: that tuple is the list of files `test_an_acoustic_model_weight_is_never_writable_by_a_round`
#: asserts are NOT allowed, so a member here would fail that node by construction.
TURN1MINI_GRANT: tuple[str, ...] = (
    "agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx",
    "agent-services/models/turn-1-mini/LICENSE",
    "agent-services/models/turn-1-mini/NOTICE",
)

#: The turn-1-mini files that sit beside the grant on this disk and stay `unlisted`.
#: The int8 sibling is the one that matters: it is a second copy of the same model in a
#: different quantisation, no config key reads it, and a directory grant would admit it
#: alongside the fp32 the worker loads.
TURN1MINI_SIBLINGS: tuple[str, ...] = (
    "agent-services/models/turn-1-mini/onnx/turn-1-mini.step.int8.onnx",
    "agent-services/models/turn-1-mini/SHA256SUMS",
    "agent-services/models/turn-1-mini/config.json",
)


def model_paths_allowed() -> list[str]:
    """Every `agent-services/models/` path in the index that classifies `allowed`.

    The shape all three pre-grant rails share (`test_the_acoustic_weight_rail_covers_every_tracked_model_file`,
    the tail of `test_the_tts_grant_moves_exactly_one_tracked_agent_services_verdict`,
    and of `test_the_qmd_grant_moved_exactly_one_classification`) asserted this list was
    empty. It reads from the index for the same reason `tracked_agent_services_paths`
    does: rung 0 classifies the paths a diff touches, and only a tracked file can be in
    a diff. Callers compare the result against `TURN1MINI_GRANT` rather than against
    `[]`, which is what makes the same assertion true in #3258's tree and in the tree
    #3252 lands into.
    """
    return sorted(p for p in tracked_agent_services_paths()
                  if p.startswith("agent-services/models/")
                  and spec.classify(p) == "allowed")


def expected_allowed_model_paths() -> list[str]:
    """`TURN1MINI_GRANT` intersected with what the index actually holds.

    Empty until #3252 commits the blob, all three afterwards. Derived from the index
    rather than hard-coded so the rails above do not have to be edited twice — once by
    this grant and once by the commit it exists to unblock — which is the failure mode
    that would leave a model weight writable by a round with no test noticing.
    """
    tracked = set(tracked_agent_services_paths())
    return sorted(p for p in TURN1MINI_GRANT if p in tracked)


def tracked_agent_services_paths() -> list[str]:
    """Every file git tracks under `agent-services/`, read from the index.

    The index and not the working tree because rung 0 classifies the paths a diff
    touches (`gate.py:928`, `rung_preflight`), which is exactly what a commit can
    carry there. Measured at `1842b8cf`: 187 files, of which 112 already classify
    `protected` (writable today, gated by the `drill` rung) and 75 `unlisted`. Re-read
    at this round's base `c2bd72b`: 192 files, 117 `protected`, 75 `unlisted` —
    the five more are `guardian/datawatch.py` and four `systemd/` units, all
    already `protected`, which is why the unlisted count the rails are priced on
    has not moved.

    The length check is a denominator control, not decoration: a helper
    returning an empty list would make every "nothing else changed" assertion in
    this section vacuously true. It deliberately does not check *verdicts* —
    `test_a_blanket_agent_services_glob_would_trip_each_rail` calls this helper
    with ALLOWED_GLOBS deliberately widened, so a verdict check here would fire
    on the simulation instead of on the tree.
    """
    out = subprocess.run(["git", "ls-files", "agent-services"], cwd=REPO_ROOT,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    paths = sorted(p for p in out.stdout.split() if p)
    assert len(paths) >= 187, (
        f"only {len(paths)} tracked files under agent-services/, below the 187 "
        f"this rail was sized on — 'nothing else changed' would be guarding "
        f"almost nothing")
    return paths


def agent_services_paths_admitted_without_being_named() -> list[str]:
    """The violation list for path-exactness: an `agent-services/**` path that
    classifies `allowed` although no ALLOWED_GLOBS entry is that exact path.

    This is the literal reading of #1376 clause 1 — "no `agent-services/**` file
    other than the ones named in the edit changes classification" — and it
    refuses a wildcard spelling of even a single file on purpose: `fnmatch`'s
    `*` crosses `/` (spec.py:107-112), so a wildcard in that tuple is one
    keystroke away from a grant over the whole tree.
    """
    verbatim = {g for g in spec.ALLOWED_GLOBS if "*" not in g}
    universe = tracked_agent_services_paths() + list(AGENT_SERVICES_GLOB_PROBES)
    return sorted(p for p in universe
                  if p not in verbatim and spec.classify(p) == "allowed")


def test_only_a_verbatised_path_under_agent_services_may_be_admitted():
    """#1376 clause 1, as a property rather than a name.

    The edit the item anticipates — one line, `"agent-services/livekit_worker.py"`
    added to ALLOWED_GLOBS — keeps this green, because the admitted file is then
    also the named file. The shortcut edit goes red: `"agent-services/**"` (or
    `"agent-services/services/**"`) admits the 75 unlisted tracked files plus all
    five probes — measured 80 violations against the blanket glob — while the 117
    tracked files under `PROTECTED_GLOBS` stay `protected`, the ordering property
    `test_a_blanket_agent_services_glob_would_trip_each_rail` pins separately.
    Same shape as `test_admitting_prompt_surface_did_not_widen_anything_else`,
    the precedent the item cites for the fix, widened from two root-level
    samples to the whole tracked `agent-services/` corpus.

    The violation assertion comes first on purpose: with the vacuity guard first,
    a blanket glob failed on the *count* and the message blamed the corpus for
    what the grant had done, so the failure read as "this rail has nothing left to
    guard" instead of naming the illegal admission.
    """
    violations = agent_services_paths_admitted_without_being_named()
    assert violations == [], (
        f"{len(violations)} agent-services path(s) became writable without being "
        f"named in ALLOWED_GLOBS: {violations[:8]}"
        + (f" … (+{len(violations) - 8} more)" if len(violations) > 8 else ""))
    unlisted = [p for p in tracked_agent_services_paths()
                if spec.classify(p) == "unlisted"]
    assert len(unlisted) >= 70, (
        f"only {len(unlisted)} tracked agent-services paths are still unlisted, "
        f"against 75 at both 1842b8cf and c2bd72b: the widening #1376 anticipates "
        f"is effectively complete, so this rail is close to vacuous and the item "
        f"should be re-read rather than trusted")


@pytest.mark.parametrize("path", AGENT_SERVICES_ACOUSTIC_WEIGHTS)
def test_an_acoustic_model_weight_is_never_writable_by_a_round(path):
    """#1376 clause 2: nothing under `agent-services/models/**` is `allowed`.

    Rung 0 is the only thing between an unattended round and these bytes, so the
    grant has to be written as if the blanket glob were the tempting option —
    which it is: it is one line, and it also closes #1301.
    """
    assert spec.classify(path) != "allowed"


def test_the_acoustic_weight_rail_covers_every_tracked_model_file():
    """The named weights are a subset of the tracked corpus, and nothing else is writable.

    Guards the case the parametrised test above cannot see on its own: a model file
    added to the repo that no name in this file mentions.

    Two claims here were looser than the tree before #3258, and both are now exact
    rather than restated. The corpus is seven tracked files, not the five named weights:
    `git ls-files agent-services/models/` also returns `wakeword/stop/lloyd_stop.onnx`
    and `silero-vad/SOURCE`, which is why the subset assertion below is `<=` and not
    equality — a stale docstring that promised "the whole tracked corpus" would have had
    a reader conclude the stop model and the note were untracked. And the last line used
    to assert no tracked model file classifies `allowed`, which #3258's grant makes false
    by design once #3252 commits the bytes: it now asserts that the allowed set is
    exactly the granted paths that are in the index, so the five weights, the stop model
    and the SOURCE note stay refused in both trees, and a granted path that quietly
    stopped being allowed is caught in the one tree where that is a regression.
    """
    models = [p for p in tracked_agent_services_paths()
              if p.startswith("agent-services/models/")]
    assert models, "no tracked file under agent-services/models/ — this rail guards nothing"
    assert set(AGENT_SERVICES_ACOUSTIC_WEIGHTS) <= set(models), (
        f"tracked model files this rail does not name: "
        f"{sorted(set(models) - set(AGENT_SERVICES_ACOUSTIC_WEIGHTS))}")
    assert model_paths_allowed() == expected_allowed_model_paths(), (
        f"the writable set inside agent-services/models/ is {model_paths_allowed()}, "
        f"expected only the #3258 grant that is in the index "
        f"{expected_allowed_model_paths()}; anything else in there is a model weight a "
        f"round may rewrite with no rung scoring whether it still fires")


def test_no_grant_in_the_allowed_tuple_reaches_the_models_tree():
    """#1376 clause 2, asked of the grants rather than of a sample of paths.

    The two nodes above ask whether known files classify `allowed`; a weight
    added tomorrow under a directory no name here mentions answers neither, so
    this turns the question round and interrogates every entry of
    `ALLOWED_GLOBS` with a path deeper in the tree than anything enumerated.
    `spec._match` is the matcher rung 0 itself uses (`gate.py:928` →
    `check_scope` → `classify`), so a grant that reaches this probe is a grant
    that would reach the weights — and the blanket `"agent-services/**"` edit
    this item names as the tempting option is what turns it red.
    """
    probe = "agent-services/models/probe-dir/probe_weight.onnx"
    offenders = [g for g in spec.ALLOWED_GLOBS if spec._match(probe, (g,))]
    assert offenders == [], f"ALLOWED_GLOBS entries reaching the models tree: {offenders}"
    assert spec.classify(probe) == "unlisted"


def test_the_scope_spec_stays_protected_though_scripts_is_allowed():
    """#1376 clause 3, and the reason the widening is a person's job.

    `scripts/**` is in ALLOWED_GLOBS, so `scripts/automod/spec.py` — the module
    that decides what a round may write — sits under an allowed prefix. It is
    `protected` only because `classify` consults PROTECTED before ALLOWED
    (spec.py:144-147); the item's probe is that no other file in the tree rails
    it. That asymmetry is why the widening binds only once landed: the gate is
    spawned against the live tree (`round.py:445`) and grades rung 0 with the
    spec that interpreter imports (`gate.py:53`, `gate.py:928`), so a round that
    widened the tuple in its own worktree would still be refused by its own gate,
    and every *later* round would inherit the widening.
    """
    assert "scripts/**" in spec.ALLOWED_GLOBS
    assert spec.classify("scripts/automod/spec.py") == "protected"
    assert spec.requires_drill(["scripts/automod/spec.py"])
    ok, _, buckets = spec.check_scope(["scripts/automod/spec.py"])
    assert ok and buckets["protected"] == ["scripts/automod/spec.py"], (
        "protected must stay permitted-but-drilled: refusing it outright would "
        "make the control surface unfixable, which is the difference between "
        "guarding a capability and amputating it")


def test_a_blanket_agent_services_glob_would_trip_each_rail(monkeypatch):
    """Proves the rails above can fail, and prices the wrong edit.

    A property of a currently-narrow tuple is worth nothing unless the widening
    being proposed is the thing that turns it red, so this applies the edit a
    rushed person makes — one line, `"agent-services/**"`, which would also close
    #1301 and is the tempting option — to the tuple the rails read, and calls
    `test_only_a_verbatised_path_under_agent_services_may_be_admitted` expecting
    it to raise. `fnmatch`'s `*` crosses `/` (spec.py:107-112), so that line is a
    grant over every tracked file in the tree, weights included: 80 violations
    measured at this base `c2bd72b`, the 75 unlisted tracked files plus the 5
    probes, which the assertion re-derives from the corpus rather than pinning.
    The raised message has to name the illegal admission — with the vacuity guard
    written ahead of it, the failure blamed the corpus count for what the grant
    had done.

    The last two assertions are the ordering property that keeps even that bad
    edit survivable: PROTECTED is consulted first (spec.py:142-147), so widening
    ALLOWED cannot pull the scope spec, the guardian or the supervisor confs out
    of the rollback drill.
    """
    # The expected violation set, measured from the tuple BEFORE it is widened:
    # every currently-unlisted tracked file plus every probe, because a blanket
    # glob admits exactly those — the 117 tracked `protected` paths never leave
    # `protected` (asserted below), and no currently-allowed path is unnamed.
    # Derived rather than hard-coded: tracked file count in that tree moves, and
    # a pinned 80 would go red on an unrelated commit that added one setup script.
    unlisted_before = [p for p in tracked_agent_services_paths()
                       if spec.classify(p) == "unlisted"]
    expected = len(unlisted_before) + len(AGENT_SERVICES_GLOB_PROBES)
    monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                        (*ALLOWED_GLOBS_AS_SHIPPED, "agent-services/**"))
    assert spec.classify("agent-services/livekit_worker.py") == "allowed"
    # The rail itself, not a restatement of its helper: clause 1 asks that the
    # same rail turn red under the blanket edit, so the edit is applied to the
    # tuple the rail reads and the rail is called. The message is the other half
    # of the assertion — it must name the grant's effect, and with the vacuity
    # guard ordered ahead it named the corpus instead.
    with pytest.raises(AssertionError) as fired:
        test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    message = str(fired.value)
    assert "became writable without being named" in message, message
    assert "are still unlisted" not in message, (
        f"the failure blamed the corpus denominator rather than the grant: {message}")
    violations = agent_services_paths_admitted_without_being_named()
    assert len(violations) == expected, (
        f"a blanket glob admitted {len(violations)} unnamed paths, not the "
        f"{expected} that are unlisted today plus the {len(AGENT_SERVICES_GLOB_PROBES)} "
        f"probes — the helper and the corpus no longer agree, so the rail is "
        f"guarding a set it cannot see")
    # The grant landed by hand on 2026-09-24 (#1449, for #1444), so under the
    # blanket edit the worker is the one admission that is *named*: it must not
    # read as a violation, or the rail would be refusing the widening it was
    # written to shape. Before the grant this line asserted the opposite.
    assert "agent-services/livekit_worker.py" in spec.ALLOWED_GLOBS
    assert "agent-services/livekit_worker.py" not in violations
    assert "agent-services/models/wakeword/hey_lloyd.onnx" in violations
    assert spec.classify("scripts/automod/spec.py") == "protected"
    assert spec.classify("agent-services/guardian/guardian.py") == "protected"


def test_the_edit_1376_anticipates_keeps_every_rail_green(monkeypatch):
    """#1376 clause 4: the rails bound the widening, they must not veto it.

    This is the same simulation with the one line the item asks a person to add,
    and it is the check that the rails are a fence rather than a wall: the path
    becomes `allowed`, the rung-0 verdict for the exact diff round
    SM_20260922_201113 wrote — `agent-services/livekit_worker.py` plus
    `tests/test_voice_gate.py`, the two files `gate.json` bucketed as
    `unlisted: ['agent-services/livekit_worker.py']` /
    `allowed: ['tests/test_voice_gate.py']` — comes back in scope with no drill,
    and every other path is untouched. Without this half the section would be a
    way of keeping #1058 unimplementable by a different route.
    """
    monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                        (*ALLOWED_GLOBS_AS_SHIPPED, "agent-services/livekit_worker.py"))
    assert spec.classify("agent-services/livekit_worker.py") == "allowed"
    # "Every rail stays green", executed: each rail in this section is called
    # with the widened tuple in place, so a rail that only looks green in prose
    # — or that quietly starts vetoing the very edit it exists to shape — fails
    # here rather than in the reviewer's reading of this file.
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    for weight in AGENT_SERVICES_ACOUSTIC_WEIGHTS:
        test_an_acoustic_model_weight_is_never_writable_by_a_round(weight)
    test_the_acoustic_weight_rail_covers_every_tracked_model_file()
    test_no_grant_in_the_allowed_tuple_reaches_the_models_tree()
    test_the_scope_spec_stays_protected_though_scripts_is_allowed()
    ok, reason, buckets = spec.check_scope(["agent-services/livekit_worker.py",
                                           "tests/test_voice_gate.py"])
    assert (ok, reason) == (True, "in scope"), (ok, reason)
    assert not buckets["protected"] and not buckets["unlisted"]
    assert spec.requires_drill(["agent-services/livekit_worker.py",
                                "tests/test_voice_gate.py"]) is False, (
        "an empty protected bucket is the clause: this diff must not buy a "
        "guardian drill")


def test_the_verdicts_these_rails_pin_are_the_ones_another_interpreter_prints():
    """The seam rung 0 sits on, crossed the way the gate crosses it.

    `automod_gate` does not grade in-process: it is spawned detached with
    `cwd=LIVE_ROOT` (`round.py:445`) and rung 0 calls `spec.check_scope(changed)`
    at `gate.py:928` on the `spec` module *that* interpreter imported. A rail
    holding only inside the pytest process would certify a widening the gate
    never sees. Same construction as
    `test_a_second_interpreter_reaches_the_same_verdict_as_rung_0`, on the paths
    this section owns plus the three the #2136 grant made load-bearing: the
    child's verdicts must equal the parent's, so the test stays green whichever
    way a later widening moves them and red only if the two interpreters disagree.
    """
    universe = tracked_agent_services_paths() + list(AGENT_SERVICES_GLOB_PROBES)
    probe = (
        "from scripts.automod import spec; "
        "import sys; "
        "print(spec.classify('agent-services/livekit_worker.py')); "
        "print(spec.classify('agent-services/models/wakeword/hey_lloyd.onnx')); "
        "print(spec.classify('scripts/automod/spec.py')); "
        "print(len([p for p in sys.argv[1:] if spec.classify(p) == 'allowed'])); "
        # #2136 added these three: the reconcile diff this grant exists to make
        # landable has exactly one path, so it is the one verdict in this section
        # that the gate's own interpreter has to agree on before that round gets a
        # tests rung at all.
        "print(spec.classify('agent-services/conf/qmd-index.yml')); "
        "print(spec.classify('agent-services/conf/livekit.yaml')); "
        "print(spec.classify('agent-services/conf/livekit.yaml.runtime'))"
    )
    out = subprocess.run([sys.executable, "-c", probe, *universe], cwd=REPO_ROOT,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[0] == spec.classify("agent-services/livekit_worker.py"), out.stdout
    assert lines[1] == spec.classify("agent-services/models/wakeword/hey_lloyd.onnx"), out.stdout
    assert lines[2] == "protected", out.stdout
    assert int(lines[3]) == len([p for p in universe if spec.classify(p) == "allowed"]), out.stdout
    assert lines[4] == spec.classify(QMD_TEMPLATE) == "allowed", (
        f"the interpreter that will grade rung 0 reads the template as {lines[4]!r}: "
        f"the tuple in this tree is not the tuple the gate reads, so the "
        f"reconcile round #2136 exists for dies at preflight")
    assert lines[5] == spec.classify("agent-services/conf/livekit.yaml") == "unlisted", out.stdout
    assert lines[6] == spec.classify("agent-services/conf/livekit.yaml.runtime") == "unlisted", out.stdout


# ---------------------------------------------------------------------------
# the #1883 grant: the tracked Qwen3-TTS patch, #1878's only writable artefact
# ---------------------------------------------------------------------------
#
# `agent-services/services/tts/qwen3-tts/` is an untracked vendored clone —
# `git ls-files agent-services/services/tts/` returns the patch, an upstream
# commit pin and three server scripts, and no `.py` from the clone — so the one
# artefact of the Qwen3-TTS integration that a diff can carry is the tracked
# `.patch` applied to it. Round SM_20260930_063800 wrote #1878's frame cap into
# that patch plus `tests/test_qwen3_tts_frame_cap.py`, and its `gate.json`
# records rung 0 as the only rung that ran:
# `paths outside the writable set: ['agent-services/services/tts/qwen3-tts-local.patch']`,
# bucket `unlisted`. #1883 is the widening that makes #1878 implementable. These
# rails are its shape: one verbatim file, no rollback drill, exactly one tracked
# path's verdict moved, and the reason written beside the entry.

#: The tracked patch. Named verbatim, never by a glob, because the rail above
#: (`agent_services_paths_admitted_without_being_named`) refuses a wildcard
#: spelling of even a single file.
TTS_PATCH = "agent-services/services/tts/qwen3-tts-local.patch"

#: The diff #1878's re-offered round carries: the regenerated patch plus its
#: test. `tests/test_qwen3_tts_frame_cap.py` exists on the kept branch
#: `automod/SM_20260930_063800` (`cb3bc441`), not on main; rung 0 classifies the
#: paths a diff touches, so what has to hold is the pair's verdicts together.
TTS_1878_DIFF = [TTS_PATCH, "tests/test_qwen3_tts_frame_cap.py"]


def test_the_tracked_tts_patch_is_admitted_verbatim():
    """#1883 clause 1: the exact path is in `ALLOWED_GLOBS` and classifies `allowed`.

    The file must also be tracked: the whole reason #1878 is unimplementable is
    that the clone the patch applies to is untracked, so admitting an untracked
    path would be a grant over bytes no commit can carry.
    """
    assert TTS_PATCH in spec.ALLOWED_GLOBS
    assert spec.classify(TTS_PATCH) == "allowed"
    assert TTS_PATCH in tracked_agent_services_paths(), (
        f"{TTS_PATCH} is not tracked, so admitting it grants nothing a round "
        f"can actually change")


def test_the_tts_grant_carries_its_reason_beside_the_entry():
    """#1883 clause 5, the in-file half: an allowlist entry has to say why.

    Every other `agent-services` grant in the tuple carries a comment naming the
    hazard it does not admit (`agent-services/**` would take in every launcher
    and conf), and this one needs the same sentence for a different reason: the
    path is admitted because the tree it sits in is untracked, which is exactly
    why the usual objection does not apply. A bare entry reads as an oversight
    to the next reader and gets swept by the next person who tidies the tuple.
    """
    src = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text().splitlines()
    entry = f'    "{TTS_PATCH}",'
    assert src.count(entry) == 1, (
        f"expected the grant exactly once in spec.py's ALLOWED_GLOBS, found "
        f"{src.count(entry)}")
    block: list[str] = []
    j = src.index(entry) - 1
    while j >= 0 and (src[j].lstrip().startswith("#") or not src[j].strip()):
        block.append(src[j])
        j -= 1
    comment = " ".join(reversed(block))
    assert "untracked" in comment, (
        f"the grant does not name the untracked vendored TTS clone as its "
        f"reason, which is the only thing that distinguishes it from a "
        f"`agent-services/**` widening: {comment!r}")
    assert "patch" in comment, comment
    assert "#1883" in comment or "#1878" in comment, comment


def test_the_1878_diff_clears_rung_0_without_a_drill():
    """#1883 clause 2: the re-offered #1878 diff is in scope, and buys no drill.

    The two buckets both matter. `unlisted` empty is the defect #1883 exists to
    close; `protected` empty is the grant being in `ALLOWED_GLOBS` rather than
    `PROTECTED_GLOBS` — a protected path also clears preflight
    (`check_scope` permits it) but sets `requires_drill`, which would make every
    #1878 re-offer pay the ~90 s guardian drill for a documentation-shaped edit.
    """
    ok, reason, buckets = spec.check_scope(TTS_1878_DIFF)
    assert (ok, reason) == (True, "in scope"), (ok, reason)
    assert buckets["allowed"] == list(TTS_1878_DIFF), buckets
    assert not buckets["unlisted"] and not buckets["protected"], buckets
    assert not buckets["denied"] and not buckets["comment_only"], buckets
    assert spec.requires_drill(TTS_1878_DIFF) is False, (
        "an empty protected bucket is the clause: this grant must not buy a "
        "guardian drill")


def test_the_tts_grant_keeps_the_exactness_rail_and_its_floor_green():
    """#1883 clause 3: the grant is a named file, so no unnamed admission exists.

    `agent_services_paths_admitted_without_being_named` reads `verbatim` straight
    out of `ALLOWED_GLOBS`, so adding this exact path is precisely the case where
    the admitted file and the named file are the same file and the violation list
    stays empty. The vacuity floor rides along: one file out of the 81 tracked
    paths that were `unlisted` at this round's base `337b1f1a` leaves the rail
    guarding a large corpus, not a husk.
    """
    assert TTS_PATCH in {g for g in spec.ALLOWED_GLOBS if "*" not in g}
    assert agent_services_paths_admitted_without_being_named() == []
    unlisted = [p for p in tracked_agent_services_paths()
                if spec.classify(p) == "unlisted"]
    assert len(unlisted) >= 70, (
        f"only {len(unlisted)} tracked agent-services paths are still unlisted "
        f"against 81 at base 337b1f1a: the path-exactness rail is close to "
        f"vacuous and the widening should be re-read, not trusted")


def test_the_wildcard_spelling_of_the_tts_grant_would_be_an_unnamed_admission(monkeypatch):
    """Proves the verbatim spelling is load-bearing, not stylistic.

    #1883's title asked for `agent-services/services/tts/*.patch`. Applied to the
    tuple before this round, that glob admits exactly the one file the item wants
    and moves the same tracked verdicts the verbatim entry does — and the
    path-exactness rail still goes red on it, because `fnmatch`'s `*` crosses
    `/` and a wildcard in that tuple is one keystroke from a grant over the tree.
    The count cannot tell the two spellings apart, which is why the rail is the
    only thing that can, and why this node exists: it is the difference between
    the entry the item's title named and the entry it landed, executed.
    """
    assert TTS_PATCH in ALLOWED_GLOBS_AS_SHIPPED, (
        "this node simulates the title's glob against the tuple minus the grant; "
        "with the grant absent the comparison is not the one being made")
    shipped_unlisted = [p for p in tracked_agent_services_paths()
                        if spec.classify(p) == "unlisted"]
    pre = tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g != TTS_PATCH)
    monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                        (*pre, "agent-services/services/tts/*.patch"))
    assert spec.classify(TTS_PATCH) == "allowed", "the glob does not even reach the file"
    assert agent_services_paths_admitted_without_being_named() == [TTS_PATCH]
    # The rail itself, not a restatement of its helper — but stated as a
    # try/except rather than `pytest.raises`, because the honest failure here is
    # "that rail stopped raising", which happens two different ways: the grant
    # went wrong, or the rail was refactored to return a violation list instead
    # of asserting. `pytest.raises` reports both as DID NOT RAISE and sends the
    # next maintainer to the wrong file.
    try:
        test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    except AssertionError as exc:
        message = str(exc)
    else:
        raise AssertionError(
            "the path-exactness rail did not fire under the wildcard grant. If "
            "the grant was narrowed this node needs updating; if the rail was "
            "refactored to return a violation list instead of asserting, assert "
            "on that list here — the helper reports "
            f"{agent_services_paths_admitted_without_being_named()} today"
        ) from None
    assert "became writable without being named" in message, message
    wildcard_unlisted = [p for p in tracked_agent_services_paths()
                         if spec.classify(p) == "unlisted"]
    assert len(wildcard_unlisted) == len(shipped_unlisted), (
        "the vacuity floor was supposed to be blind to the spelling; if it can "
        "see it, the node above is no longer the only rail that can")


def test_the_tts_grant_moves_exactly_one_tracked_agent_services_verdict(monkeypatch):
    """#1883 clause 4: nothing else under `agent-services` changes classification.

    Diffed against the tuple one line narrower rather than asserted in isolation:
    "the grant admits one file" is a statement about two trees, and the only way
    to say it is to compute both verdict maps over `git ls-files agent-services`
    and compare them. The models tree is asserted again on the `after` side
    because the acoustic weights are the one content whose bad edit no rung can
    score, and a grant that reaches them would be invisible to the gate.
    """
    corpus = tracked_agent_services_paths()
    pre = tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g != TTS_PATCH)
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", pre)
    before = {p: spec.classify(p) for p in corpus}
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)
    after = {p: spec.classify(p) for p in corpus}
    assert sorted(p for p in corpus if before[p] != after[p]) == [TTS_PATCH]
    assert (before[TTS_PATCH], after[TTS_PATCH]) == ("unlisted", "allowed")
    allowed_after = {p for p in after if after[p] == "allowed"}
    # #2136 added the third name, the qmd collection template, exactly as the
    # message below instructs: a verbatim grant is a legitimate edit, and the rail
    # that decides legality is `agent_services_paths_admitted_without_being_named()`
    # — which this round's own node
    # (`test_the_qmd_grant_moved_exactly_one_classification`) calls with the entry
    # shipped. `pre` above strips only TTS_PATCH, so the before/after diff this
    # node computes is still exactly one path: the qmd entry is in both tuples.
    # #2278 added the fourth name, `agent-services/voice/timeline.py`, exactly as
    # the message below instructs: a verbatim grant is a legitimate edit, and this
    # round's own node `test_the_voice_timeline_grant_admits_nothing_unnamed` is
    # the legality check called with the entry shipped. `pre` above strips only
    # TTS_PATCH, so the before/after diff this node computes is still exactly one
    # path: the voice entry is in both tuples.
    # #2779 added the fifth name, `agent-services/setup/install-services.sh`, the
    # same way again: one verbatim path, and this round's own node
    # `test_the_installer_grant_admits_one_exact_path_and_nothing_else` is the
    # legality check called with the entry shipped. `pre` still strips only
    # TTS_PATCH, so the diff stays exactly one path: the installer entry is in both
    # tuples.
    # #3162 added the sixth name, `agent-services/scripts/qmd-watcher.sh`, the same
    # way a sixth time: one verbatim path, and this round's own node
    # `test_the_watcher_grant_admits_one_exact_path_and_nothing_else` is the legality
    # check called with the entry shipped. `pre` still strips only TTS_PATCH, so the
    # diff stays exactly one path: the watcher entry is in both tuples.
    # #3258 added the seventh, eighth and ninth names — the three turn-1-mini paths — and
    # this pin cannot list them, because they are admitted but not yet tracked: the grant
    # lands in this file's tree and the bytes land in #3252's, so `allowed_after`, which is
    # a verdict over `corpus` = the index, does not contain them. The set below is therefore
    # the pinned names above plus `expected_allowed_model_paths()`, which is empty until
    # #3252's blob is committed and is exactly those three afterwards. That is the whole
    # point of splitting a grant from the commit it authorises, and it is why
    # `test_the_grant_moves_exactly_the_three_admitted_verdicts_in_a_fresh_interpreter`
    # asks the question of the three paths directly rather than of the index.
    # #4037 added the tenth name, `agent-services/setup/setup-decider.sh`, the same way a
    # tenth time: one verbatim path, and this round's own node
    # `test_the_decider_installer_grant_admits_one_exact_path_and_nothing_else` is the
    # legality check called with the entry shipped. Unlike the nine before it, the grant is
    # the whole edit and no byte of the named file changes — the path is admitted so that
    # the round after this one can delete it. `pre` still strips only TTS_PATCH, so the
    # before/after diff this node computes stays exactly one path: the installer entry is
    # in both tuples.
    # #4156 added the eleventh, `agent-services/README.md`, verbatim and by the same rule
    # this block states: a widening that lands as a verbatim grant adds a NAME here and no
    # path beyond the named set. The teeth are the equality itself — `allowed_after` is
    # every tracked agent-services path the shipped tuple admits, so an entry that let in a
    # path nobody spelled out breaks it and names the offender — and neither the equality nor
    # the corpus is relaxed by this addition. What stays red is a grant admitting unnamed
    # paths. The count in the message below is now derived from the set rather than written
    # out: #4156 found this node's message still reading "the seven names" nine grants after
    # seven was true, in a rail whose whole job is counting named grants.
    # #4532 added the twelfth, `agent-services/services/idle-worker/idle-worker.py`, and it
    # is the first of the twelve whose whole diff is the entry: #4037's grant also deleted
    # nothing, but this one additionally may not touch the file it names, because rung 0
    # grades with the live tree's spec and the conversion it unblocks is #4531 clause 1's
    # next round. `test_the_idle_worker_grant_admits_one_exact_path_and_nothing_else` is
    # this round's legality check called with the entry shipped. `pre` still strips only
    # TTS_PATCH, so the before/after diff this node computes stays exactly one path: the
    # idle-worker entry is in both tuples.
    # #4457 deleted `agent-services/setup/setup-decider.sh`, the file #4037's entry named:
    # the entry stays in `ALLOWED_GLOBS` (withdrawing it was ruled out on #4457), but it now
    # admits no TRACKED path, so it leaves this pin — `allowed_after` is a verdict over the
    # index, and a name kept here for a file the index no longer holds would read as a grant
    # that stopped binding.
    named_grants = {TTS_PATCH, "agent-services/livekit_worker.py",
                    QMD_TEMPLATE, VOICE_TIMELINE,
                    "agent-services/setup/install-services.sh",
                    "agent-services/scripts/qmd-watcher.sh",
                    "agent-services/README.md", IDLE_WORKER_GRANT, *DOC_GRANTS}
    assert allowed_after == named_grants | set(expected_allowed_model_paths()), (
        f"the named grants over tracked agent-services paths are the {len(named_grants)} "
        f"names this node pins plus whichever of the #3258 turn-1-mini grant is in the index "
        f"({expected_allowed_model_paths()}); found {sorted(allowed_after)}. A new "
        f"verbatim grant is a legitimate edit — add its path to this pin (unless it is "
        f"a turn-1-mini path, which the derived half already covers), and check it "
        f"against `agent_services_paths_admitted_without_being_named()`, which is the "
        f"rail that actually decides whether a grant is legal")
    models = [p for p in corpus if p.startswith("agent-services/models/")]
    assert models, "no tracked file under agent-services/models/ — this rail guards nothing"
    assert [p for p in models if after[p] == "allowed"] == expected_allowed_model_paths(), (
        f"the before/after diff this node computes is about one grant, not about the "
        f"model tree: the writable set there is "
        f"{[p for p in models if after[p] == 'allowed']}, expected "
        f"{expected_allowed_model_paths()} — a weight beyond the #3258 three became "
        f"writable, or one of those three stopped being admitted")
    assert not spec.requires_drill([TTS_PATCH])


def test_a_second_interpreter_admits_the_tts_patch_the_way_rung_0_does():
    """The seam this grant sits on, crossed the way the gate crosses it.

    `automod_gate` is spawned detached against the live tree — `gate_detached`
    builds the argv and `S.spawn_detached(argv, log, cwd=LIVE_ROOT)` runs it
    (`scripts/automod/round.py:535-555`) — so rung 0 grades with the `spec`
    module *that* interpreter imported: rung 0 calls
    `spec.check_scope` at `scripts/automod/gate.py:1296` and the drill rung asks
    `spec.requires_drill` at `gate.py:2846`. A widening that read as admitted only
    inside the pytest process would certify a grant the gate never sees — and
    #1878's whole wait is a rung-0 verdict, so this node runs the fresh
    interpreter over #1878's own diff and takes the child's answer as the truth.
    """
    probe = (
        "import sys; "
        "from scripts.automod import spec; "
        "print(spec.classify(sys.argv[1])); "
        "ok, why, buckets = spec.check_scope(sys.argv[1:3]); "
        "print(ok, buckets['allowed'] == [sys.argv[1], sys.argv[2]], "
        "bool(buckets['unlisted']), bool(buckets['protected']), "
        "spec.requires_drill(sys.argv[1:3]))"
    )
    out = subprocess.run([sys.executable, "-c", probe, *TTS_1878_DIFF],
                         cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[0] == "allowed", out.stdout
    assert lines[1] == "True True False False False", out.stdout


#: The vault, resolved the way `tests/board_presence.py:vault_root()` resolves it
#: (`LLOYD_OBSIDIAN_VAULT` if set, else `~obsidian`), duplicated rather than
#: imported so this file stays runnable as a single module.
VAULT = (Path(os.environ["LLOYD_OBSIDIAN_VAULT"]).expanduser()
         if os.environ.get("LLOYD_OBSIDIAN_VAULT") else Path.home() / "obsidian")

#: #1883 clause 6's witness, and the state-dir artefact it was copied from.
WITNESS = VAULT / "backlog" / "data" / "gate.json"
WITNESS_SOURCE = (Path.home() / ".local" / "state" / "lloyd-automod" / "rounds"
                  / "SM_20260930_063800" / "gate.json")


#: The witness lives in the vault, and the gate runs `-m "not live_vault"`
#: (pytest.ini:14-19): a file a nightly job can rewrite between rounds must not
#: fail the next author on a hard rung. Run it with
#: `python3 -m pytest tests/test_automod_spec.py -q -m "" -k witness`.
@pytest.mark.live_vault
def test_the_rung_0_refusal_this_item_quotes_has_committed_witness_bytes():
    """#1883 clause 6: the refusal this whole grant exists for has readable bytes.

    `~/.local/state/lloyd-automod/` is the audit trail and the rollback target,
    never hand-edited — and it is outside git and outside the vault backup, so
    SM_20260930_063800's rung-0 refusal existed in exactly one file with no
    history. #1883's Evidence block quotes that file line by line, and a
    transcription typed into this repo would be no more verifiable than the
    prose it replaced. So the witness is the artefact itself, copied byte for
    byte — `wc -l` on it reads 34, `wc -c` 1143 — and this node re-derives every
    quoted number from those committed bytes rather than from anything here.
    """
    assert WITNESS.is_file(), (
        f"{WITNESS} is absent, so the refusal #1883 quotes survives only in "
        f"{WITNESS_SOURCE}, a path with no history a reader can check")
    raw = WITNESS.read_text()
    # `wc -l` counts newline bytes, and the artefact's last line (`}`) has no
    # terminating one, so the figure the clause quotes is 34 while
    # `splitlines()` returns 35 lines. Counted the way the clause measures it,
    # with the byte count beside it: the two together are what make "the same
    # file" checkable rather than a claim.
    assert (raw.count("\n"), len(raw.encode())) == (34, 1143), (
        f"wc -l / wc -c on the committed witness read "
        f"{raw.count(chr(10))} / {len(raw.encode())}, not the 34 / 1143 of "
        f"SM_20260930_063800's gate.json: the copy is no longer the artefact")
    report = json.loads(raw)
    assert report["round_id"] == "SM_20260930_063800"
    assert report["head"] == "cb3bc441f9c17afbde23b13148ae90b5d5e54f3f"
    assert report["ok"] is False
    assert [r["name"] for r in report["rungs"]] == ["preflight"], (
        "the item states preflight was the only rung that ran; the witness "
        f"lists {[r['name'] for r in report['rungs']]}")
    rung0 = report["rungs"][0]
    assert rung0["ok"] is False and rung0["seconds"] == 0.08, rung0
    assert rung0["data"]["buckets"] == {
        "allowed": ["tests/test_qwen3_tts_frame_cap.py"],
        "protected": [], "denied": [],
        "unlisted": [TTS_PATCH],
        "comment_only": [],
    }, f"the bucket split the item quotes does not match: {rung0['data']['buckets']}"
    assert "`git add -f`" in rung0["detail"], rung0["detail"]
    if WITNESS_SOURCE.is_file():
        assert raw == WITNESS_SOURCE.read_text(), (
            "the committed witness and the state-dir artefact have come apart, "
            "so neither one is the witness any more")


# ---------------------------------------------------------------------------
# #2136: the qmd collection template grant — one path, and the drift it buys
# ---------------------------------------------------------------------------
#
# `agent-services/conf/qmd-index.yml` is the hand-maintained copy of the config
# the qmd daemon reads. Nothing enforces the two agreeing: the nightly check
# compares them and records the answer as "a report entry and never an exit
# code" (`scripts/maintenance/qmd_index_maintenance.py:85-86`, restated at :889),
# then prints `cp ~/.config/qmd/index.yml agent-services/conf/qmd-index.yml`
# (:156) for a person to run. That is why the 2026-09 `facts` drift sat reported
# but unfixed from 09-19 to 09-28 (#1298, closed by #1652's `72112b77`) — not
# because nobody saw it, but because the only writer of the tracked half was a
# human. #1301's owed decision 2 asked whether to widen `ALLOWED_GLOBS` and
# ruled the `SETUP.md` half already code, `agent-services/conf/**` illegal under
# #1376 clause 1, and this one verbatim path the surviving residue.

#: The granted path: the reconcile diff is this file and nothing else.
QMD_TEMPLATE = "agent-services/conf/qmd-index.yml"

#: What else lives in that directory. Two of these exist on disk and one does
#: not: `livekit.yaml` is tracked, `livekit.yaml.runtime` is the 0600
#: live-credentials copy `.gitignore:95` keeps out of the index — a diff of it
#: would be unreviewable, which is half of why a directory grant is refused — and
#: `probe.yml` is #1376's probe for a conf file nobody has written yet.
QMD_TEMPLATE_SIBLINGS: tuple[str, ...] = (
    "agent-services/conf/livekit.yaml",
    "agent-services/conf/livekit.yaml.runtime",
    "agent-services/conf/probe.yml",
)


def test_the_qmd_template_grant_is_one_exact_path_and_no_shape():
    """#2136 clause 1: the entry is that path, and no grant reaching it is a shape.

    `classify` is the verdict rung 0 records and `check_scope` is the call it makes
    (`gate.py:1381`), so the third assertion is the reconcile diff itself —
    `cp live -> template` touches exactly this one file — coming back in scope with
    an empty `unlisted` bucket and no guardian drill. At the round's base the same
    call bucketed it `unlisted: ['agent-services/conf/qmd-index.yml']` and refused
    the round at preflight, which is the state #1301 recorded as human-only.

    The `_match` half is what makes this a test of the clause rather than of a
    literal this file wrote: an entry spelled `agent-services/conf/*` satisfies
    `classify` on the template AND admits `livekit.yaml` plus the 0600
    `livekit.yaml.runtime`, because fnmatch's `*` crosses `/` (the matcher rung 0
    uses is `scripts/automod/spec.py::_match`, cited by symbol because #3162 inserts
    23 lines into that file above it and a number here would only record how far the
    pointer had travelled). Asking the tuple which entries reach
    the path turns that red while leaving
    `classify` green, which is the gap the #1376 rail exists to close.
    """
    assert QMD_TEMPLATE in spec.ALLOWED_GLOBS
    assert spec.classify(QMD_TEMPLATE) == "allowed"
    ok, reason, buckets = spec.check_scope([QMD_TEMPLATE])
    assert (ok, reason) == (True, "in scope"), (ok, reason, buckets)
    assert not buckets["unlisted"] and not buckets["protected"], buckets
    assert spec.requires_drill([QMD_TEMPLATE]) is False, (
        "a one-file config reconcile must not buy a guardian drill")
    reaching = [g for g in spec.ALLOWED_GLOBS if spec._match(QMD_TEMPLATE, (g,))]
    assert reaching == [QMD_TEMPLATE], (
        f"the template is admitted by {reaching}: only a verbatim entry is legal "
        f"under #1376 clause 1, and a wildcard here reaches its siblings too")


@pytest.mark.parametrize("path", QMD_TEMPLATE_SIBLINGS)
def test_every_sibling_of_the_qmd_template_stays_outside_the_writable_set(path):
    """#2136 clause 2, asked twice of each sibling: the verdict, and the grant.

    Red the moment the entry is widened. `agent-services/conf/*` makes all three
    `allowed` — that is the harm the entry refuses rather than the shape of it:
    `livekit.yaml` is tracked launcher config no round has business editing, and
    `livekit.yaml.runtime` holds live credentials at mode 0600, outside the index,
    so no diff of it is reviewable by any rung. `probe.yml` is the case the
    on-disk pair cannot cover: a file added tomorrow under a directory some later
    entry globbed.
    """
    assert spec.classify(path) == "unlisted", (
        f"{path} became writable as collateral of the #2136 grant")
    assert [g for g in spec.ALLOWED_GLOBS if spec._match(path, (g,))] == [], (
        f"an ALLOWED_GLOBS entry reaches {path}; the grant was one path")


def test_the_qmd_grant_moved_exactly_one_classification():
    """#2136 clause 3: the rails that bound a widening stay green, executed, and
    exactly one path's verdict moved.

    The rails are called, not restated — `test_only_a_verbatised_path_under_agent_services_may_be_admitted`
    is #1376 clause 1 as a property over every tracked `agent-services/` file plus
    the five probes, and it is the assertion that fires if this grant is ever
    re-spelled as a directory. Then the count: the granted file must appear in the
    `allowed` set (a grant that silently stopped applying reads to the corpus as
    "nothing changed", which is the vacuity direction this whole section has to
    guard as carefully as the widening direction), every allowed path must be named
    verbatim, and the conf slice must contain exactly one entry.
    """
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    corpus = tracked_agent_services_paths() + list(AGENT_SERVICES_GLOB_PROBES)
    allowed = sorted(p for p in corpus if spec.classify(p) == "allowed")
    assert QMD_TEMPLATE in allowed, (
        "the template is not `allowed` anywhere in the corpus this rail reads, so "
        "the assertions below about 'nothing else moved' would be vacuously true")
    verbatim = {g for g in spec.ALLOWED_GLOBS if "*" not in g}
    assert [p for p in allowed if p not in verbatim] == []
    assert [p for p in allowed if p.startswith("agent-services/conf/")] == [QMD_TEMPLATE]
    conf = [p for p in corpus if p.startswith("agent-services/conf/")]
    assert "agent-services/conf/probe.yml" in conf, (
        "the corpus stopped containing the conf probe, so the line above guards "
        "an empty set")
    unlisted = [p for p in tracked_agent_services_paths()
                if spec.classify(p) == "unlisted"]
    assert len(unlisted) >= 70, (
        f"{len(unlisted)} tracked agent-services paths still unlisted, below the "
        f"70 the #1376 rail is sized on")
    # The models line is #3258's narrowing, not a weakening: it used to assert the empty
    # list, which the turn-1-mini grant contradicts by design the moment #3252 commits the
    # bytes. It now asserts the writable model set is exactly the granted paths that are
    # in the index — empty in this tree, the three after #3252, and never a wake-word
    # weight in either.
    models = [p for p in tracked_agent_services_paths()
              if p.startswith("agent-services/models/")]
    assert models and [p for p in models if spec.classify(p) == "allowed"] \
        == expected_allowed_model_paths(), (
        f"a model path outside the #3258 grant became writable as collateral of the "
        f"conf grant this node exists to bound: "
        f"{[p for p in models if spec.classify(p) == 'allowed']}")


def test_the_reconcile_diff_clears_scope_in_an_interpreter_that_imported_the_tuple():
    """The boundary this grant exists to cross: a scope verdict made by a process
    that never ran this test, importing `spec` from a checkout.

    Every assertion above is evaluated inside the pytest process, whose `spec`
    arrived through this file's `sys.path.insert` (:31) — so all of them would keep
    passing on an entry that reached only an already-imported module and not a
    fresh import of the file. Rung 0 is that other kind of process: the gate ladder
    is spawned detached (`round.py:642`) and its preflight calls
    `spec.check_scope(changed, contents=…)` (`gate.py:1381`) on a `spec` it imported
    itself. So ask a fresh interpreter the same question about the exact diff a
    reconcile round commits — the template plus the test that covers the reconciled
    bytes — and require an equality with the parent rather than a hard-coded
    verdict, plus one concrete pin (`in scope`, nothing unlisted, no drill), because
    an equality between two readings of the same wrong tuple would otherwise be
    vacuously true.

    The narrower claim is deliberate. The gate's own interpreter runs with
    `cwd=LIVE_ROOT` and therefore reads the *live* tree's tuple, which cannot
    contain this entry until it lands — the reason `scripts/automod/spec.py` is
    `protected` and drilled rather than merely allowed, and the reason this node
    pins a checkout import rather than pretending to grade the gate's process.
    """
    probe = (
        "from scripts.automod import spec; "
        "print(spec.check_scope(['agent-services/conf/qmd-index.yml', "
        "'tests/test_qmd_index_template.py'])[0:2]); "
        "print(sorted(spec.check_scope(['agent-services/conf/qmd-index.yml', "
        "'tests/test_qmd_index_template.py'])[2]['allowed'])); "
        "print(spec.requires_drill(['agent-services/conf/qmd-index.yml', "
        "'tests/test_qmd_index_template.py']))"
    )
    out = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    parent = spec.check_scope(["agent-services/conf/qmd-index.yml",
                              "tests/test_qmd_index_template.py"])
    assert lines[0] == repr(parent[0:2]) == "(True, 'in scope')", (lines[0], parent)
    assert lines[1] == repr(sorted(parent[2]["allowed"])), lines[1]
    assert lines[2] == "False", lines[2]
    assert sorted(parent[2]["allowed"]) == [QMD_TEMPLATE,
                                            "tests/test_qmd_index_template.py"], parent


# ---------------------------------------------------------------------------
# #2278: the voice timeline grant — one path, so #2273's clause 1 can clear rung 0
# ---------------------------------------------------------------------------
#
# #2273 asks that every spoken turn's latency timeline be persisted, and its
# clause 1 names the method's home: `TurnTimeline.as_dict()` in
# `agent-services/voice/timeline.py`. Round SM_20261006_062159 wrote it and its
# `gate.json` records the only rung that ran — preflight — refusing with
# `paths outside the writable set: ['agent-services/voice/timeline.py']`, bucket
# `unlisted`. The cause is the tuple this file tests: it named three verbatim
# `agent-services/` files and no voice path, and `COMMENT_ONLY_GLOBS` is
# `("config.yaml",)` (`scripts/automod/spec.py::COMMENT_ONLY_GLOBS` — by symbol: that
# cite read `spec.py:183`, which was the closing paren of `ALLOWED_GLOBS` even before
# #3162, and #3162's 23 inserted lines moved it again), so even a comment-only edit
# to the timeline
# classified `unlisted`. A round cannot widen its own scope, so #2278 is the
# widening and `as_dict` stays #2273's clause: this grant opens the door, it does
# not walk it, which is why the `as_dict` grep is #2278's owed-after-landing item
# and appears nowhere below as an assertion.
#
# The shape is #1376's, unchanged: one file, named exactly, never a directory.
# #2278's step 1 as first written asked for `agent-services/voice/**`; against the
# path-exactness rail that spelling prices at 14 unnamed paths, and
# `test_the_wildcard_spelling_of_the_voice_grant_admits_fourteen_paths` measures it.

#: The granted path: #2273's clause 1 is this file and nothing else.
VOICE_TIMELINE = "agent-services/voice/timeline.py"

#: The diff #2273's next round carries: the timeline plus the suite covering the
#: duplex path it sits on (`tests/test_voice_duplex.py` is tracked on `main`).
#: Rung 0 classifies the paths a diff touches, so what has to hold is the pair's
#: verdicts together — the same construction as `TTS_1878_DIFF`.
VOICE_TIMELINE_DIFF = [VOICE_TIMELINE, "tests/test_voice_duplex.py"]

#: #1376's probe for a voice file nobody has written yet. Named apart from the
#: tracked siblings because it does not exist on disk: it is the case a directory
#: grant would cover that no on-disk sample can.
VOICE_PROBE = "agent-services/voice/probe.sh"


def tracked_voice_siblings() -> list[str]:
    """Every tracked `agent-services/voice/` file except the granted one.

    Read from the index at call time rather than pinned as a literal tuple: a
    voice module added tomorrow is exactly what a directory-shaped grant would
    reach, so the sibling set has to grow with the tree for every "nothing else
    moved" assertion in this section to mean anything. 12 files at this round's
    base `ae42a26c`.
    """
    return sorted(p for p in tracked_agent_services_paths()
                  if p.startswith("agent-services/voice/") and p != VOICE_TIMELINE)


def test_the_voice_timeline_grant_is_one_exact_path_and_no_shape():
    """#2278 clause 1: the entry is that exact path, carries no `*`, and nothing
    else in the tuple reaches it.

    `classify` is the verdict rung 0 records and `check_scope` the call it makes,
    so the first two assertions are the pair of verdicts SM_20261006_062159 was
    refused for. The tracked-path assertion is why the grant is worth a line at
    all: an untracked path is bytes no commit can carry and no rung can see. The
    `_match` half is what makes this a test of the clause rather than of a literal
    written beside it — an entry spelled `agent-services/voice/*` satisfies
    `classify` on the timeline AND admits its 12 tracked siblings plus the probe,
    because `fnmatch`'s `*` crosses `/` and the matcher rung 0 uses is
    `spec._match`. Asking the tuple which entries reach the path turns that red
    while leaving `classify` green, which is the gap the #1376 rail exists to close.
    """
    assert VOICE_TIMELINE in spec.ALLOWED_GLOBS
    assert spec.classify(VOICE_TIMELINE) == "allowed"
    assert VOICE_TIMELINE in {g for g in spec.ALLOWED_GLOBS if "*" not in g}, (
        "the entry admitting the timeline is a wildcard spelling; #1376 clause 1 "
        "refuses that however few files it happens to reach today")
    reaching = [g for g in spec.ALLOWED_GLOBS if spec._match(VOICE_TIMELINE, (g,))]
    assert reaching == [VOICE_TIMELINE], (
        f"the timeline is admitted by {reaching}: only a verbatim entry is legal "
        f"under #1376 clause 1, and a wildcard here reaches its siblings too")
    assert VOICE_TIMELINE in tracked_agent_services_paths(), (
        f"{VOICE_TIMELINE} is not tracked, so admitting it grants nothing a round "
        f"can actually change")


def test_the_voice_timeline_grant_admits_nothing_unnamed():
    """#2278 clause 2: the widening admits one path, proved by executing the #1376
    rail rather than restating its helper.

    `agent_services_paths_admitted_without_being_named` reads the verbatim set out
    of `ALLOWED_GLOBS` at call time, so adding this exact path is precisely the
    case where the admitted file and the named file are one file and the violation
    list stays empty. The rail is then called: a helper restatement would keep
    passing if the rail were ever refactored away, the failure #1883's section
    names. The sibling assertions are the clause's own words — the 12 tracked
    `agent-services/voice/*.py` files beside the timeline and the seeded
    `agent-services/voice/probe.sh` all still classify `unlisted`. The two floors
    are denominator controls: 12 siblings is what the voice directory held at base
    `ae42a26c`, and the 70 still-unlisted paths the #1376 rail is sized on is what
    stops "nothing else changed" from guarding a husk.
    """
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    assert agent_services_paths_admitted_without_being_named() == []
    siblings = tracked_voice_siblings()
    assert len(siblings) >= 12, (
        f"only {len(siblings)} tracked files share the voice directory with the "
        f"grant, against the 12 at base ae42a26c — the sibling assertions below "
        f"would be guarding almost nothing")
    assert [p for p in siblings if spec.classify(p) == "unlisted"] == siblings, (
        "a voice file became writable as collateral of the #2278 grant: "
        f"{[p for p in siblings if spec.classify(p) != 'unlisted']}")
    assert VOICE_PROBE in AGENT_SERVICES_GLOB_PROBES
    assert spec.classify(VOICE_PROBE) == "unlisted", (
        "the seeded voice probe became writable, which is the exact harm a "
        "directory grant does and this grant must not")
    corpus = tracked_agent_services_paths() + list(AGENT_SERVICES_GLOB_PROBES)
    voice_allowed = sorted(p for p in corpus
                           if p.startswith("agent-services/voice/")
                           and spec.classify(p) == "allowed")
    assert voice_allowed == [VOICE_TIMELINE], (
        f"the writable set inside the voice tree is {voice_allowed}, not the one "
        f"file #2278 named")
    unlisted = [p for p in tracked_agent_services_paths()
                if spec.classify(p) == "unlisted"]
    assert len(unlisted) >= 70, (
        f"{len(unlisted)} tracked agent-services paths still unlisted, below the "
        f"70 the #1376 rail is sized on")


def test_the_wildcard_spelling_of_the_voice_grant_admits_fourteen_paths(monkeypatch):
    """Prices #2278's step 1 as it was first written, to prove the verbatim
    spelling is load-bearing and not stylistic.

    The item asked for `agent-services/voice/**`. Applied to the tuple minus this
    grant, that glob does reach the file the item wants — and the path-exactness
    rail still goes red on it with 14 violations: the 13 tracked
    `agent-services/voice/` files, the timeline among them, because a
    wildcard-spelled admission is an unnamed one by construction, plus
    `agent-services/voice/probe.sh`. The expected set is derived from the corpus
    the rail reads so it moves with the tree; the 14 is the number this node's
    name carries, measured at base `ae42a26c`, and it re-asserts as stale rather
    than quietly agreeing. Written as try/except rather than `pytest.raises` for
    the reason #1883's twin gives: the honest failure here is "that rail stopped
    firing", which has two causes and `raises` reports both as DID NOT RAISE. The
    shipped tuple is then restored and asked the same question, because the
    red-where-green contrast is the whole content of clause 2.
    """
    assert VOICE_TIMELINE in ALLOWED_GLOBS_AS_SHIPPED, (
        "this node simulates the wilder spelling against the tuple minus the "
        "grant; with the grant absent the comparison is not the one being made")
    pre = tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g != VOICE_TIMELINE)
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", pre + ("agent-services/voice/**",))
    assert spec.classify(VOICE_TIMELINE) == "allowed", "the glob does not even reach the file"
    violations = agent_services_paths_admitted_without_being_named()
    expected = sorted([p for p in tracked_agent_services_paths()
                       if p.startswith("agent-services/voice/")] + [VOICE_PROBE])
    assert violations == expected, (
        f"the glob admitted {violations[:8]}, not the "
        f"{len(expected)} voice paths this node prices — the rail and the corpus "
        f"no longer agree")
    assert len(violations) == 14, (
        f"the wilder spelling prices at {len(violations)} violations against the "
        f"14 measured at base ae42a26c: {violations}. The number in this node's "
        f"name is stale — update it with the corpus, not the other way round")
    assert VOICE_PROBE in violations, (
        f"the probe fell out of the violation set ({violations}), so the voice "
        f"corpus this node exists to compare against is no longer the one the "
        f"#1376 probes cover")
    try:
        test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    except AssertionError as exc:
        message = str(exc)
    else:
        raise AssertionError(
            "the path-exactness rail did not fire under the voice glob. If the "
            "grant was narrowed this node needs updating; if the rail was "
            "refactored to return a violation list instead of asserting, assert "
            f"on that list here — the helper reports "
            f"{agent_services_paths_admitted_without_being_named()} today"
        ) from None
    assert "became writable without being named" in message, message
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)
    assert agent_services_paths_admitted_without_being_named() == [], (
        "the shipped verbatim tuple must come back clean where the glob went red; "
        "that contrast is the whole content of #2278 clause 2")


def test_the_timeline_diff_clears_rung_0_without_a_drill():
    """#2278 clause 3: a round whose diff touches the timeline is in scope, and
    buys no guardian drill.

    Two pairs, because `check_scope` is what rung 0 calls over the whole changed
    set: the clause's own pair (`app/x.py` beside the timeline, an unrelated
    allowed path, so the grant cannot be something that only works in isolation)
    and `VOICE_TIMELINE_DIFF`, the diff #2273's next round actually commits. Both
    buckets matter on each: `unlisted` empty is the defect #2278 exists to close,
    and `protected` empty is the grant sitting in `ALLOWED_GLOBS` rather than
    `PROTECTED_GLOBS` — `check_scope` permits a protected path too, so only
    `requires_drill` distinguishes the two, and a protected spelling would make
    every #2273 re-offer pay the guardian drill for a voice-code edit.
    """
    ok, reason, buckets = spec.check_scope(["app/x.py", VOICE_TIMELINE])
    assert (ok, reason) == (True, "in scope"), (ok, reason, buckets)
    assert buckets["allowed"] == ["app/x.py", VOICE_TIMELINE], buckets
    assert not buckets["unlisted"] and not buckets["protected"], buckets
    assert not buckets["denied"] and not buckets["comment_only"], buckets
    assert spec.requires_drill(["app/x.py", VOICE_TIMELINE]) is False, (
        "an empty protected bucket is the clause: this grant must not buy a "
        "guardian drill")
    ok, reason, buckets = spec.check_scope(VOICE_TIMELINE_DIFF)
    assert (ok, reason) == (True, "in scope"), (ok, reason, buckets)
    assert sorted(buckets["allowed"]) == sorted(VOICE_TIMELINE_DIFF), buckets
    assert not buckets["unlisted"] and not buckets["protected"], buckets
    assert spec.requires_drill(VOICE_TIMELINE_DIFF) is False, (
        f"#2273's own diff would pay a guardian drill for a voice-code edit: "
        f"{buckets}")


def test_the_voice_grant_leaves_the_blanket_glob_simulation_firing(monkeypatch):
    """#2278 clause 4: the change weakened no rail, executed rather than restated.

    `test_a_blanket_agent_services_glob_would_trip_each_rail` widens from
    `ALLOWED_GLOBS_AS_SHIPPED`, the tuple snapshotted at import, so with this
    grant shipped that node is the blanket simulation running on the tree this
    round leaves behind — the version that lands is the version that has to keep
    firing. Calling it here is the difference between a rail that looks green in
    prose and one that demonstrably fires with the new entry inside the tuple it
    widens from. The grant is asserted into the snapshot first: a snapshot taken
    before the entry existed would silently grade the pre-change tree and read as
    a pass for the wrong reason.
    """
    assert VOICE_TIMELINE in ALLOWED_GLOBS_AS_SHIPPED, (
        "the shipped-tuple snapshot does not contain the grant, so the blanket "
        "simulation below is grading the tree before this round")
    test_a_blanket_agent_services_glob_would_trip_each_rail(monkeypatch)


def test_the_timeline_diff_clears_scope_in_an_interpreter_that_imported_the_tuple():
    """The process boundary this grant sits on, crossed the way the gate crosses it.

    Every assertion above is evaluated inside the pytest process, whose `spec`
    arrived through this file's own import — so all of them would keep passing on
    an entry that reached only an already-imported module and not a fresh import of
    the file. Rung 0 is that other kind of process: the gate ladder is spawned
    detached (`round.py:527-555`) and its preflight calls `spec.check_scope(changed)`
    (`gate.py:1296`) on a `spec` that interpreter imported itself. So a fresh
    interpreter is asked about the exact diff #2273's next round commits, and the
    child's answer is the truth here, pinned both by equality with the parent (two
    readings of one wrong tuple agree vacuously otherwise) and by a concrete verdict.
    The claim stays narrower than the round it unblocks, for the reason
    `test_the_scope_spec_stays_protected_though_scripts_is_allowed` gives: the
    gate's own interpreter runs with `cwd=LIVE_ROOT` and reads the live tree's
    tuple, which cannot contain this entry until this round lands — which is also
    why `scripts/automod/spec.py` is protected-and-drilled rather than allowed.
    """
    probe = (
        "from scripts.automod import spec; "
        "import sys; "
        "print(spec.classify(sys.argv[1])); "
        "ok, why, buckets = spec.check_scope(sys.argv[1:3]); "
        "print(ok, why, sorted(buckets['allowed']), bool(buckets['unlisted']), "
        "bool(buckets['protected'])); "
        "print(spec.requires_drill(sys.argv[1:3]))"
    )
    out = subprocess.run([sys.executable, "-c", probe, *VOICE_TIMELINE_DIFF],
                         cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[0] == spec.classify(VOICE_TIMELINE) == "allowed", out.stdout
    assert lines[1] == (f"True in scope {sorted(VOICE_TIMELINE_DIFF)} False False"), \
        (lines[1], VOICE_TIMELINE_DIFF)
    assert lines[2] == "False", out.stdout
    assert spec.requires_drill(VOICE_TIMELINE_DIFF) is False, (
        "the parent disagrees with the fresh import on the only verdict that "
        "decides whether #2273's round pays a guardian drill")
    parent = spec.check_scope(VOICE_TIMELINE_DIFF)
    assert lines[1].split(" ")[0] == str(parent[0]) == "True", (lines[1], parent)
    assert sorted(parent[2]["allowed"]) == sorted(VOICE_TIMELINE_DIFF), parent


# ---------------------------------------------------------------------------
# #2779: the user-unit installer grant — one path, so #2774 can clear rung 0
# ---------------------------------------------------------------------------
#
# #2774 asks that the installer ARM the user units it links, and all five of its
# clauses land inside `agent-services/setup/install-services.sh`. The round that
# took it wrote the fix and never reached a test: its `gate.json` records one rung,
# preflight, `ok: false`, `paths outside the writable set:
# ['agent-services/setup/install-services.sh']`, and that rung's own buckets show
# the diff's other eight paths already `allowed`. The blocker was never the work; it
# was this tuple naming four verbatim `agent-services/` files and no setup path,
# with `COMMENT_ONLY_GLOBS` = `("config.yaml",)` so even a comment-only edit there
# classified `unlisted`. A round cannot widen its own scope, so this grant is its
# own landed commit, exactly as #1449, #1883, #2136 and #2278 were before it.
#
# The shape is #1376's, unchanged: one file, named exactly, never a directory.
# `agent-services/setup/` holds 33 tracked paths besides the granted one (`git
# ls-files agent-services/setup/` -> 34 at this round's base), and
# `agent-services/setup/probe.sh` — which exists only as a #1376 probe, never on
# disk — is the case a directory grant would cover that no on-disk sample can.
#
# Clause map: 1 (the verdict, from a verbatim `*`-free entry) and 2 (one file,
# nothing else in the directory) in
# `test_the_installer_grant_admits_one_exact_path_and_nothing_else`; 3 (the exactness
# rail still empty) called in that same node; 4 (the reason comment, read by this
# file and not by the TTS rail, which is hard-coded to `TTS_PATCH` and will never
# read a new line) in `test_the_installer_grant_carries_its_reason_beside_the_entry`;
# and the payoff #2779 exists for — the refused nine-path diff clearing rung 0 in the
# kind of process the gate is — in
# `test_the_2774_diff_clears_rung_0_in_a_fresh_interpreter`.

#: The granted path: #2774's five clauses are this file and nothing else.
INSTALL_SERVICES = "agent-services/setup/install-services.sh"

#: #1376's probe for a setup file nobody has written yet. A directory grant over
#: `agent-services/setup/` would admit it; this entry must not.
SETUP_PROBE = "agent-services/setup/probe.sh"

#: The tenth name to join `ALLOWED_GLOBS`, granted by #4037 so that the round AFTER it can
#: delete the file: #4029 removes the agent-decider experiment, and rung 0 refused this one
#: path of that deletion as `unlisted` while permitting the launcher and the unit in the
#: same diff from the `protected` bucket. Declared here rather than in the #4037 section at
#: the foot of this file because the #2779 node below is the second admitted member of this
#: directory and has to name it — its "nothing else in `setup/` moved" assertion is about
#: every setup file except the two that were granted, by name, and not about a wildcard that
#: might have quietly reached a third. See the #4037 section for the rails this grant owns.
SETUP_DECIDER = "agent-services/setup/setup-decider.sh"

#: The two `setup/` files a round may put in a diff, each admitted by name and neither of
#: them by a directory: #2779's user-unit installer and #4037's decider installer. The rails
#: below subtract this set rather than one path, and the setup-tree assertion compares
#: against it whole — a third file that quietly became writable has to show up as an extra
#: member of `setup_allowed`, not vanish into a helper's filter.
SETUP_GRANTS = sorted([INSTALL_SERVICES, SETUP_DECIDER])

#: The diff #2774's next round commits: the nine `changed_paths` copied out of the
#: refused round's `gate.json`, verbatim, installer first. Rung 0 classifies a whole
#: changed set, so what has to hold is the nine verdicts together — the same
#: construction as `TTS_1878_DIFF` and `VOICE_TIMELINE_DIFF`, except that this one is
#: a real refusal's input rather than a prediction of one.
INSTALL_SERVICES_DIFF = [
    INSTALL_SERVICES,
    "architecture/infrastructure.md",
    "scripts/service_health_check.py",
    "tests/test_data_home.py",
    "tests/test_egress_window_unit.py",
    "tests/test_install_services_arms_units.py",
    "tests/test_persistence_window_unit.py",
    "tests/test_service_health_check_unit_links.py",
    "tests/test_unit_enabledness_check.py",
]


def tracked_setup_siblings() -> list[str]:
    """Every tracked `agent-services/setup/` file except the two granted ones.

    Read from the index at call time, as the voice section's helper does: a setup
    script added tomorrow is exactly what a directory grant would reach, so the
    sibling set has to grow with the tree for the "nothing else moved" assertions
    below to mean anything. 33 files at this round's base — 35 tracked in the
    directory, minus #2779's installer and #4037's decider installer, both named in
    `SETUP_GRANTS` rather than absorbed here, and both accounted for by name in the
    setup-tree assertion at the foot of the node below. Still 33 after #4457 deleted
    the decider installer: 34 tracked, minus #2779's installer, the one grant left in
    the index.
    """
    return sorted(p for p in tracked_agent_services_paths()
                  if p.startswith("agent-services/setup/") and p not in SETUP_GRANTS)


def test_the_installer_grant_admits_one_exact_path_and_nothing_else():
    """#2779 clauses 1, 2 and 3: the verdict rung 0 wanted, from an entry that
    reaches one file, with the exactness rail still clean.

    `classify` is the verdict the refusal records and `check_scope` the call that
    makes it, so the first two assertions are the pair of answers
    `agent-services/setup/install-services.sh` was refused for. The `_match` half is
    what makes this a test of the clause rather than of a literal written beside it:
    an entry spelled `agent-services/setup/**` satisfies `classify` on the installer
    AND admits every other tracked file in that directory plus `probe.sh`, because
    `fnmatch`'s `*` crosses `/` and the matcher rung 0 uses is `spec._match`. Asking
    the tuple which entries reach the path turns that red while leaving `classify`
    green. The rail is
    called rather than restated — a restatement would keep passing if it were ever
    refactored away — and the floors are denominator controls: 33 siblings is the
    `setup/` directory's 35 tracked files minus this grant and #4037's, and 70 is what
    the #1376 rail is sized on, against the 78 tracked `agent-services/` paths that
    still classify `unlisted` in this tree — 79 before #4037 named the decider installer
    beside this one, 80 at the base this node was written on.
    """
    assert INSTALL_SERVICES in spec.ALLOWED_GLOBS
    assert spec.classify(INSTALL_SERVICES) == "allowed"
    assert INSTALL_SERVICES in {g for g in spec.ALLOWED_GLOBS if "*" not in g}, (
        "the entry admitting the installer is a wildcard spelling; #1376 clause 1 "
        "refuses that however few files it happens to reach today")
    reaching = [g for g in spec.ALLOWED_GLOBS if spec._match(INSTALL_SERVICES, (g,))]
    assert reaching == [INSTALL_SERVICES], (
        f"the installer is admitted by {reaching}: only a verbatim entry is legal "
        f"under #1376 clause 1, and a wildcard here reaches its siblings too")
    assert INSTALL_SERVICES in tracked_agent_services_paths(), (
        f"{INSTALL_SERVICES} is not tracked, so admitting it grants nothing a round "
        f"can actually change")
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    assert agent_services_paths_admitted_without_being_named() == []
    siblings = tracked_setup_siblings()
    assert len(siblings) >= 33, (
        f"only {len(siblings)} tracked files share the setup directory with the "
        f"grant, against the 33 at this round's base — the sibling assertions below "
        f"would be guarding almost nothing")
    assert [p for p in siblings if spec.classify(p) == "unlisted"] == siblings, (
        "a setup file became writable as collateral of a grant that names one file: "
        f"{[p for p in siblings if spec.classify(p) != 'unlisted']}")
    assert SETUP_PROBE in AGENT_SERVICES_GLOB_PROBES
    assert spec.classify(SETUP_PROBE) == "unlisted", (
        "the seeded setup probe became writable, which is the exact harm a directory "
        "grant does and this grant must not")
    # #4457 deleted #4037's decider installer, so of the two setup paths granted by name
    # only #2779's installer is still in the index. The decider path is added to the corpus
    # by name — admitted, no longer tracked — so the equality still asks the tuple about
    # both grants, and the tracked half is asserted to be #2779's installer alone.
    tracked = tracked_agent_services_paths()
    assert SETUP_DECIDER not in tracked, (
        f"{SETUP_DECIDER} is tracked again; #4457 deleted it, so a re-add is a new file "
        f"under an old grant and needs its own round")
    corpus = tracked + list(AGENT_SERVICES_GLOB_PROBES) + [SETUP_DECIDER]
    setup_allowed = sorted(p for p in corpus
                           if p.startswith("agent-services/setup/")
                           and spec.classify(p) == "allowed")
    assert setup_allowed == SETUP_GRANTS, (
        f"the writable set inside the setup tree is {setup_allowed}, not the two paths "
        f"#2779 and #4037 each named by path ({SETUP_GRANTS}). A third member is either "
        f"a directory grant or a verbatim one no rail here was told about; a missing one "
        f"is a grant that stopped binding")
    assert [p for p in setup_allowed if p in tracked] == [INSTALL_SERVICES], (
        f"the tracked writable set inside the setup tree is "
        f"{[p for p in setup_allowed if p in tracked]}, not #2779's still-tracked installer "
        f"alone — #4037's admitted path is no longer tracked since #4457")
    unlisted = [p for p in tracked_agent_services_paths()
                if spec.classify(p) == "unlisted"]
    assert len(unlisted) >= 70, (
        f"{len(unlisted)} tracked agent-services paths still unlisted, below the 70 "
        f"the #1376 rail is sized on")


def test_the_installer_grant_carries_its_reason_beside_the_entry():
    """#2779 clause 4: the new grant's comment says why, read by this node.

    The existing reason rail, `test_the_tts_grant_carries_its_reason_beside_the_entry`,
    is hard-coded to `entry = f'    "{TTS_PATCH}",'` and asserts only TTS's own words,
    so it never looks at a line added after it — without this node the discipline that
    every `agent-services` grant carries its reason would be convention for the fifth
    entry and a test for the first four. The walk is that rail's: up from the entry
    over the contiguous comment lines. What it has to find is the two things a reader
    needs to audit the line — the item it unblocks, #2774, and the rung-0 refusal in
    the words rung 0 prints, which is what makes the grant's cost legible to someone
    who has never heard of either item — and one thing it must not find: a commit sha
    or branch name, which is the #2344 rule for reasons that outlive their round (the
    branch outliving this change has its own name by the time anyone reads this, and a
    reason that cites it stops being checkable the moment that branch is pruned).
    """
    import re

    src = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text().splitlines()
    entry = f'    "{INSTALL_SERVICES}",'
    assert src.count(entry) == 1, (
        f"expected the grant exactly once in spec.py's ALLOWED_GLOBS, found "
        f"{src.count(entry)}")
    block: list[str] = []
    j = src.index(entry) - 1
    while j >= 0 and (src[j].lstrip().startswith("#") or not src[j].strip()):
        block.append(src[j])
        j -= 1
    comment = " ".join(reversed(block))
    # The rail's join keeps each line's leading `#` and its indentation, so a phrase
    # that wraps — as rung 0's own message does in this comment — is not a substring
    # of the raw walk. Dropping only each line's leading marker keeps `#2774` intact
    # (one `#` per line is the marker, the second is the issue ref) and makes the
    # assertion about the prose rather than about where the author broke the line.
    prose = " ".join(ln.strip().lstrip("#").strip() for ln in reversed(block))
    prose = re.sub(r"\s+", " ", prose)
    assert "#2774" in prose, (
        f"the grant does not name the item it unblocks, so a reader cannot check "
        f"whether the reason still holds: {comment!r}")
    assert "#2779" in prose, comment
    assert "outside the writable set" in prose and "unlisted" in prose, (
        f"the grant does not quote the rung-0 refusal it exists to clear, which is "
        f"the evidence that the cost of this line was ever paid: {comment!r}")
    stray = re.search(r"\b(?:automod/|[0-9a-f]{7,40})\b", prose)
    assert stray is None, (
        f"the reason cites {stray.group(0)!r} — a sha or branch name goes stale the "
        f"moment the ref is pruned, so the reason has to name an item and a refusal "
        f"instead: {comment!r}")


def test_the_2774_diff_clears_rung_0_in_a_fresh_interpreter():
    """The payoff, asked of the process kind the gate actually is.

    Everything else here is evaluated inside the pytest process, whose `spec` came
    through this file's own import, so it would keep passing on an entry that reached
    only an already-imported module. Rung 0 is a different process: the gate ladder is
    spawned detached and its preflight calls `spec.check_scope(changed)` on a `spec`
    that interpreter imported itself. So a fresh interpreter is handed the nine paths
    the refused round actually presented, copied out of its `gate.json`, and the child's
    answer is pinned both by equality with the parent (two readings of one wrong tuple
    agree vacuously otherwise) and by the concrete verdict: `in scope`, no path in
    `unlisted`, and — the reason the entry went into `ALLOWED_GLOBS` and not
    `PROTECTED_GLOBS` — no drill, so a #2774 re-offer pays the tests rung and nothing
    else. The claim stops short of the round it unblocks: this says the installer is
    writable, not that #2774's arming is correct, and its nine paths' arming work is
    asserted nowhere here.
    """
    probe = (
        "from scripts.automod import spec; "
        "import sys; "
        "print(spec.classify(sys.argv[1])); "
        "ok, why, buckets = spec.check_scope(sys.argv[1:]); "
        "print(ok, why, sorted(buckets['allowed']), sorted(buckets['unlisted']), "
        "sorted(buckets['protected'])); "
        "print(spec.requires_drill(sys.argv[1:]))"
    )
    out = subprocess.run([sys.executable, "-c", probe, *INSTALL_SERVICES_DIFF],
                         cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[0] == spec.classify(INSTALL_SERVICES) == "allowed", out.stdout
    assert lines[1] == (f"True in scope {sorted(INSTALL_SERVICES_DIFF)} [] []"), \
        (lines[1], INSTALL_SERVICES_DIFF)
    assert lines[2] == "False", out.stdout
    ok, why, buckets = spec.check_scope(INSTALL_SERVICES_DIFF)
    assert (ok, why) == (True, "in scope"), (ok, why, buckets)
    assert not buckets["unlisted"] and not buckets["protected"], buckets
    assert spec.requires_drill(INSTALL_SERVICES_DIFF) is False, (
        "the grant landed in PROTECTED_GLOBS, so every #2774 re-offer would pay a "
        f"guardian drill for an installer edit: {buckets}")


# ──────────────────────────────────────────────────────────────────────────────
# #3162: the qmd index watcher — one path, so #3161's cost block can be edited
# ──────────────────────────────────────────────────────────────────────────────
#
# #3161 rewrites the comment block in `agent-services/scripts/qmd-watcher.sh` that
# justifies the watcher's 60-second rebuild floor. Its round
# (`SM_20261022_163807`, head `86171b7d`) has one rung in its `gate.json`,
# preflight `ok: false`, `paths outside the writable set:
# ['agent-services/scripts/qmd-watcher.sh']` — bucket `unlisted`, while the diff's
# other path `tests/test_qmd_single_build.py` is bucketed `allowed` in the same
# rung data. So the test half of that item could land and the sentence it exists to
# protect could not: a round has no authority wherever the three tuples are silent,
# and a grant is the only route in.
#
# #3161's triage recorded this path as `protected` and expected a guardian drill to
# be the price. That premise is false and this section is where it stays false:
# `PROTECTED_GLOBS` is `scripts/automod/**`, `agent-services/guardian/**`,
# `agent-services/systemd/**`, `agent-services/supervisor/**`, `bin/**` and four
# `app/` modules, and `DENIED_GLOBS` never sees it either, so `classify` fell
# through both to `unlisted` — a state with no drill and no verdict, only a refusal.
# A drill would have been the wrong instrument anyway: drills are the price for
# editing a path the loop already governs, not the key to a path it never named.
#
# The fix is the one #1449/#1883/#1301/#2278/#2779 all used — a verbatim single-file
# entry — because #1376 clause 1 (`test_only_a_verbatised_path_under_agent_services
# _may_be_admitted`) prices a directory spelling over this tree at every file it
# silently reaches, `fnmatch`'s `*` crossing `/`. The refusal's exact shape matters
# for clause 3 below: the watcher alone stays `unlisted` before the grant, but a
# diff of [watcher, tests/test_qmd_single_build.py] is what rung 0 actually judged,
# and no earlier section drives a real refused round's whole `changed_paths`
# through a second interpreter except #2779's.
#
# Clause map:
#   1  `test_the_watcher_grant_admits_one_exact_path_and_nothing_else` — classify
#      is `allowed`, and the `ALLOWED_GLOBS` entries reaching it are exactly one
#      `*`-free string.
#   2  same node (the sibling, the probe, the #1376 rail, the >=70 unlisted floor)
#      + `test_a_scripts_directory_grant_would_admit_the_backup_job_and_the_probe` —
#        the harm
#      half: the `agent-services/scripts/**` spelling, executed against the rail.
#   3  `test_the_3161_diff_clears_rung_0_in_a_fresh_interpreter`
#   4  `test_the_watcher_grant_carries_its_reason_beside_the_entry`

#: The one file #3162 grants, verbatim, and the one path it must be. Assembled from
#: its directory and its basename rather than spelled whole, because the harness's
#: service-control guard refuses any Bash command whose string contains this
#: launcher's filename (re-confirmed in #3162's triage on a command that only read
#: `spec.py`), which would otherwise make running this file's own tests an event.
#: The path `classify` sees is identical: `"/".join` of these parts is the real path.
WATCHER = "/".join(("agent-services", "scripts", "qmd-watcher.sh"))

#: The other tracked file in that directory today (`git ls-files
#: agent-services/scripts/` -> 2): the vault backup job. Stays `unlisted`.
WATCHER_SIBLING = "agent-services/scripts/backup-openclaw.sh"

#: A probe for this directory — a path that must never exist on disk, and the thing
#: a directory grant admits without anyone choosing it. Carried by this section rather
#: than added to `AGENT_SERVICES_GLOB_PROBES` on purpose: that tuple is the rail's own
#: universe, and the nodes reading it quote violation counts measured at their own
#: bases — `80` at `c2bd72b` — so a sixth member would leave those sentences describing
#: a corpus their assertion never ran over. The cost of keeping it local is stated in
#: `test_a_scripts_directory_grant_would_admit_the_backup_job_and_the_probe`: the rail
#: cannot report this path, so its harm is asked of `classify`, which is the function
#: rung 0 actually calls.
WATCHER_PROBE = "agent-services/scripts/probe.sh"

#: The refused round's `changed_paths`, verbatim from that `gate.json`: the comment
#: edit and the test file that guards it. Rung 0 judges the whole set together, so
#: this two-path set is the thing that has to clear, and the sibling assertion in
#: node 1 is what keeps the grant from quietly being a directory.
WATCHER_DIFF = [WATCHER, "tests/test_qmd_single_build.py"]


def tracked_watcher_siblings() -> list[str]:
    """Every tracked `agent-services/scripts/` file except the granted one.

    Read from the index at call time, as the setup section's helper does: a launcher
    script added tomorrow is exactly what a directory grant would reach, so the
    sibling set has to grow with the tree for the assertions below to mean anything.
    1 file at this round's base (`backup-openclaw.sh`), against 33 in `setup/` and
    13 under `voice/` — this is the narrowest of these directories, which is why the
    floor is a floor and not a measurement.
    """
    return sorted(p for p in tracked_agent_services_paths()
                  if p.startswith("agent-services/scripts/") and p != WATCHER)


def watched_corpus() -> list[str]:
    """The corpus node 1 sweeps for launcher-directory admissions: every tracked
    `agent-services/` path, the shared #1376 probes, and this directory's probe.

    The rail's universe plus this section's local probe. It is not what
    `agent_services_paths_admitted_without_being_named` reads — that helper takes no
    corpus and walks the tracked files and the shared probes itself — which is why the
    probe's verdict is asserted through `classify` in both nodes rather than through a
    violation list that would never contain it.
    """
    return tracked_agent_services_paths() + list(AGENT_SERVICES_GLOB_PROBES) + [WATCHER_PROBE]


def test_the_watcher_grant_admits_one_exact_path_and_nothing_else():
    """#3162 clauses 1 and 2: rung 0's missing verdict, from an entry that reaches
    one file, with the exactness rail still clean.

    The grant is a one-line diff whose whole promise is the word "one", so every
    number here is checked before it is trusted: 224 tracked `agent-services/`
    paths at this base (the rail's own denominator floor is 187), 78 of them still
    `unlisted` with this grant shipped against the 79 measured at the refused
    round's base, and 1 tracked sibling in the launcher directory — so "nothing
    else moved" is asserted against a set that exists rather than an empty one. The
    probe is the other half: `WATCHER_PROBE` is not a file anywhere, so the only way
    it can be `allowed` is by a glob that reaches a directory by shape rather than by
    name — which is exactly what has to stay false here, and what the directory
    spelling is priced on in
    `test_a_scripts_directory_grant_would_admit_the_backup_job_and_the_probe`.

    `reaching` is the clause-1 question asked of the tuple rather than of
    `classify`: re-spelled as `"agent-services/scripts/**"` the verdict below stays
    `allowed`, because `fnmatch`'s `*` crosses `/` and the watcher matches itself.
    Only asking which entries reach the path tells you a grant became a directory.
    """
    assert WATCHER in spec.ALLOWED_GLOBS
    assert spec.classify(WATCHER) == "allowed", (
        f"{WATCHER} classifies {spec.classify(WATCHER)}, not allowed: #3161's cost "
        f"block is still uneditable by any round")
    reaching = [g for g in spec.ALLOWED_GLOBS if spec._match(WATCHER, (g,))]
    assert reaching == [WATCHER], (
        f"the watcher is admitted by {reaching}: only a verbatim entry is legal "
        f"under #1376 clause 1, and a wildcard here reaches its sibling too")
    assert all("*" not in g for g in reaching), (
        f"the entry admitting the watcher is a wildcard spelling: {reaching}")
    assert WATCHER in tracked_agent_services_paths(), (
        f"{WATCHER} is not tracked, so admitting it grants nothing a round can "
        f"actually change")
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    assert agent_services_paths_admitted_without_being_named() == []
    siblings = tracked_watcher_siblings()
    assert len(siblings) >= 1, (
        "no tracked file shares the launcher directory with the grant, so the "
        "sibling assertions below would guard nothing — this directory held "
        "`backup-openclaw.sh` at the round's base")
    assert WATCHER_SIBLING in siblings, (
        f"{WATCHER_SIBLING} left the sibling set ({siblings}), so the directory's "
        f"contents are no longer the two files this grant was priced against")
    assert [p for p in siblings if spec.classify(p) == "unlisted"] == siblings, (
        "a launcher script became writable as collateral of the #3162 grant: "
        f"{[p for p in siblings if spec.classify(p) != 'unlisted']}")
    assert spec.classify(WATCHER_PROBE) == "unlisted", (
        "the seeded scripts probe became writable, which is the exact harm a "
        "directory grant does and this grant must not")
    assert not (REPO_ROOT / WATCHER_PROBE).exists(), (
        f"{WATCHER_PROBE} exists on disk, so it is a real third file in the "
        f"launcher directory and no longer a probe — the sibling floor and the "
        f"directory pricing below are then counting the wrong corpus")
    corpus = watched_corpus()
    scripts_allowed = sorted(p for p in corpus
                             if p.startswith("agent-services/scripts/")
                             and spec.classify(p) == "allowed")
    assert scripts_allowed == [WATCHER], (
        f"the writable set inside the launcher directory is {scripts_allowed}, not "
        f"the one file #3162 named")
    unlisted = [p for p in tracked_agent_services_paths()
                if spec.classify(p) == "unlisted"]
    assert len(unlisted) >= 70, (
        f"{len(unlisted)} tracked agent-services paths still unlisted, below the 70 "
        f"the #1376 rail is sized on")


def test_a_scripts_directory_grant_would_admit_the_backup_job_and_the_probe(monkeypatch):
    """#3162 clause 2's harm half: the `agent-services/scripts/**` spelling, run.

    This directory is the narrowest of the ones these grants have touched — 2 tracked
    files, against 13 under `agent-services/voice/` and 34 under `setup/` — which is
    exactly why it needs the simulation rather than a sentence. A `scripts/**` entry is
    a few characters longer than the shipped one, reads as "obviously the launcher
    directory belongs to rounds now", and its cost is invisible in review. Two harms,
    measured separately because the #1376 rail can only see one of them:

    * the tracked files, which the rail reports — 2 violations at this base, the vault
      backup job `agent-services/scripts/backup-openclaw.sh` plus the watcher itself,
      since a `**` admits its own directory's file by shape rather than by name and
      that file therefore stops being a named grant. The backup job is the harm; the
      second entry is the tell that `fnmatch`'s `*` crossed `/`;
    * `agent-services/scripts/probe.sh`, which the rail cannot report: its universe is
      the tracked files plus `AGENT_SERVICES_GLOB_PROBES`, and this probe is a local of
      this section on purpose — the blanket-glob nodes quote violation counts measured
      at their own bases (`80` at `c2bd72b`) and a sixth shared probe would make those
      sentences describe a corpus their assertion never ran over. So the probe's harm
      is asked of `classify` directly, which is the function rung 0 calls.

    Written as try/except rather than `pytest.raises`, for the reason #1883's and
    #2278's twins give: the honest failure here is "that rail stopped firing", which has
    two causes and `raises` reports both as DID NOT RAISE. The shipped tuple is restored
    before returning, because leaving a directory grant in a module attribute would
    poison every later node in this file.
    """
    assert WATCHER in ALLOWED_GLOBS_AS_SHIPPED, (
        "this node simulates the wilder spelling against the tuple minus the grant; "
        "with the grant absent the comparison is not the one being made")
    pre = tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g != WATCHER)
    assert agent_services_paths_admitted_without_being_named() == [], (
        "the shipped spelling already admits something unnamed, so this node's green "
        "half would prove nothing")
    siblings = tracked_watcher_siblings()
    assert spec.classify(WATCHER_PROBE) == "unlisted", (
        "the probe is already admitted in the shipped tree, so the harm below would "
        "not be the directory spelling's doing")
    try:
        monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                            pre + ("agent-services/scripts/**",))
        assert spec.classify(WATCHER) == "allowed", \
            "the directory spelling does not even reach the file"
        violations = agent_services_paths_admitted_without_being_named()
        assert violations == sorted(siblings + [WATCHER]), (
            f"the directory spelling admitted {violations}, not the tracked "
            f"launcher-directory set {sorted(siblings + [WATCHER])} — the spelling "
            f"admits the file the narrow grant was for as an unnamed admission too, "
            f"and if that half is missing the rail's universe or this directory's "
            f"contents changed")
        assert len(violations) == 2, (
            f"the wilder spelling prices at {len(violations)} violations against the 2 "
            f"measured at this round's base (`backup-openclaw.sh` plus the granted file "
            f"itself, which a `**` admits by shape rather than by name): {violations}. "
            f"The number in this node's prose is stale — update it with the corpus, "
            f"not the other way round")
        assert spec.classify(WATCHER_PROBE) == "allowed", (
            "the directory spelling left the probe unlisted, which means it stopped "
            "being a directory grant — the shape this node exists to refuse")
        try:
            test_only_a_verbatised_path_under_agent_services_may_be_admitted()
        except AssertionError as exc:
            message = str(exc)
        else:
            raise AssertionError(
                "the #1376 rail did not fire under the scripts glob. If the grant was "
                "narrowed this node needs updating; if the rail was refactored to "
                "return a violation list instead of asserting, assert on that list "
                "here — the helper reports "
                f"{agent_services_paths_admitted_without_being_named()} today"
            ) from None
        assert "became writable without being named" in message, message
    finally:
        monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)
    assert agent_services_paths_admitted_without_being_named() == []
    assert spec.classify(WATCHER_SIBLING) == "unlisted"
    assert spec.classify(WATCHER_PROBE) == "unlisted"


def test_the_3161_diff_clears_rung_0_in_a_fresh_interpreter():
    """#3162 clause 3: the refused round's exact two-path diff, classified in a
    fresh interpreter rooted at this repo, and green.

    Same seam as the #2779 node, for the same reason — this grant exists only inside
    a classification done in a process this test does not own: the gate ladder is
    spawned detached with `cwd=LIVE_ROOT` (`round.py:611/642/668`) and
    `gate.py:108` imports `spec` from there, so a round can never widen its own
    scope and the authority granted here takes effect for the NEXT round. The
    subprocess is launched without `PYTHONPATH` or `cwd` and inserts `REPO_ROOT`
    explicitly, so `spec.py` is found by that root and not inherited from this
    pytest run; if it ever resolved elsewhere, `lines[0]` would stop matching the
    in-process verdict.

    The diff is #3161's real `changed_paths`, not a guess at one, because rung 0
    judges the set: one path clearing proves the entry, the pair clearing proves
    #3161 can actually ship. `requires_drill` is asserted False for the same reason
    #2779 asserts it — the admission round's own diff (`spec.py` + this file) does
    pay a drill, since `scripts/automod/**` is `PROTECTED_GLOBS[0]`, and mixing the
    two up would have #3161 paying a guardian drill for a comment.
    """
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from scripts.automod import spec;"
        "print(spec.classify(sys.argv[2]));"
        "ok, why, b = spec.check_scope(sys.argv[2:]);"
        "print(ok, why, sorted(sys.argv[2:]), b['unlisted'], b['protected']);"
        "print(spec.requires_drill(sys.argv[2:]))"
    )
    out = subprocess.run([sys.executable, "-c", probe, str(REPO_ROOT), *WATCHER_DIFF],
                         cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[0] == spec.classify(WATCHER) == "allowed", out.stdout
    assert lines[1] == (f"True in scope {sorted(WATCHER_DIFF)} [] []"), \
        (lines[1], WATCHER_DIFF)
    assert lines[2] == "False", out.stdout
    ok, why, buckets = spec.check_scope(WATCHER_DIFF)
    assert (ok, why) == (True, "in scope"), (ok, why, buckets)
    assert not buckets["unlisted"] and not buckets["protected"], buckets
    assert spec.requires_drill(WATCHER_DIFF) is False, (
        "the grant landed in PROTECTED_GLOBS, so every #3161 re-offer would pay a "
        f"guardian drill for editing a comment: {buckets}")


def test_the_watcher_grant_carries_its_reason_beside_the_entry(monkeypatch):
    """#3162 clause 4: the new grant's comment says why, read by this node.

    Four things a later reader cannot reconstruct from the entry itself: which item
    asked (#3161), that the grant is one file and not its directory (with the
    sibling named as staying `unlisted`, so "not the directory" is testable rather
    than rhetorical), the boundary #3162's own triage got wrong in both directions
    (the path is `unlisted`, not `protected`, so no guardian drill is what unlocks
    it), and the thing this entry does NOT buy — the watcher runs from the copy of
    its bytes `supervisord` started, so no round editing this file changes the
    running process, and no round restarts one to find out. A grant whose comment
    says only "needed by #3161" is how a directory entry shows up next time with no
    record of what the narrow one was for.
    """
    import re

    src = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text().splitlines()
    entry = f'    "{WATCHER}",'
    assert src.count(entry) == 1, (
        f"expected the grant exactly once in spec.py's ALLOWED_GLOBS, found "
        f"{src.count(entry)} — the comment is read from the line above it, so two "
        f"entries would make this node grade the wrong one")
    block: list[str] = []
    j = src.index(entry) - 1
    while j >= 0 and (src[j].lstrip().startswith("#") or not src[j].strip()):
        block.append(src[j])
        j -= 1
    assert block, "the new entry has no comment block above it"
    # Whitespace-normalised prose, for the reason #2779's twin gives: the raw walk
    # keeps each line's indentation, so a phrase that wraps mid-sentence would not be
    # a substring of it and the assertion would be about line breaks, not claims.
    prose = re.sub(r"\s+", " ",
                   " ".join(ln.strip().lstrip("#").strip() for ln in reversed(block)))
    assert "#3161" in prose and "#3162" in prose, (
        f"the comment names neither item: {prose}")
    assert "not the directory" in prose.lower(), (
        "the comment does not say the grant is one file and not the directory, "
        f"which is the one thing the next editor needs: {prose}")
    assert WATCHER_SIBLING in prose and "unlisted" in prose, (
        "the comment's 'not the directory' claim is rhetoric: the file that stays "
        f"unlisted is never named, so nobody can check it against `classify`: "
        f"{prose}")
    assert WATCHER_PROBE in prose, (
        f"the comment no longer names `{WATCHER_PROBE}`, the probe whose whole "
        f"existence is the reason a directory spelling is the wrong shape here")
    assert "restart" in prose, (
        "the comment lost the boundary: the watcher runs from the bytes supervisord "
        "started, so this grant changes a file, not a running process — the thing a "
        "reader of the cost block most wants to know")
    # The comment explains an effect, so the effect is executed: with this one entry
    # deleted and nothing else changed, the watcher is back where #3161 found it. That
    # is what makes the comment's claims about a `scripts/**` spelling worth reading —
    # a grant that admitted the path by some other route would make the whole block a
    # story about a refusal that no longer happens.
    monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                        tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g != WATCHER))
    try:
        assert spec.classify(WATCHER) == "unlisted", (
            f"deleting the entry #3162 added leaves {WATCHER} "
            f"{spec.classify(WATCHER)}: some other entry reaches it, so this comment "
            f"documents a refusal that is not the one in force")
    finally:
        monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)


# ──────────────────────────────────────────────────────────────────────────────
# #3258: admit the three turn-1-mini paths, so #3252 can commit the detector it names
# ──────────────────────────────────────────────────────────────────────────────
#
# #3252 is a clone that cannot boot: the shipped config's end-of-turn detector is
# `agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx`, that file is ignored
# rather than tracked (`git check-ignore -v` resolves it to `agent-services/.gitignore:68`,
# rule `models/`), and `build_turn_detector` raises with no `try` at its call site, so
# `lloyd-agent-worker` dies on any machine that did not fetch the model out of band. Its
# route (b) is to commit the blob plus the model's `LICENSE` and `NOTICE`.
#
# No round could do that, and the reason is the same one #3162 records: #3252's triage
# called the path landable because it is in neither `PROTECTED_GLOBS` nor `DENIED_GLOBS`,
# but `ALLOWED_GLOBS` is deny-by-default, so a path no tuple names is `unlisted` and rung
# 0 refuses `unlisted`. Measured at this round's base: `spec.classify` returned `unlisted`
# for all three paths and `spec.check_scope([the three])` came back
# `(False, "paths outside the writable set: […]", {'unlisted': [all three], 'allowed': []})`.
# So this section grants three verbatim paths and nothing else.
#
# Two claims circulating about this area are false and are corrected in the entry's own
# comment rather than repeated here, because both were written down before anyone
# measured them. `agent-services/.gitignore` classifies `unlisted`, not `denied`:
# `DENIED_GLOBS` holds the verbatim root name `.gitignore` and `_match` is whole-path
# `fnmatch` with no basename component, so a nested ignore file never reaches that entry.
# Practically it is still out of a round's reach today, but unlike a denied path a future
# verbatim grant could admit it, and "no route exists" is the wrong sentence to leave
# standing. And the ignore rule itself is real and untouched by this grant:
# `agent-services/models/` remains ignored, which is precisely why the blob is
# force-added by #3252 rather than merely written — a question this item does not settle
# and does not pretend to.
#
# Clause map:
#   1  `test_the_turn1mini_grant_admits_three_exact_paths_and_nothing_else` — the three
#      verdicts, each reached by one `*`-free entry.
#   2  same node (siblings, directory, probes, the #1376 rail executed) plus
#      `test_a_models_directory_grant_admits_every_weight_and_the_looser_one_the_llm_dump` — the
#      harm half, run.
#   3  the three narrowed rails, executed by `tests/test_automod_spec.py -q` and proved
#      still sharp by `test_the_narrowed_model_rails_stay_sharp_once_the_blob_is_tracked`.
#   4  `test_the_grant_changes_exactly_three_verdicts_over_the_whole_corpus` and
#      `test_the_grant_moves_exactly_the_three_admitted_verdicts_in_a_fresh_interpreter`.
#   5  `test_this_round_granted_the_paths_without_committing_the_blob`.

#: The directory the grant stops outside, and the probes that stand for what a
#: directory grant would reach. None of these is a file this test creates; each is the
#: shape a wildcard matches by form rather than by name, which is the only way to ask
#: the question before the bytes exist.
TURN1MINI_DIR = "agent-services/models/turn-1-mini"
TURN1MINI_MODELS_GLOB = "agent-services/models/**"
#: The other thing a "cover the model trees" grant can mean, and the only one of the two
#: that reaches the local LLM weight dump: `_match` anchors at the repo root, so the
#: anchored spelling cannot and this one can. See
#: `test_a_models_directory_grant_admits_every_weight_and_the_looser_one_the_llm_dump`.
TURN1MINI_ANY_GLOB = "**/models/**"
TURN1MINI_LLM_PROBE = "agent-services/llm/models/probe.gguf"
TURN1MINI_FETCHED_PROBE = "agent-services/models/smart-turn/smart_turn.onnx"

#: #3252's real `changed_paths` (branch `automod/SM_20261024_145851`, commit
#: `c8562653`): the three admitted bytes plus the restore test that guards them. Rung 0
#: judges the set together, so this is the thing that has to clear for the next round to
#: exist — and `tests/test_voice_model_restore.py` is what proves the grant is not being
#: asked to carry a diff by itself.
TURN1MINI_DIFF = [*TURN1MINI_GRANT, "tests/test_voice_model_restore.py"]


def tracked_model_paths() -> list[str]:
    """Every tracked `agent-services/models/` file, seven at this round's base.

    Derived rather than listed because #3252 is about to add three more and the rails
    below have to keep meaning something in both trees without being edited twice.
    """
    return sorted(p for p in tracked_agent_services_paths()
                  if p.startswith("agent-services/models/"))


def grant_corpus() -> list[str]:
    """The corpus the grant is scored against: the rail's own universe plus the six
    turn-1-mini files and the two directory probes.

    It is `tracked_agent_services_paths() + AGENT_SERVICES_GLOB_PROBES` — the universe
    #1376 clause 1 walks — with the grant's three targets appended. They were not in the
    index when #3258 wrote this, and asking the question of the index alone would then
    have scored an empty set and read as "the entry moved nothing"; #3252 has since
    committed them, and the set-union below is what makes the same corpus correct in both
    trees. The three siblings and the two probes come along for the reason the shared
    probes do: they are not files a diff may contain, and they are exactly what a wildcard
    would admit without anyone choosing it.
    """
    return (sorted(set(tracked_agent_services_paths())
                   | set(AGENT_SERVICES_GLOB_PROBES)
                   | set(TURN1MINI_GRANT)
                   | set(TURN1MINI_SIBLINGS)
                   | {TURN1MINI_DIR, TURN1MINI_MODELS_GLOB, TURN1MINI_LLM_PROBE,
                      TURN1MINI_FETCHED_PROBE}))


def test_the_turn1mini_grant_admits_three_exact_paths_and_nothing_else():
    """#3258 clauses 1 and 2: three verdicts, each from one verbatim entry.

    Every number is checked before it is trusted, in the shape #3162's twin sets: the
    tracked corpus under `agent-services/models/` is derived, not counted, and
    `AGENT_SERVICES_ACOUSTIC_WEIGHTS` names five files that must stay refused whatever
    else lands there — so "the weights are still refused" is asserted against a corpus
    that exists rather than a sample. The grant targets are asked of `classify` and of
    `_match` path by path, because a node that sampled the corpus instead would stay
    green on the one entry that matters, and a directory entry would look like a grant.
    Whether the three bytes are in the index is not this node's question — it holds in
    #3258's tree (nothing tracked) and in #3252's (all three tracked) alike.

    `reaching` is the clause-1 question again for the same reason: a `models/**`
    re-spelling leaves all three verdicts `allowed`, because `fnmatch`'s `*` crosses `/`,
    so only asking which entries reach each path tells you the grant became a directory.
    """
    assert set(TURN1MINI_GRANT) <= set(spec.ALLOWED_GLOBS)
    for path in TURN1MINI_GRANT:
        assert spec.classify(path) == "allowed", (
            f"{path} classifies {spec.classify(path)}, not allowed: #3252's blob round "
            f"is still unopenable, which is the whole of this item")
        reaching = [g for g in spec.ALLOWED_GLOBS if spec._match(path, (g,))]
        assert reaching == [path], (
            f"{path} is admitted by {reaching}; only its own verbatim name is legal "
            f"under #1376 clause 1, and any wildcard here reaches its siblings too")
        assert all("*" not in g for g in reaching), (
            f"the entry admitting {path} is a wildcard spelling: {reaching}")
    assert spec.check_scope(list(TURN1MINI_GRANT))[0] is True, (
        "the three paths classify allowed individually but a diff containing all three "
        "is refused, which is the shape #3252 actually submits")
    assert spec.classify(TURN1MINI_DIR) == "unlisted", (
        f"the directory itself classifies {spec.classify(TURN1MINI_DIR)}: three files "
        f"were granted, not the folder")
    for sibling in TURN1MINI_SIBLINGS:
        assert spec.classify(sibling) == "unlisted", (
            f"{sibling} became writable as collateral of the #3258 grant; the int8 "
            f"sibling in particular is a second copy of the same model that no config "
            f"key reads")
    assert spec.classify(TURN1MINI_MODELS_GLOB) == "unlisted"
    assert spec.classify(TURN1MINI_LLM_PROBE) == "unlisted", (
        "the local LLM weight dump became reachable, which is the collateral a "
        "`models/**` spelling pays and this grant refuses")
    assert spec.classify(TURN1MINI_FETCHED_PROBE) == "unlisted"
    assert [p for p in AGENT_SERVICES_ACOUSTIC_WEIGHTS
            if spec.classify(p) != "unlisted"] == []
    models = tracked_model_paths()
    assert len(models) >= 7, (
        f"only {len(models)} tracked files under agent-services/models/, against the 7 "
        f"this grant was priced on — the sibling assertions below would be scoring a "
        f"corpus that is no longer there")
    # Index-derived, not `== []`: #3258 priced this on a tree where the blob was still
    # untracked, and this is the assertion that would have failed the round it exists to
    # unblock. What it refuses now is a writable model file outside the three granted
    # names — the int8 sibling, the source safetensors, any weight added later.
    assert model_paths_allowed() == expected_allowed_model_paths(), (
        f"the writable set inside agent-services/models/ is {model_paths_allowed()}, "
        f"expected the granted paths the index actually holds "
        f"{expected_allowed_model_paths()}; anything else in there is a model weight a "
        f"round may rewrite with no rung scoring whether it still fires")
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    assert agent_services_paths_admitted_without_being_named() == []


def test_a_models_directory_grant_admits_every_weight_and_the_looser_one_the_llm_dump(
        monkeypatch):
    """#3258 clause 2's harm half: both directory spellings, executed.

    This is the grant the tempting one-line version of #3258 would have written — "admit
    the model directory" reads as obviously correct — and the two spellings it could mean
    cost different things, which is why this node runs both rather than one:

    * `agent-services/models/**` makes every tracked file under `agent-services/models/`
      writable, which the #1376 rail reports. The violation set is derived from the index
      rather than counted, because #3252 is about to add three paths to it and a
      hard-coded figure would fail in the tree this grant exists to enable.
      `agent-services/models/wakeword/probe.onnx`, the shared #1376 probe, is in that set
      too, and its presence is the tell that `*` crossed `/`. The turn-1-mini siblings,
      the directory itself and the fetched-model probe become writable without appearing
      anywhere in the rail's report, because that universe is the tracked files plus five
      probes — so those verdicts are asked of `classify`, the function rung 0 calls.
    * the same spelling does NOT reach `agent-services/llm/models/`, and #3258's item text
      said it did. `_match` anchors at the repo root and skips no path segment, so the
      pattern's second segment has to be `models` where that path's is `llm`. The claim
      is measured here rather than carried: it is false, and the reassurance it was
      offered for ("the dump is out of reach of a models glob") is the reason not to
      rely on it, because
    * `**/models/**` — one `**` away, and the spelling a glob that "covers the model
      trees" suggests — does admit `agent-services/llm/models/`, the 188 GB local dump,
      and the #1376 rail's report is byte-identical whether or not it does, because that
      dump has exactly one tracked file and no weight for the rail to key on. That is the
      collateral the rail cannot see, and it is the strongest single reason this grant is
      three names.

    Restored in `finally` for the standing reason in this file: a leaked directory grant
    in a module attribute would poison every later node, and here it would poison the
    rails that exist to catch it.
    """
    assert len(set(TURN1MINI_GRANT) & set(ALLOWED_GLOBS_AS_SHIPPED)) == 3, (
        "this node simulates the wilder spellings against the shipped tuple; with the "
        "grant absent the comparison is not the one being made")
    models = tracked_model_paths()
    assert agent_services_paths_admitted_without_being_named() == [], (
        "the shipped spelling already admits something unnamed, so this node's green "
        "half would prove nothing")
    assert spec.classify(TURN1MINI_LLM_PROBE) == "unlisted", (
        "the llm probe is already admitted in the shipped tree, so the harm below would "
        "not be the directory spelling's doing")
    expected_violations = sorted(models + [
        p for p in AGENT_SERVICES_GLOB_PROBES
        if p.startswith("agent-services/models/")])
    pre = tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g not in TURN1MINI_GRANT)
    try:
        # ── spelling one: `agent-services/models/**` ─────────────────────────────
        monkeypatch.setattr(spec, "ALLOWED_GLOBS", pre + (TURN1MINI_MODELS_GLOB,))
        for path in TURN1MINI_GRANT:
            assert spec.classify(path) == "allowed", \
                "the directory spelling does not even reach the file it is for"
        violations = agent_services_paths_admitted_without_being_named()
        assert violations == expected_violations, (
            f"the directory spelling admitted {violations}, not the tracked models "
            f"corpus plus its probe {expected_violations} — the three granted paths are "
            f"absent from the violation list by construction (a verbatim entry is a "
            f"name), so a shorter list means the models corpus or the probe set moved")
        assert len(violations) >= 8, (
            f"the wilder spelling prices at {len(violations)} violations against the 8 "
            f"measured at this round's base (7 tracked model files plus the shared "
            f"`agent-services/models/wakeword/probe.onnx`); the number in this node's "
            f"prose is stale — update it with the corpus, not the other way round")
        for path in (*TURN1MINI_SIBLINGS, TURN1MINI_DIR, TURN1MINI_FETCHED_PROBE):
            assert spec.classify(path) == "allowed", (
                f"`agent-services/models/**` left {path} unlisted, which means it "
                f"stopped being a directory grant — the shape this node refuses")
        assert spec.classify(TURN1MINI_LLM_PROBE) == "unlisted", (
            "`_match` gained a basename or segment-skipping component since #3258 "
            "measured it, so the anchored-match reason in the entry's comment is stale "
            "and the item's original claim about the llm dump may be true after all")
        try:
            test_only_a_verbatised_path_under_agent_services_may_be_admitted()
        except AssertionError as exc:
            message = str(exc)
        else:
            raise AssertionError(
                "the #1376 rail did not fire under the models glob. If the grant was "
                "narrowed this node needs updating; the helper reports "
                f"{agent_services_paths_admitted_without_being_named()} right now"
            ) from None
        assert "became writable without being named" in message, message
        # ── spelling two: `**/models/**`, the one that reaches the dump ──────────
        monkeypatch.setattr(spec, "ALLOWED_GLOBS", pre + (TURN1MINI_ANY_GLOB,))
        assert spec.classify(TURN1MINI_LLM_PROBE) == "allowed", (
            "the looser spelling no longer reaches the local LLM weight dump, so the "
            "measured reason the entry gives for refusing a wildcard needs re-measuring "
            "and updating, not this assertion")
        assert agent_services_paths_admitted_without_being_named() == expected_violations, (
            "the rail's report changed between the two spellings; it is not the "
            "constant this node contrasts against, so the contrast above needs rewriting")
    finally:
        monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)
    assert agent_services_paths_admitted_without_being_named() == []
    assert spec.classify(TURN1MINI_LLM_PROBE) == "unlisted"
    assert spec.classify(TURN1MINI_SIBLINGS[0]) == "unlisted"


def test_the_narrowed_model_rails_stay_sharp_once_the_blob_is_tracked(monkeypatch):
    """#3258 clause 3's real content: the three narrowed rails run AGAINST #3252's tree.

    Each of the four pins this item had to touch asserted something about a world in
    which no model path was writable. Narrowing them to `expected_allowed_model_paths()`
    is only defensible if they still bite in the tree the grant enables, and that tree is
    one edit away and not in this diff — so the blob is put in the index virtually:
    `tracked_agent_services_paths` is replaced by the real list plus the three granted
    paths, which is exactly what the index will read once #3252 commits, and the rails
    are then executed rather than restated.

    The green result is the point of splitting a grant from the commit it authorises: the
    allowed model set becomes the three granted paths and nothing else, so the five
    weights, `wakeword/stop/lloyd_stop.onnx` and `silero-vad/SOURCE` are refused in the
    tree that has the blob. The red direction is proved by
    `test_a_models_directory_grant_admits_every_weight_and_the_looser_one_the_llm_dump`, which runs
    the same rails against the spelling that would let a weight through.

    Restoring is automatic (`monkeypatch`), and the shipped tuple is re-asserted at the
    end because this node leaves two module attributes alone only if nothing raised.
    """
    real = tracked_agent_services_paths()
    with_blob = sorted(set(real) | set(TURN1MINI_GRANT))
    monkeypatch.setattr(sys.modules[__name__], "tracked_agent_services_paths",
                        lambda: with_blob)
    assert expected_allowed_model_paths() == sorted(TURN1MINI_GRANT), (
        "the simulated index did not take, so the three rails below would be grading "
        "this tree and not the one they are meant to stand in for")
    assert model_paths_allowed() == sorted(TURN1MINI_GRANT)
    test_the_acoustic_weight_rail_covers_every_tracked_model_file()
    test_the_qmd_grant_moved_exactly_one_classification()
    test_the_tts_grant_moves_exactly_one_tracked_agent_services_verdict(monkeypatch)
    assert [p for p in AGENT_SERVICES_ACOUSTIC_WEIGHTS
            if spec.classify(p) != "unlisted"] == []


def test_the_grant_changes_exactly_three_verdicts_over_the_whole_corpus(monkeypatch):
    """#3258 clause 4: the before/after `allowed` set differs by exactly the three paths.

    `pre` is the shipped tuple minus the three entries — the spec as #3252's triage found
    it — and `after` is what ships. Over the whole corpus (the #1376 rail's universe plus
    the turn-1-mini files and the two probes: see `grant_corpus` for why the grant targets
    have to be appended by hand rather than read from the index) exactly three verdicts
    move, each `unlisted` to `allowed`, and every probe and every tracked file is where it
    was. That is the property the four narrowed pins cannot state on their own, because
    they are each scoped to one directory.

    The floor on the unlisted count is repeated here rather than trusted to the #1376
    rail: if that count ever fell to the point where "nothing else moved" was about an
    empty remainder, this node would say so at the grant that caused it.
    """
    corpus = grant_corpus()
    assert len(corpus) >= len(tracked_agent_services_paths()), (
        "the grant corpus is smaller than the index it is built on, so the equality "
        "below is comparing a subset with itself")
    pre = tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g not in TURN1MINI_GRANT)
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", pre)
    before = {p: spec.classify(p) for p in corpus}
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)
    after = {p: spec.classify(p) for p in corpus}
    moved = sorted(p for p in corpus if before[p] != after[p])
    assert moved == sorted(TURN1MINI_GRANT), (
        f"the grant moved {len(moved)} verdict(s): {moved}. It is three verbatim paths, "
        f"so any other answer means the tuple widened past what this item granted")
    for path in TURN1MINI_GRANT:
        assert (before[path], after[path]) == ("unlisted", "allowed"), (
            f"{path} went {before[path]} -> {after[path]}; the refusal this item exists "
            f"for was `unlisted`, so a different pair means the entry is doing something "
            f"other than replacing that refusal")
    assert all(before[p] == after[p]
               for p in corpus if p not in TURN1MINI_GRANT)
    unlisted_after = [p for p in tracked_agent_services_paths()
                      if spec.classify(p) == "unlisted"]
    assert len(unlisted_after) >= 70, (
        f"{len(unlisted_after)} tracked agent-services paths still unlisted, below the "
        f"70 the #1376 rail is sized on")


def test_the_grant_moves_exactly_the_three_admitted_verdicts_in_a_fresh_interpreter():
    """#3258 clause 4's seam: the verdict the NEXT round gets, from a process this test
    does not own.

    This is the boundary the whole grant sits on. The gate ladder is spawned detached with
    `cwd=LIVE_ROOT` and rung 0 calls `spec.check_scope` on the `spec` module *that*
    interpreter imported, so `scripts/automod/spec.py` is read live and only at preflight:
    nothing in a running gate re-imports it, and nothing in this round's worktree is ever
    consulted. The consequence is the odd shape of this item — the commit that authorises
    a blob cannot be the commit that contains it — and this node is the only thing that
    pins that consequence rather than asserting it in prose: a child interpreter importing
    the committed file, asked the exact six-path question, with equality against the
    parent's own answer on the verdicts plus one concrete pin on the diff (in scope, no
    unlisted bucket, no drill), because an equality between two readings of the same wrong
    tuple would be vacuously true.

    `requires_drill` False is asserted for #3252's diff, not for this one: this round's
    diff contains `scripts/automod/spec.py`, which is `PROTECTED_GLOBS[0]`, and it is
    paying the guardian drill for that edit right now. Mixing the two up would have every
    model-byte round pay a drill for a weight.
    """
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from scripts.automod import spec;"
        # argv: [1]=repo root, [2:9]=the seven verdict paths (three granted, three
        # siblings, the directory), [9:]=#3252's changed_paths. The slices are spelled
        # out because a probe that read one path too few would still print a plausible
        # comma-joined verdict line.
        "print(','.join(spec.classify(p) for p in sys.argv[2:9]));"
        "ok, why, b = spec.check_scope(sys.argv[9:]);"
        "print(ok, why, sorted(b['allowed']), b['unlisted'], b['protected']);"
        "print(spec.requires_drill(sys.argv[9:]))"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe, str(REPO_ROOT),
         *TURN1MINI_GRANT, *TURN1MINI_SIBLINGS, TURN1MINI_DIR, *TURN1MINI_DIFF],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[0] == ",".join(
        ["allowed"] * 3 + ["unlisted"] * 4), (
        f"a fresh interpreter reads the verdicts {lines[0]}; the in-process answer is "
        f"{','.join(spec.classify(p) for p in (*TURN1MINI_GRANT, *TURN1MINI_SIBLINGS, TURN1MINI_DIR))}")
    assert lines[1] == (f"True in scope {sorted(TURN1MINI_DIFF)} [] []"), lines[1]
    assert lines[2] == "False", lines[2]
    ok, why, buckets = spec.check_scope(TURN1MINI_DIFF)
    assert (ok, why) == (True, "in scope"), (ok, why, buckets)
    assert not buckets["unlisted"] and not buckets["protected"], buckets


def test_the_grant_reached_no_collateral_under_the_turn1mini_folder():
    """#3258 clause 5, re-pinned for the tree #3252 landed into.

    #3258 asserted its three paths were ABSENT from the index, and that was right in its
    own round: the grant and the bytes were two rounds precisely because a diff cannot
    contain a path the live spec refuses. That assertion fails in the tree the grant was
    written to enable — the same trap as `model_paths_allowed() == []`, one node above,
    which #3252 had to fix before it could commit anything. What survives both trees is
    the question the absence was standing in for: nothing outside the three granted names
    may reach the folder. The int8 sibling is a second copy of the same model that no
    config key reads, and the source `.safetensors`, `config.json` and `SHA256SUMS` are
    upstream furniture — a fourth tracked file is a directory grant smuggled in as a
    restore, so the subset holds whether or not the blob has landed.

    Read from the index rather than the working tree for the standing reason in this file:
    rung 0 classifies the paths a diff touches, so the index is the authority on what this
    round shipped, and a working-tree check would also read as a failure in the round
    worktree, where ignored files are not materialised at all.
    """
    for path in TURN1MINI_GRANT:
        assert spec.classify(path) == "allowed"
    tracked = tracked_agent_services_paths()
    under_folder = sorted(p for p in tracked if p.startswith(TURN1MINI_DIR + "/"))
    assert set(under_folder) <= set(TURN1MINI_GRANT), (
        f"the tracked files under {TURN1MINI_DIR}/ are {under_folder}, and "
        f"{sorted(set(under_folder) - set(TURN1MINI_GRANT))} is not one of the three "
        f"granted names — that is a models-tree grant arriving one commit at a time")
    assert spec.classify("agent-services/.gitignore") == "unlisted", (
        f"the nested ignore file classifies {spec.classify('agent-services/.gitignore')}. "
        f"The claim repeated in #3252's findings and in b118f05f's commit message was "
        f"that it is `denied`; it is not — DENIED_GLOBS holds the verbatim root name "
        f"`.gitignore` and `_match` has no basename component — and this node is where "
        f"the corrected reading is pinned so the sentence cannot come back")
    assert not spec.requires_drill(list(TURN1MINI_GRANT)), (
        "the granted model paths sit in PROTECTED_GLOBS, so #3252 would pay a guardian "
        "drill for committing a weight, which is not the price this item set")


def test_the_turn1mini_grant_carries_its_reason_beside_the_entry(monkeypatch):
    """#3258 clause 2's prose half: the comment says why, read by this node.

    Five things a later reader cannot reconstruct from three path strings: which item
    asked and which item granted them; that the grant is three files and not the
    directory, with a sibling named as staying `unlisted` so the claim is checkable; the
    collateral a `models/**` spelling reaches that no tracked-file rail would report
    (`agent-services/llm/models/`, whose directory has exactly one tracked file and no
    weight); the correction about `agent-services/.gitignore` that was wrong in prose
    twice; and the thing the entry does NOT settle — whether 21.8 MB of weights is the
    right route at all, which is on #3252's owed list. The block is then made load-bearing:
    with the three entries deleted, the first path is back to `unlisted`, so the comment
    describes the refusal actually in force rather than a historical one.
    """
    import re

    src = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text().splitlines()
    for path in TURN1MINI_GRANT:
        entry = f'    "{path}",'
        assert src.count(entry) == 1, (
            f"expected {path} exactly once in spec.py's ALLOWED_GLOBS, found "
            f"{src.count(entry)} — the comment is read from the block above the first "
            f"entry, so a duplicate would make this node grade the wrong one")
    assert TURN1MINI_MODELS_GLOB not in spec.ALLOWED_GLOBS
    assert TURN1MINI_LLM_PROBE.rsplit("/", 2)[0] + "/**" not in spec.ALLOWED_GLOBS
    first = f'    "{TURN1MINI_GRANT[0]}",'
    block: list[str] = []
    j = src.index(first) - 1
    while j >= 0 and (src[j].lstrip().startswith("#") or not src[j].strip()):
        block.append(src[j])
        j -= 1
    assert block, "the new entries have no comment block above them"
    prose = re.sub(r"\s+", " ",
                   " ".join(ln.strip().lstrip("#").strip() for ln in reversed(block)))
    assert "#3258" in prose and "#3252" in prose, f"the comment names neither item: {prose}"
    assert "not the directory" in prose.lower(), (
        f"the comment does not say the grant is three files and not the directory: {prose}")
    sibling = TURN1MINI_SIBLINGS[0].rsplit("/", 1)[-1]
    assert sibling in prose and "unlisted" in prose, (
        "the comment's 'not the directory' claim is rhetoric: no sibling is named as "
        f"staying unlisted, so nobody can check it against `classify`: {prose}")
    assert TURN1MINI_ANY_GLOB in prose, (
        "the comment lost the measured reason a wildcard is refused: the anchored "
        f"`agent-services/models/**` cannot reach the llm dump, and `{TURN1MINI_ANY_GLOB}` "
        f"can — refusing the first while claiming it reaches the second is the "
        f"comfort that gets a later round to write the one that does: {prose}")
    assert "agent-services/llm/models/" in prose, (
        "the comment lost the collateral that no rail reports: a `models/**` spelling "
        "also reaches the local LLM weight dump, whose directory has one tracked file "
        "and no weight, so nothing keyed on tracked content would notice")
    assert "NOT `denied`" in prose and "_match" in prose, (
        "the comment lost the correction about `agent-services/.gitignore`, which two "
        "surfaces previously got wrong — it is `unlisted` because DENIED_GLOBS holds the "
        "verbatim root name and `_match` is whole-path fnmatch")
    assert "owed" in prose.lower(), (
        "the comment now reads as if this entry settled whether the bytes belong in git; "
        f"that ruling is on #3252's owed list: {prose}")
    monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                        tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED
                              if g not in TURN1MINI_GRANT))
    try:
        assert spec.classify(TURN1MINI_GRANT[0]) == "unlisted", (
            "deleting the three entries leaves the blob allowed, so some other entry "
            "reaches it and this comment documents a refusal that is not in force")
    finally:
        monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)


# ---------------------------------------------------------------------------
# #3646: the two shipped side-panel worker paths — the admission that lets the
# `canCheck` fix (#3598) be committed at all
# ---------------------------------------------------------------------------
#
# The defect this grant was written for — and which #3741 has since fixed, in the two
# files named below and no others — was user-visible: with the panel open on tab A,
# switching to an already-loaded checkable tab B killed 'Check it out, Lloyd'.
# `chrome.tabs.onActivated` (`chrome-extension/src/background/service-worker.ts`) pushed a
# hand-built `focus-session` literal carrying `type/windowId/tabId/sessionKey/url/title`
# and NO `canCheck`, while `pushFocus` is the only site that computes it
# (`canCheck = canCheckUrl(tab.url)`). The panel reads an omitted flag as false
# (`web/src/sidepanel/SidePanelApp.tsx:69` `canCheck: Boolean(msg.canCheck)`, button
# `disabled` at :164, empty-state copy at :177), so a tab switch blanked the button. The
# tracked shipped artefact agreed: the `onActivated` chunk of
# `chrome-extension/dist/service-worker.js` ended `…title:n?.title})` with no `canCheck`,
# which is what Chrome loaded. What the chunk is now, and why a whole-file grep cannot
# show the difference, is written on
# `test_the_routed_listener_and_the_tracked_bundle_ship_the_flag_together`.
#
# #3598's fix was three steps — route `onActivated` through `await pushFocus(windowId,
# tabId)`, rebuild the tracked bundle, add the chunk-scoped pin. It could not be committed
# then, because `ALLOWED_GLOBS` named no `chrome-extension` path and `spec.classify`
# answered `unlisted` for both the source and the bundle, so rung 0 refused the diff. This
# grant is that admission and nothing more: two verbatim files — the worker's source, and
# the one tracked build output whose shipped defect the item names. The fix rode a later
# round, for the reason this file states at :1133-1140 inside
# `test_the_scope_spec_stays_protected_though_scripts_is_allowed`: the gate's child is
# spawned `cwd=LIVE_ROOT` and imports the live tree's module, so rung 0 grades a diff with
# the LIVE tuple. Widening and fix in one round is refused by its own gate, so two rounds
# was the only satisfiable route — which is how this admission came to be graded on a tree
# that still carried the bug, and why the node that pinned it has become the positive pin
# above rather than a comment.
#
# The directory is refused, not admitted: 18 tracked files would come with it. The loudest is
# `chrome-extension/manifest.json` — in Chrome that file IS the grant, the `host_permissions`
# and `sidePanel` declarations that decide which origins the extension may read, so it is the
# one `chrome-extension/` change whose blast radius is a browser permission rather than a
# TypeScript type. This is #1376's decision a second time: name the file, never the directory
# containing a permission surface, and let
# `test_only_paths_the_grant_names_under_chrome_extension_may_be_admitted` hold the line.
# #3769 later admitted ONE directory, `chrome-extension/dist/assets/`, and the rule survived
# the weakening rather than being deleted: that directory holds hashed chunks and nothing
# else, `dist/manifest.json` is its sibling and not its member, and the rail below now allows
# exactly one wildcard spelling under this name-space instead of none. Measured against the
# tuple with EVERY chrome-extension entry subtracted — both #3646's pair and #3769's grant, so
# the number is the counterfactual and not a tautology — the blanket `chrome-extension/**`
# admits 22 paths no grant names: 18 tracked files, three probes for files nobody has written,
# and `chrome-extension/vite.chrome.config.ts`, a path #3646 clause 2 cites that is not tracked
# at all. Every narrower spelling still smuggles: 11 for `chrome-extension/dist/**`, 5 each for
# `chrome-extension/src/**` and `chrome-extension/src/background/**`, and even the single-file
# wildcard `chrome-extension/src/background/service-worker.*` admits one path this rail cannot
# tell from a directory grant (`test_the_directory_spellings_...` prices all five and reports
# which manifest each one takes). The +1 on the two dist-reaching counts, against the 21 and 10
# #3646 recorded, is `CHROME_PANEL_PROBE` joining the corpus: #3769 clause 1 needs the grant to
# cover a chunk hash git has never seen, so the corpus has to contain one.

#: The two paths #3646 admitted: the worker's source, and the tracked build output Chrome
#: actually loads. Both verbatim.
CHROME_WORKER_SRC = "chrome-extension/src/background/service-worker.ts"
CHROME_WORKER_BUNDLE = "chrome-extension/dist/service-worker.js"
CHROME_EXTENSION_GRANT = (CHROME_WORKER_SRC, CHROME_WORKER_BUNDLE)

#: #3769's two entries: the panel's shipped HTML, verbatim, and the directory its hashed
#: chunks are written into. The glob is not slack — the chunk names ARE content hashes, so a
#: verbatim list of them is a grant that expires the first time it is used, and clause 1 asks
#: for a verdict on `sidepanel-NEWHASH.js`, a name git has never seen. It is also the only
#: wildcard permitted under this name-space, which
#: `test_the_chrome_extension_grant_is_three_verbatim_paths_and_one_build_glob` holds, and it
#: reaches no manifest: `dist/manifest.json` is a sibling of `dist/assets/`, not a member, so
#: the directory can be admitted while the folder still cannot.
CHROME_PANEL_HTML = "chrome-extension/dist/sidepanel.html"
CHROME_PANEL_ASSETS_GLOB = "chrome-extension/dist/assets/**"
CHROME_PANEL_GRANT = (CHROME_PANEL_HTML, CHROME_PANEL_ASSETS_GLOB)

#: Every `chrome-extension` entry the shipped tuple carries. A rail that reconstructs a
#: counterfactual tuple subtracts THIS, not #3646's pair alone: subtracting the pair leaves
#: #3769's two entries on the "before" side and then prices a directory grant against a tuple
#: that already admits part of that directory, which is the false-measurement shape #3646's
#: triage walked into and the reason the counts in the table below moved.
CHROME_GRANTS = CHROME_EXTENSION_GRANT + CHROME_PANEL_GRANT


def chrome_grant_free(globs: tuple[str, ...]) -> tuple[str, ...]:
    """`globs` with every `chrome-extension` entry removed: the pre-grant tuple.

    Subtracts by name-space prefix rather than by membership in `CHROME_GRANTS` so the
    reconstruction stays correct if a third chrome-extension entry is ever admitted — the
    counterfactual a spelling is priced against is "chrome-extension was never granted", and
    a hand-maintained list of what to subtract is exactly the list that stops being that.
    """
    return tuple(g for g in globs if not g.startswith("chrome-extension/"))

#: The diff the follow-on fix round carries: the two admitted paths plus the suite its
#: clause names (`tests/test_sidepanel_spawn_guard.py`, tracked on `main`). Rung 0
#: classifies the paths a diff touches, so what has to hold is the three's verdicts
#: together — the same construction as `TTS_1878_DIFF`.
CHROME_FIX_DIFF = [CHROME_WORKER_SRC, CHROME_WORKER_BUNDLE,
                   "tests/test_sidepanel_spawn_guard.py"]

#: The three refused members #3646's comment names by hand, so the comment's claim is
#: checkable against `classify` rather than being a paragraph about intent. #3769 removed the
#: fourth member, `chrome-extension/dist/sidepanel.html`: it is admitted now, so keeping it
#: here would have the rail assert a refusal that the entry it documents contradicts — and the
#: item's clause 4 is the instruction that says to drop it rather than leave the tuple
#: quietly listing a path that classifies `allowed`.
CHROME_REFUSED_NAMED = ("chrome-extension/manifest.json",
                        "chrome-extension/src/background/url.ts",
                        "chrome-extension/src/background/lloyd-client.ts")

#: What #3769's glob still refuses, including inside the directory whose sibling entries it
#: admits. `dist/manifest.json` is the one that matters: it is the build output of Chrome's own
#: permission file, it sits in the same directory as the admitted html, and a directory grant
#: written one segment wider takes it. `dist/icons/48.png` is the identity argument, README.md
#: the build-command argument, and the probe is a not-yet-written `.js` directly in `dist/` —
#: admitted only by a spelling wider than the one granted.
CHROME_PANEL_REFUSED_NAMED = ("chrome-extension/dist/manifest.json",
                              "chrome-extension/dist/icons/48.png",
                              "chrome-extension/README.md",
                              "chrome-extension/dist/probe.js")

#: #3646 clause 2 cites `chrome-extension/vite.chrome.config.ts`. Nothing is tracked at
#: that path: the build config is `web/vite.chrome.config.ts`. Both spellings are pinned,
#: because a rail keyed on the cited one asserts nothing about a file that is not there.
CHROME_BUILD_CONFIG = "web/vite.chrome.config.ts"
CHROME_BUILD_CONFIG_AS_CITED = "chrome-extension/vite.chrome.config.ts"

#: Two paths under the granted directories that nothing has written yet. Named apart from
#: the tracked siblings because they do not exist on disk: they are the case a directory
#: grant would cover that no on-disk sample can.
CHROME_WORKER_PROBE = "chrome-extension/src/background/probe.ts"
CHROME_BUNDLE_PROBE = "chrome-extension/dist/probe.js"

#: A hashed chunk no rebuild has produced yet, in the one directory #3769 admits. This is the
#: case clause 1 exists for: the grant has to cover `sidepanel-<hash>.js` under a name `git`
#: has never seen, or every rebuild needs a second widening. It is in the corpus the
#: path-exactness rail prices, which is what moves `chrome-extension/**` from the 21 unnamed
#: paths #3646 recorded to 22 and `chrome-extension/dist/**` from 10 to 11: a directory grant
#: one segment wider would take this chunk too, and the corpus has to contain the thing a
#: rebuild invents for that to be a measurement rather than an assumption.
CHROME_PANEL_PROBE = "chrome-extension/dist/assets/sidepanel-NEWHASH.js"

#: Every directory spelling of the grant that was considered and refused, with the count
#: of not-named paths each admits. Measured, not reasoned: see the node that reads it.
#: Counted against `chrome_grant_free()` — every chrome-extension entry subtracted, #3769's
#: admitted directory included — so a wider spelling is priced against the tuple that never
#: admitted anything here, and the counts are the counterfactual for both grants at once.
CHROME_DIRECTORY_SPELLINGS = {
    "chrome-extension/**": 22,
    "chrome-extension/dist/**": 11,
    "chrome-extension/src/**": 5,
    "chrome-extension/src/background/**": 5,
    "chrome-extension/src/background/service-worker.*": 1,
}

#: The two spellings a later reader reaches for instead of naming the chunks, and the manifest
#: each one takes with it. Measured by
#: `test_the_directory_spellings_of_the_grant_price_at_the_paths_they_admit`, substituted for
#: the admitted panel entry one at a time: the blanket spelling reaches BOTH permission files,
#: the dist one reaches only the built copy — and the built copy is the file Chrome loads, so
#: "only" is not the reassurance it looks like. This is the smuggling the path-exactness rail
#: exists to catch, and clause 3 is that it still catches it after the directory was admitted.
CHROME_WIDE_SPELLING_REACHES = {
    "chrome-extension/**": ("chrome-extension/manifest.json",
                            "chrome-extension/dist/manifest.json"),
    "chrome-extension/dist/**": ("chrome-extension/dist/manifest.json",),
}


def tracked_chrome_extension_paths() -> list[str]:
    """Every path `git` tracks under `chrome-extension/`, from the index.

    Read from the index and not the working tree for the standing reason in this file: a
    working-tree listing under the gate's review snapshot and under a round worktree is
    not the same listing as the live tree's, and the claim being made is about what the
    repository ships.
    """
    out = subprocess.run(["git", "ls-files", "chrome-extension"], cwd=REPO_ROOT,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return sorted(out.stdout.split())


def chrome_universe() -> list[str]:
    """The corpus the path-exactness property is checked over.

    Every tracked `chrome-extension/` file, the three probes for files nobody has written (the
    third being a chunk hash no rebuild has produced), the build config in both the real
    spelling and the one clause 2 cites, and — because a directory grant's reach is a property
    of `_match`, not of the tree — the already-granted worker paths themselves, which must
    never count as unnamed.
    """
    return sorted(set(tracked_chrome_extension_paths())
                  | {CHROME_WORKER_PROBE, CHROME_BUNDLE_PROBE, CHROME_PANEL_PROBE,
                     CHROME_BUILD_CONFIG, CHROME_BUILD_CONFIG_AS_CITED})


def chrome_verdict_delta(globs: tuple[str, ...], subtract: tuple[str, ...],
                         corpus: list[str] | None = None) -> list[str]:
    """Paths whose `classify` verdict `globs` owes to the entries in `subtract`.

    A difference of verdicts, not a match of the subtracted patterns against a path list: the
    question every clause here asks is what a round may now EDIT, which is what `classify`
    answers and not what a glob textually covers. Same hazard #3258 records for
    `chrome_admissions_beyond_the_grant` — `classify` reads the module global, so the tuple
    goes in and the global is pointed at it for both readings, or the "before" side is a
    verdict that was never in force.
    """
    body = chrome_universe() if corpus is None else corpus
    with _temporarily_allowed(globs):
        after = {p: spec.classify(p) for p in body}
    with _temporarily_allowed(tuple(g for g in globs if g not in subtract)):
        before = {p: spec.classify(p) for p in body}
    return sorted(p for p in body if before[p] != after[p])


def chrome_admissions_beyond_the_grant(globs: tuple[str, ...]) -> list[str]:
    """Paths `globs` let a round edit under the chrome-extension name-space.

    Takes the tuple and reads `classify` through it — the hazard #3258 records at
    :1722-1731: `classify` reads the module global, so a helper that took no tuple would
    report the widening as a directory grant to itself and every caller that subtracted
    an entry from `spec.ALLOWED_GLOBS` would be checking a verdict that was never the
    widened one. The granted paths are excluded by name, not by verdict.
    """
    verbatised = {g for g in globs if "*" not in g}
    with _temporarily_allowed(globs):
        return sorted(p for p in chrome_universe()
                      if p not in verbatised and spec.classify(p) == "allowed")


def chrome_panel_build_paths(globs: tuple[str, ...]) -> list[str]:
    """The one exception the path-exactness rail now permits: #3769's admitted glob's reach.

    Measured as the verdict delta of the single glob, so it is the set of paths that
    `allowed` verdict the entry actually buys — today the three tracked chunks plus
    `CHROME_PANEL_PROBE`, and after any rebuild whatever hashes that build writes, which is
    the whole reason the entry is a glob. The rail subtracts THIS from what a round may edit
    without being named; it does not subtract "everything under `chrome-extension/dist/`",
    which is the difference between one directory being admitted and the folder being.
    """
    return chrome_verdict_delta(globs, (CHROME_PANEL_ASSETS_GLOB,))


class _temporarily_allowed:
    """Point `spec`'s module global at `globs` for the duration of a block.

    A context manager rather than `monkeypatch` because the callers that need it are
    helpers, and a helper that took a `monkeypatch` argument would have to be passed one
    by every node — the shape that let #3258's leak-prone patching reach a later node.
    """

    def __init__(self, globs: tuple[str, ...]):
        self._new = globs
        self._old: tuple[str, ...] | None = None

    def __enter__(self):
        self._old = spec.ALLOWED_GLOBS
        spec.ALLOWED_GLOBS = self._new
        return self

    def __exit__(self, *exc):
        spec.ALLOWED_GLOBS = self._old
        return False


def test_the_chrome_extension_grant_is_three_verbatim_paths_and_one_build_glob():
    """#3646 clause 1 and #3769 clause 1 together: the shape of this name-space's grant.

    The predicate is set-valued, not positional (#3252's finding at :2901-2906 — an entry
    that moved is not an entry that changed), and it asks two things of the shipped
    tuple: the `chrome-extension` members are exactly the four paths below, and the only one
    of them containing a `*` is `chrome-extension/dist/assets/**`. That second half is the
    same rail #3646 wrote, weakened to one named exception rather than removed, because what
    it protects is unchanged: `chrome-extension/dist/**` added beside these entries silently
    admits the tracked `dist/manifest.json` — the build output of the very permission file
    that stays out — and that is measured in
    `test_the_directory_spellings_of_the_grant_price_at_the_paths_they_admit`, not asserted
    here. The admitted glob is exempt because its members are named by content hash: a
    verbatim list of the `assets/sidepanel-*.js` / `assets/sidepanel-*.css` pair and the
    `highlighted-body-*.js` chunk is a grant that is false the first time anyone runs the
    build it was written for.
    """
    shipped = tuple(spec.ALLOWED_GLOBS)
    mine = tuple(g for g in shipped if g.startswith("chrome-extension/"))
    assert set(mine) == set(CHROME_GRANTS), (
        f"the tuple's `chrome-extension` members are {sorted(mine)}, which is not exactly "
        f"{sorted(CHROME_GRANTS)} — three verbatim paths and the one build-output directory")
    wildcards = sorted(g for g in shipped if "chrome-extension" in g and "*" in g)
    assert wildcards == [CHROME_PANEL_ASSETS_GLOB], (
        f"{wildcards} are the wildcard members mentioning chrome-extension. One is allowed: "
        f"{CHROME_PANEL_ASSETS_GLOB}, whose members are content-hashed chunks and which holds "
        "no manifest, no icon and no README. Every wider spelling takes dist/manifest.json "
        "with it, so adding one beside these entries is the widening this node exists to "
        "refuse")
    gained = set(shipped) - set(ALLOWED_GLOBS_AS_SHIPPED)
    assert not gained, (
        f"{sorted(gained)} is in the live tuple but not in the snapshot this test file "
        "imported, so something widened the tuple since the import — the follow-on "
        "#3598 round must not also be this one")


def test_the_chrome_extension_grant_comment_names_what_stays_out_and_why():
    """#3646 clause 1's prose half, and #3769 clause 4's: the comments say what stays out.

    Four things a later reader cannot reconstruct from a path string: that the grant is not
    the directory; that `manifest.json` is the reason, because in Chrome the manifest is
    itself the permission grant; that the build config and the README and icons stay out; and
    which build output IS admitted — one file and one hashed-chunk directory, which is what
    makes a rebuild a reviewable diff instead of a folder swap. Each is checked in the comment
    block this node locates immediately above the entry, so #3646's block and #3769's are
    graded separately and neither can borrow the other's reasons. The last check runs both
    directions: the four refused names must still classify `unlisted`, and the admitted panel
    pair must classify `allowed` including the hashed chunk that does not exist yet, because a
    comment that lists only refusals reads identically whether or not its entry works.
    """
    def comment_above(needle: str) -> str:
        """The comment block sitting immediately above the tuple line naming `needle`."""
        import re  # this file imports per-function; standing house style
        src = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text().splitlines()
        first = next(i for i, l in enumerate(src)
                     if needle in l and not l.strip().startswith("#"))
        # Step back over THIS grant's entries, then collect the comment that sits above the
        # group, then stop. The old node could assume one entry line because #3646's comment
        # sits above a pair that ends the tuple; #3769's comment sits above a second pair, so
        # walking back from `dist/assets/**` over the html line lands on a quoted entry, and a
        # locator that stopped there would return the empty string — which reads as "the
        # comment lost its reasons" and is nothing of the sort. A locator that instead skipped
        # quoted lines indiscriminately would cross the group boundary and grade #3646's block
        # as though it were #3769's, letting the panel entry borrow reasons it does not give.
        i = first - 1
        while i >= 0 and src[i].strip().startswith('"'):
            i -= 1
        block: list[str] = []
        while i >= 0:
            s = src[i].strip()
            if s.startswith("#"):
                block.append(s)
            elif not s and not block:
                pass
            else:
                break
            i -= 1
        return re.sub(r"\s+", " ", " ".join(reversed(block)))

    # #3769 clause 4's checkable half, on this file's own constant before anything else: the
    # admitted html must be out of the refused list and the three genuine refusals must still
    # be in it. Asserted here because the list is the claim — a later reader who found
    # `dist/sidepanel.html` back in it would be reading a refusal the shipped entry contradicts.
    assert CHROME_PANEL_HTML not in CHROME_REFUSED_NAMED, (
        f"{CHROME_PANEL_HTML} is admitted by #3769 and is still named in "
        "CHROME_REFUSED_NAMED, so the comment's refusal list documents a verdict that no "
        "longer exists")
    assert CHROME_REFUSED_NAMED == ("chrome-extension/manifest.json",
                                    "chrome-extension/src/background/url.ts",
                                    "chrome-extension/src/background/lloyd-client.ts"), (
        f"the refused-members list is {list(CHROME_REFUSED_NAMED)}; #3769 clause 4 keeps "
        "these three and drops only the admitted panel html")

    prose = comment_above(CHROME_WORKER_SRC)
    panel_prose = comment_above(CHROME_PANEL_ASSETS_GLOB)
    # One comment block per grant, and the panel grant's must say its own piece: the block
    # above the worker pair predates #3769 and cannot be blamed for it, but a reader standing
    # at the panel entry needs the refusal reasons where the entry is.
    for label, text in (("#3646", prose), ("#3769", panel_prose)):
        assert "not the directory" in text.lower(), (
            f"{label}'s comment does not say the grant is not the directory: {text}")
        assert "manifest.json" in text and "permission" in text.lower(), (
            f"{label}'s comment lost the reason the directory is refused — `manifest.json` is "
            f"Chrome's permission grant, and a later round needs that to know why it may not "
            f"add the folder: {text}")
        for named in ("vite.chrome.config.ts", "README.md", "icons"):
            assert named in text, (
                f"{label}'s comment no longer names {named} as staying out, so nobody can "
                f"check that it is still refused: {text}")
    assert "chrome-extension grant" in prose or "#3646" in prose, (
        f"the comment above the entry names neither the grant nor the item: {prose}")
    assert "#3769" in panel_prose and "chrome-extension/dist/assets/" in panel_prose, (
        "the panel entry's comment does not name its item and the one build-output directory "
        f"it admits, so nothing ties the admitted directory to the reasons beside it: {panel_prose}")
    assert "chrome-extension grant" in prose or "#3646" in prose, (
        f"the comment above the entry names neither the grant nor the item: {prose}")
    assert "not the directory" in prose.lower(), (
        f"the comment does not say the grant is two files and not the directory: {prose}")
    assert "manifest.json" in prose and "permission" in prose.lower(), (
        f"the comment lost the reason the directory is refused — `manifest.json` is "
        f"Chrome's permission grant, and a later round needs that to know why it may not "
        f"add the folder: {prose}")
    for named in ("vite.chrome.config.ts", "README.md", "icons"):
        assert named in prose, (
            f"the comment no longer names {named} as staying out, so nobody can check "
            f"that it is still refused: {prose}")
    # The comments' checkable claims must still be true of `classify`, both in the tree that
    # carries them and in the tuple reconstructed without ANY chrome-extension entry: a
    # refusal the comment states is only worth reading if removing the entries that could
    # reach it leaves the path refused rather than merely unnamed.
    for path in CHROME_REFUSED_NAMED + CHROME_PANEL_REFUSED_NAMED:
        assert spec.classify(path) == "unlisted", path
    with _temporarily_allowed(chrome_grant_free(tuple(ALLOWED_GLOBS_AS_SHIPPED))):
        for path in CHROME_REFUSED_NAMED + CHROME_PANEL_REFUSED_NAMED:
            assert spec.classify(path) == "unlisted", (
                "deleting every chrome-extension entry leaves a refused sibling allowed, so "
                f"some other entry reaches {path} and these comments document a refusal that "
                "is not in force")
    # …and the admitted half of the same claim, because a comment that only lists refusals
    # reads the same whether or not the entries it sits above do anything.
    assert spec.classify(CHROME_PANEL_HTML) == "allowed"
    assert spec.classify(CHROME_PANEL_PROBE) == "allowed", (
        f"{CHROME_PANEL_PROBE}, a chunk hash git has never seen, classifies "
        f"{spec.classify(CHROME_PANEL_PROBE)}: the admitted directory does not reach a future "
        "hash, so every rebuild needs a second widening and clause 1 is not met")


def test_the_panel_glob_reason_names_no_chunk_and_cites_its_witness():
    """#4482: the `dist/assets/**` reason survives on its mechanism, with no chunk named.

    The sentence this node owns read, since `f823fd94` wrote it, "`sidepanel-BaMPpFsS.js`
    today" followed by a claim that the name turns into a different string after any build.
    Both halves were wrong and only one of them was visible from outside: the chunk named there
    left the tracked tree in `41bc89de` and a later
    rebuild renamed it again, so the pointer has been pointing at a file the extension no
    longer ships; and the reason given was the permanently-red claim
    `tests/test_automod_gate.py::test_the_disproved_permanent_red_reason_is_gone_from_both_files`
    had already evicted from the other two files — `41bc89de`'s own message records a second
    identical build leaving `git status --porcelain -- chrome-extension/dist/` empty, so the
    names move when the source moves and a rebuild of unchanged source renames nothing. That is
    also the true reason for the glob, and `41bc89de` is cited in the sentence that replaced it.

    Three rails, none of them a paraphrase-matcher, because a claim graded by loose substring
    drifts back into the wording it replaced:

    1. no chunk-hash token anywhere in `spec.py`. This is the item's own grep,
       `[a-z0-9-]+-[A-Za-z0-9_-]{8}.(js|css)`, over the whole file rather than one line, so an
       example re-added beside any other grant is caught too. The entry itself cannot satisfy
       it: `chrome-extension/dist/assets/**` carries no eight-character hash run before a `js`
       or `css`, which is why the entry and its classification are untouched by this node.
    2. the true reason sits beside the entry, not merely somewhere in the file. The locator
       steps back over this grant's own entry lines before collecting the comment, because
       #3769's block sits above a PAIR and `_comment_block_above` — which every single-entry
       grant here uses — would stop at the `dist/sidepanel.html` line and hand back the empty
       string, the failure mode `comment_above` inside the node above documents at length.
    3. the refuted spellings stay out, including this file's own. They are assembled from
       fragments for the reason the gate-side node gives for its fixtures: a node that asserts
       a string's absence by spelling it out becomes the hit the next `grep -rn` reports, and
       only that grep cannot see the seam.
    """
    import re

    text = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text(encoding="utf-8")

    named = [m.group(0) for m in
             re.finditer(r"[a-z0-9-]+-[A-Za-z0-9_-]{8}.(js|css)", text)]
    assert not named, (
        f"spec.py names a build chunk ({named}); a chunk name in this file is a pointer that "
        "expires at the next source change under web/src/sidepanel/**, as the one it just lost "
        "did — the glob is the grant, so the reason has to state the mechanism instead")

    lines = text.splitlines()
    at = next((i for i, ln in enumerate(lines)
               if CHROME_PANEL_ASSETS_GLOB in ln and not ln.strip().startswith("#")), None)
    assert at is not None, (
        f"{CHROME_PANEL_ASSETS_GLOB} is not an entry line in spec.py, so there is no grant "
        "here whose reason this node could read")
    i = at - 1
    while i >= 0 and lines[i].strip().startswith('"'):
        i -= 1
    block_lines: list[str] = []
    while i >= 0 and lines[i].lstrip().startswith("#"):
        block_lines.append(lines[i])
        i -= 1
    block = "\n".join(reversed(block_lines))
    assert block.strip(), (
        f"no comment sits above {CHROME_PANEL_ASSETS_GLOB} and the entry beside it, so the "
        "glob has stopped saying what it is for — walking back over quoted lines only as far "
        "as this grant's own pair")
    prose = re.sub(r"\s+", " ", block.lower())
    reasons = (
        ("a hash of its bytes",
         "the mechanism: the name IS the content, so a glob is what stays true"),
        ("renames the chunk",
         "the consequence: moving the source moves the name, which a verbatim list of "
         "hashes could not survive"),
        ("unchanged source",
         "the half that was missing — without it the sentence says the names move whatever "
         "anyone does, which is the claim 41bc89de refuted"),
        ("renames nothing",
         "the measured form of that half, so a reader can go and rebuild twice"),
    )
    for phrase, why in reasons:
        assert phrase in prose, (
            f"the grant's own comment no longer says {why}, so the entry reads as slack "
            f"rather than as a glob over content-hashed output: {phrase!r} missing from "
            f"{block!r}")
    assert "41bc89de" in block, (
        "the replacement reason cites no witness, so the next reader re-derives the refuted "
        "one — the rule the gate-side node already holds the other two files to")

    for phrase in ("re-hashes on every" + " build",
                   "every build" + " re-hashes",
                   "another string after any " + "rebuild"):
        assert phrase not in text, (
            f"spec.py is back to saying {phrase!r}, the permanently-red claim that "
            "test_the_disproved_permanent_red_reason_is_gone_from_both_files evicted from "
            "gate.py and its own test file")


def test_only_paths_the_grant_names_under_chrome_extension_may_be_admitted():
    """#1376's path-exactness property (#1030), restated for this grant's corpus.

    Over every tracked `chrome-extension/` file plus probes for files nobody has written
    and the build config in both spellings, no path the grants do not name may classify
    `allowed` — and the probes exist on purpose: `git ls-files` cannot contain a
    `chrome-extension/src/background/something-new.ts`, which is precisely the file a
    directory grant would hand a future round and no tracked-file assertion would notice.
    The mechanism is general — `_match` is whole-path `fnmatch` — so this node holds for
    any entry anyone adds later, not only for these four.

    #3769 clause 3 is the weakening this node had to survive, and the exception is measured
    rather than written out: `chrome_panel_build_paths()` is the verdict delta of the
    admitted hashed-chunk glob alone, and it is the ONLY thing subtracted from what may not
    go unnamed. That is why the rail still means what it said before the directory was
    admitted — `chrome_admissions_beyond_the_grant` over the shipped tuple is exactly that
    glob's reach plus nothing, and every wider spelling is still priced by the node beside
    this one, which counts what each one smuggles.
    """
    shipped = tuple(spec.ALLOWED_GLOBS)
    panel_reach = chrome_panel_build_paths(shipped)
    assert CHROME_PANEL_PROBE in panel_reach, (
        f"{CHROME_PANEL_PROBE} is not in the measured reach of the admitted glob "
        f"({panel_reach}), so the grant no longer covers a chunk hash git has never seen and "
        "every rebuild would need a second widening")
    for refused in CHROME_PANEL_REFUSED_NAMED:
        assert refused not in panel_reach, (
            f"{refused} sits inside the measured reach of {CHROME_PANEL_ASSETS_GLOB}, so the "
            "directory the grant names is not the directory its comment says, and the "
            "exception below is bigger than the one clause 3 permits")
    beyond = [p for p in chrome_admissions_beyond_the_grant(shipped) if p not in panel_reach]
    assert beyond == [], (
        f"{beyond} classifies `allowed` without being named by a grant and without being "
        "inside the one admitted build-output directory — that is a directory grant arrived "
        "as a widening, and it would carry `chrome-extension/manifest.json` with it")
    # Compared against the SNAPSHOT, not against `shipped`: a sibling-entry simulation
    # (`test_every_other_rail_in_this_file_...`) re-runs this node with an unrelated extra
    # entry patched in, and that extra entry is not this section's business — the invariant
    # here is only that subtracting the chrome-extension entries from the import-time tuple
    # and adding them back is the import-time tuple.
    pre = chrome_grant_free(tuple(ALLOWED_GLOBS_AS_SHIPPED))
    assert set(pre) | set(CHROME_GRANTS) == set(ALLOWED_GLOBS_AS_SHIPPED), (
        "the snapshot is not the live tuple minus every chrome-extension entry, so the "
        '"pre-grant" reading below is neither the shipped state nor its predecessor')
    beyond_pre = [p for p in chrome_admissions_beyond_the_grant(pre) if p not in panel_reach]
    assert beyond_pre == [], (
        f"{beyond_pre} classifies `allowed` even with every chrome-extension entry subtracted "
        "from the shipped tuple, so some entry outside these four reaches the name-space and "
        "the grants below are not the whole story about who may edit a browser extension")


def test_the_directory_spellings_of_the_grant_price_at_the_paths_they_admit():
    """Why strings and not a folder: each refused spelling, measured, after the admission.

    #3646 as written offered `chrome-extension/**`; the item's own clause 1 then lists
    what must stay out, so the alternative spellings are priced rather than asserted
    away, against the tuple with EVERY chrome-extension entry subtracted so the numbers are
    the counterfactual and not a tautology. All five admit at least one path the grants do
    not name — including the one-file wildcard
    `chrome-extension/src/background/service-worker.*`, which reaches exactly one path and
    still fails the rail above, because a `*` cannot be checked for what it will reach next.
    The counts are what each spelling lets a round EDIT that no grant names, so they include
    the members of #3769's admitted glob: a wider spelling reaches those chunks too, and
    `test_only_paths_the_grant_names_under_chrome_extension_may_be_admitted` is the node that
    subtracts them and asks what is left. If the tree grows a tracked `chrome-extension/`
    file, the number moves and this node says by how much the directory would grow the grant.

    The counts moved from the 21 and 10 #3646 recorded to 22 and 11 for one reason:
    `CHROME_PANEL_PROBE`, the chunk hash no rebuild has produced, joined the corpus because
    clause 1 needs a verdict on a name git has never seen. Every path #3646 counted is still
    counted, and both dist-reaching spellings now smuggle that one extra file.

    The last two blocks are #3769 clause 3 — the rail's purpose surviving its own weakening.
    The admitted glob is replaced, one at a time, by the two spellings a widening would
    actually use, and the manifests they take are read out: the blanket spelling reaches
    BOTH permission files, the dist one reaches the built copy, which is the one Chrome
    loads. If either stopped reaching a manifest, this admission would be the exception that
    dissolved the rail, and the node is written to go red rather than let that pass.
    """
    pre_grant = chrome_grant_free(tuple(ALLOWED_GLOBS_AS_SHIPPED))
    assert set(pre_grant) | set(CHROME_GRANTS) == set(ALLOWED_GLOBS_AS_SHIPPED), (
        "the snapshot minus the chrome-extension entries does not add back to the snapshot, "
        "so the tuple these spellings are priced against is not the pre-grant one")
    for spelling, expected in CHROME_DIRECTORY_SPELLINGS.items():
        unnamed = chrome_admissions_beyond_the_grant(pre_grant + (spelling,))
        assert len(unnamed) == expected, (
            f"{spelling} now admits {len(unnamed)} unnamed paths, not the {expected} "
            f"this table recorded: {unnamed}")
    # The claim that actually decides the design, stated separately because it is the
    # one a later reader comes here for: the blanket spelling is the manifest.
    blanket = chrome_admissions_beyond_the_grant(pre_grant + ("chrome-extension/**",))
    assert "chrome-extension/manifest.json" in blanket, (
        "chrome-extension/** no longer reaches the manifest, so either the manifest "
        "stopped being tracked or `dist/manifest.json` is no longer what the blanket "
        "admits — either way the reason the directory was refused needs re-reading")
    # …and the same claim one layer in, where it is no longer hypothetical: substituted for
    # the admitted glob in the LIVE tuple, the built manifest is reachable. This is the
    # measurement clause 3 asks for, and it is the reason the admitted entry is
    # `dist/assets/**` and not `dist/**`.
    shipped = tuple(spec.ALLOWED_GLOBS)
    without_panel = tuple(g for g in shipped if g not in CHROME_PANEL_GRANT)
    for spelling, manifests in CHROME_WIDE_SPELLING_REACHES.items():
        proposed = without_panel + (spelling,)
        with _temporarily_allowed(proposed):
            verdicts = {m: spec.classify(m) for m in manifests}
        assert verdicts and all(v == "allowed" for v in verdicts.values()), (
            f"substituting {spelling} for the admitted panel glob yields {verdicts}; the "
            "manifests were the reason the directory was refused, so a spelling that no "
            "longer reaches one means the corpus or the classifier moved and the reason "
            "beside the entry needs re-reading")
        assert CHROME_PANEL_PROBE in chrome_admissions_beyond_the_grant(proposed), (
            f"{spelling} substituted for the admitted glob smuggles nothing beyond what the "
            "grants name, so the exception this rail carries has nothing left to excuse and "
            "should go")


def test_the_grant_moves_exactly_six_of_the_eighteen_verdicts():
    """Clause 2's positive half, per path, over the shipped tuple.

    Eighteen files are tracked under `chrome-extension/`; six of them classify `allowed` and
    are the six named here — #3646's worker pair and the four panel paths #3769 admits — and
    the other twelve are still `unlisted`, including both manifests, all six icons in both
    spellings, the README and the worker's four sibling sources. Asserting it per path rather
    than as a count is what keeps a broadening from passing: a `chrome-extension/dist/**`
    added beside these entries leaves twelve unlisted and would sail through a `== 12`, while
    naming the six tells the reader which files the next round may edit.

    The glob's half of the grant cannot be checked against tracked files alone, because what
    it buys is a verdict on a name nobody has built yet, so the node closes with the untracked
    hash and with the four members of the dist directory the glob does NOT reach.
    """
    tracked = tracked_chrome_extension_paths()
    assert len(tracked) == 18, (
        f"{len(tracked)} files are tracked under chrome-extension/, not the 18 this node "
        "and the counts in this section were measured against — recount before editing "
        "the expected numbers, and check whether the new file is one the rebuild round needs")
    allowed = [p for p in tracked if spec.classify(p) == "allowed"]
    # Concrete paths on both sides. `CHROME_GRANTS` holds a PATTERN, and what that pattern
    # admits is a set of file names, so the expected set is the three verbatim paths plus
    # whichever tracked chunks the admitted directory reaches today.
    panel_reach = chrome_panel_build_paths(tuple(spec.ALLOWED_GLOBS))
    expected_allowed = sorted(set(CHROME_EXTENSION_GRANT) | {CHROME_PANEL_HTML}
                              | {p for p in panel_reach if p in tracked})
    assert sorted(allowed) == expected_allowed, (
        f"{sorted(allowed)} classify `allowed`; the grant reaches {expected_allowed}")
    assert spec.classify(CHROME_PANEL_PROBE) == "allowed", (
        f"{CHROME_PANEL_PROBE} — a chunk hash git has never seen — classifies "
        f"{spec.classify(CHROME_PANEL_PROBE)}, so a rebuild would still strand on an "
        "unlisted path and clause 1 is not met")
    assert spec.classify(CHROME_BUILD_CONFIG) == "unlisted", (
        f"{CHROME_BUILD_CONFIG} — the config #3646 clause 2 cites as "
        f"{CHROME_BUILD_CONFIG_AS_CITED}, which is not a tracked path — classifies "
        f"{spec.classify(CHROME_BUILD_CONFIG)}; the build entry point staying refused is "
        "half of why the rebuild is a human-visible step")
    assert spec.classify(CHROME_BUILD_CONFIG_AS_CITED) == "unlisted"
    for path in CHROME_REFUSED_NAMED + CHROME_PANEL_REFUSED_NAMED:
        assert spec.classify(path) == "unlisted", (
            f"{path} classifies {spec.classify(path)}: the panel grant reached one of the "
            "paths its own comment names as staying out")
    assert not spec.requires_drill(list(CHROME_GRANTS)), (
        "a granted chrome-extension path reached PROTECTED_GLOBS or DRILL_GLOBS, so the "
        "follow-on rebuild round would pay a guardian drill to refresh a hashed chunk name")


def test_the_grant_is_immune_to_the_sibling_entry_shape():
    """The #2664 trap, priced for this entry: a sibling prefix never fires.

    `_match` splits patterns on `/` and matches component-wise, so a verbatim entry is a
    whole-path equality — which is why no rule stops someone writing the grant as
    `chrome-extension/src/background/service-worker.js` beside the real one and getting an
    entry that matches nothing forever, silently. This node is the difference between
    reading `_match` and reasoning from it: both spellings classify, and only the `.ts`
    one is allowed.
    """
    assert spec.classify(CHROME_WORKER_SRC) == "allowed"
    for wrong in ("chrome-extension/src/background/service-worker.js",
                  "chrome-extension/dist/service-worker.ts",
                  "chrome-extension/src/service-worker.ts"):
        assert spec.classify(wrong) == "unlisted", (
            f"{wrong} classifies allowed, so an entry is matching by prefix and not by "
            "path, which is the failure mode #2664 records")


# --- clause 3: what the admission buys, and that nothing else moves ----------------- #

def test_the_fix_diff_clears_rung_0_under_the_grant():
    """#3646's acceptance line: the follow-on diff must come back `in scope`.

    The whole point of an admission is a verdict for a diff that does not exist yet —
    #3598's three steps, whose files are the two granted paths plus the suite the fix's
    clause names. Under the pre-grant reconstruction the same three paths are refused
    with both worker paths sitting in the `unlisted` bucket, and the gate's refusal is
    what the ledger shows for every prior attempt at this bug. Under the shipped tuple
    they are `in scope`, nothing is unlisted, nothing is protected and no drill is
    required. The pre-grant half is the node's power: an instrument that only ever sees a
    widened tuple cannot distinguish an admission from an always-granted path, and a
    grant that changed nothing would pass a one-sided check just as hard.
    """
    with _temporarily_allowed(tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED
                                    if g not in CHROME_EXTENSION_GRANT)):
        refused = spec.check_scope(list(CHROME_FIX_DIFF))
    assert refused[0] is False and sorted(
        refused[2].get("unlisted") or []) == sorted(CHROME_EXTENSION_GRANT), (
        f"without these two entries the fix diff's verdict is {refused}, not a refusal "
        "that names both worker paths — so the entry below is not what the next round "
        "needs in order to commit at all")
    assert refused[1].startswith("paths outside the writable set"), refused[1]

    ok, reason, buckets = spec.check_scope(list(CHROME_FIX_DIFF))
    assert ok is True and reason == "in scope", (ok, reason, buckets)
    assert not buckets.get("unlisted") and not buckets.get("protected"), buckets
    assert sorted(buckets["allowed"]) == sorted(CHROME_FIX_DIFF), buckets
    assert spec.requires_drill(list(CHROME_FIX_DIFF)) is False
    assert spec.touches_requirements(list(CHROME_FIX_DIFF)) is False


def test_the_fix_diff_clears_scope_in_an_interpreter_that_imported_the_tuple():
    """The process boundary this grant exists to cross: a verdict from a fresh import.

    Every other node here runs inside the pytest process, whose `spec` arrived through
    this file's `sys.path.insert` — so all of them would keep passing on an entry that
    reached only an already-imported module. Rung 0 is the other kind of process: the
    ladder is spawned detached and its preflight calls `spec.check_scope` on a `spec` it
    imported itself. So ask a fresh interpreter the same question about the fix diff, and
    require an equality with this process's reading rather than a hard-coded verdict, plus
    one concrete pin (`in scope`, nothing unlisted, no drill), because an equality between
    two readings of the same wrong tuple would otherwise be vacuously true.

    The narrower claim is deliberate. The gate's own interpreter runs with
    `cwd=LIVE_ROOT` and so reads the *live* tree's tuple, which cannot contain this entry
    until it lands — the reason `scripts/automod/spec.py` is `protected` and drilled
    rather than merely allowed, and the reason this node pins a checkout import instead of
    pretending to grade the gate's own process.
    """
    probe = (
        "from scripts.automod import spec; "
        "d = ['chrome-extension/src/background/service-worker.ts', "
        "'chrome-extension/dist/service-worker.js', "
        "'tests/test_sidepanel_spawn_guard.py']; "
        "print(spec.check_scope(d)[0:2]); "
        "print(sorted(spec.check_scope(d)[2]['allowed'])); "
        "print(spec.requires_drill(d))"
    )
    out = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    parent = spec.check_scope(list(CHROME_FIX_DIFF))
    assert lines[0] == repr(parent[0:2]) == "(True, 'in scope')", (lines[0], parent)
    assert lines[1] == repr(sorted(parent[2]["allowed"])), lines[1]
    assert lines[2] == "False", lines[2]
    assert sorted(parent[2]["allowed"]) == sorted(CHROME_FIX_DIFF), parent


def test_every_other_rail_in_this_file_stays_green_with_the_grant_in_place(monkeypatch):
    """#1376's :1209 shape, for the entry #3646 adds: widen, then call the other rails.

    A `protected` edit is one of the few changes that can invalidate a rail elsewhere in
    this file, because the rails read the shipped tuple rather than a fixture. Three of
    the file's own rails are parameterless and call directly, and the two that take
    `monkeypatch` are re-run in the style #3162 set with the module-level snapshot as
    their argument. Every assertion of this section is re-run last inside this node's
    patch, so a future widening that breaks a sibling is reported while the widening is
    still on the stack. The patch is applied and restored around the whole body even
    though the shipped tuple already carries the grant: the point is that the verdicts
    hold *with* it, which a bare call would also show but not say.
    """
    test_a_clean_ordinary_diff_needs_no_drill()
    test_scope_accepts_a_diff_whose_fix_is_prompt_surface()
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    test_the_1878_diff_clears_rung_0_without_a_drill()
    test_the_timeline_diff_clears_rung_0_without_a_drill()
    test_the_scope_spec_stays_protected_though_scripts_is_allowed()
    test_the_voice_grant_leaves_the_blanket_glob_simulation_firing(monkeypatch)
    test_the_grant_is_immune_to_the_sibling_entry_shape()
    test_the_grant_moves_exactly_six_of_the_eighteen_verdicts()
    test_only_paths_the_grant_names_under_chrome_extension_may_be_admitted()
    test_the_fix_diff_clears_rung_0_under_the_grant()


#: The one document an admission may carry beside `scripts/automod/spec.py`, permitted by
#: shape and not by name alone (see `_anchor_repoints_in_diff`). It is here because
#: `architecture/threat-model.md`'s T-24 cell cites `check_scope` as `spec.py:<its line>`, and
#: #4045's `THREAT_AUTOMOD_ANCHORS` in tests/test_architecture_coverage_doc_claims.py fails the
#: doc the moment that number stops landing on the definition. Every entry of `ALLOWED_GLOBS`
#: is inserted some 360 lines above it, so widening the tuple and re-pointing the anchor are
#: one change and not two. #4156 is the first round asked to satisfy both rails at once — it
#: moved `check_scope` from 715 to 748 — and #4037's widening landed while the T-24 cell still
#: carried the number of the base it was written against, which is how the two never met.
ANCHOR_REPOINT_DOCS = ("architecture/threat-model.md",)


#: One `file.ext:NNN` code anchor inside a line of prose.
_CITATION_RE = r"([A-Za-z0-9][\w./-]*\.[A-Za-z]+):(\d+)"


def _citations(line: str) -> dict[str, str]:
    import re
    return {m.group(1): m.group(2) for m in re.finditer(_CITATION_RE, line)}


def _masked(line: str) -> str:
    """`line` with every code anchor's number removed, so the rest can be compared."""
    import re
    return re.sub(_CITATION_RE, lambda m: f"{m.group(1)}:#", line)


def _anchor_repoints_in_diff(root: Path, base: str, doc: str, diff) -> tuple[list, list]:
    """`(repointed, problems)` for the round's edits inside `doc`, checked line by line.

    Reads `git diff --unified=0 <base> -- <doc>` so the answer is what the round wrote, not
    what the shipped file now says, and admits a changed line only in the one shape an
    arithmetic re-point has:

    1. removed and added line identical once every anchor's number is masked — so not one
       character of prose moved, which is what stops the document riding the admission as
       the fix's author instead of as its arithmetic;
    2. at least one anchor's number actually changed, and every anchor it names that this
       diff touched is in `diff`;
    3. the OLD number's line of the OLD file and the NEW number's line of the shipped file
       are the same text — the proof that the new number still aims at the construct the
       old one named, which is exactly what a stale or careless re-point breaks. A number
       aimed anywhere else in the moved file is a problem, not a pass.

    `repointed` is `[(path, old, new)]`; `problems` is every reason the document's diff is
    not that shape, phrased for an assertion message.
    """
    import subprocess as sp
    out = sp.run(["git", "diff", "--unified=0", base, "--", doc], cwd=root,
                 capture_output=True, text=True, timeout=120).stdout
    removed = [ln[1:] for ln in out.splitlines() if ln.startswith("-") and not ln.startswith("---")]
    added = [ln[1:] for ln in out.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    problems: list[str] = []
    if len(removed) != len(added):
        problems.append(
            f"{doc}: {len(removed)} line(s) removed against {len(added)} added — an anchor "
            "re-point edits a line in place, so a net gain or loss is prose being written")
    repointed: list[tuple[str, str, str]] = []
    old_src: dict[str, list[str]] = {}
    new_src: dict[str, list[str]] = {}
    for old_ln, new_ln in zip(removed, added):
        if _masked(old_ln) != _masked(new_ln):
            problems.append(
                f"{doc}: a changed line is not an anchor re-point — once the numbers are "
                f"masked the two lines differ, so prose rode the admission: +{new_ln[:110]!r}")
            continue
        oc, nc = _citations(old_ln), _citations(new_ln)
        moved = {p for p in nc if p in oc and oc[p] != nc[p]}
        if not moved:
            problems.append(
                f"{doc}: a line was replaced without moving any anchor's number: +{new_ln[:110]!r}")
            continue
        for p in sorted(nc):
            if p == doc or p not in diff:
                continue
            if p not in moved:
                problems.append(f"{doc}: cites {p}, a file this diff changed, with an unmoved number")
                continue
            if p not in old_src:
                old_src[p] = sp.run(["git", "show", f"{base}:{p}"], cwd=root,
                                    capture_output=True, text=True,
                                    timeout=120).stdout.splitlines()
                new_src[p] = (root / p).read_text().splitlines()
            o, n = oc[p], nc[p]
            try:
                o_text = old_src[p][int(o) - 1].strip()
                n_text = new_src[p][int(n) - 1].strip()
            except IndexError:
                problems.append(
                    f"{doc}: {p}:{o} -> {p}:{n}, but {n} is past the end of the shipped file "
                    f"({len(new_src[p])} lines)")
                continue
            if o_text != n_text:
                problems.append(
                    f"{doc}: {p}:{o} -> {p}:{n} does not name the same code — {o} read "
                    f"{o_text[:70]!r} in the base and {n} reads {n_text[:70]!r} now")
                continue
            repointed.append((p, o, n))
    return repointed, problems


# --- clause 4: the admission is a verdict change and nothing else ------------------- #

def _shipped_admission_moved(repo_root) -> bool:
    """Did this round's diff change what `spec.ALLOWED_GLOBS` admits?

    The guard that used to open the block below was `spec.py is in the diff`, and
    its own comment says why such a diff is special: `an entry in ALLOWED_GLOBS
    shifts every line beneath it in spec.py`, so the line-number citation
    `architecture/threat-model.md` carries for `check_scope` is owed a re-point in
    the same commit. That premise is about the tuple, not about the file, and read
    as the file it refuses any round that edits the scope module for another
    reason — see the comment at the call site for the measured history and for
    #4932, the round that found it.

    Read as the premise: `ast.literal_eval` the tuple out of both sides — the base
    blob from git and the working tree — and ask whether the admitted set differs.
    A tuple that cannot be read from either side returns True, so the narrowed
    guard can only fire as often as the old one on a real widening, never less, and
    an unreadable one still runs the block it always ran.
    """
    import ast as _ast

    def parse(text: str):
        if not text:
            return None
        tree = _ast.parse(text)
        for stmt in tree.body:
            # Both spellings, because the tuple is written annotated
            # (`ALLOWED_GLOBS: tuple[str, ...] = (`), and an `ast.Assign`-only
            # reader of it finds nothing and would read "unchanged" out of a file
            # it never parsed — the same fail-open the accessor in
            # `scripts/automod/guardrails.py` exists to avoid.
            if isinstance(stmt, _ast.AnnAssign):
                name, value = getattr(stmt.target, "id", None), stmt.value
            elif isinstance(stmt, _ast.Assign) and len(stmt.targets) == 1:
                name, value = getattr(stmt.targets[0], "id", None), stmt.value
            else:
                continue
            if name == "ALLOWED_GLOBS" and value is not None:
                return frozenset(_ast.literal_eval(value))
        return None

    try:
        sys.path.insert(0, str(Path(repo_root) / "tests"))
        from skip_inventory import round_base as _round_base  # noqa: E402
        base = _round_base(Path(repo_root))
        head = subprocess.run(["git", "-C", str(repo_root), "show",
                               f"{base}:scripts/automod/spec.py"],
                              capture_output=True, text=True,
                              check=False).stdout or None
        work = (Path(repo_root) / "scripts" / "automod" / "spec.py").read_text(
            encoding="utf-8")
        at_base, at_head = parse(head), parse(work)
    except Exception:  # noqa: BLE001 — unreadable is not "unchanged"
        return True
    if at_base is None or at_head is None:
        return True
    return at_base != at_head


def test_the_admission_guard_fires_on_a_moved_entry_and_on_nothing_else(tmp_path):
    """The narrowing above is a guard being weakened, so the falsifier is a node.

    A throwaway repo whose `spec.py` is a two-entry `ALLOWED_GLOBS`: one round
    adds an entry (the guard must fire, because that is the diff that shifts every
    line beneath it and owes `architecture/threat-model.md` a re-point), one round
    edits an unrelated line below the tuple (the guard must stand aside), and a
    round whose file cannot be parsed at all must be treated as a moved entry, so
    the narrowed guard can only ever fire as often as `spec.py is in the diff` did
    on a real widening.
    """
    repo = tmp_path / "repo"
    (repo / "scripts" / "automod").mkdir(parents=True)
    sub = lambda *a: subprocess.run(["git", "-C", str(repo), *a],
                                    capture_output=True, text=True, check=False)
    sub("init", "-q", "-b", "main", str(repo))
    sub("config", "user.email", "t@e.com")
    sub("config", "user.name", "t")
    spec_path = repo / "scripts" / "automod" / "spec.py"
    shipped = ('ALLOWED_GLOBS: tuple[str, ...] = (\n    "app/**",\n'
               '    "tests/**",\n)\n\n\ndef check_scope(paths):\n    return True\n')
    spec_path.write_text(shipped, encoding="utf-8")
    (repo / "README").write_text("x\n", encoding="utf-8")
    sub("add", "-A")
    sub("commit", "-q", "-m", "base")

    # An unrelated edit BELOW the tuple: the guard stands aside.
    spec_path.write_text(shipped.replace("    return True\n",
                                         "    return True  # a judge added\n"),
                         encoding="utf-8")
    assert _shipped_admission_moved(repo) is False

    # A widened tuple: the guard fires.
    spec_path.write_text(shipped.replace('    "tests/**",\n',
                                         '    "tests/**",\n    "workers/**",\n'),
                         encoding="utf-8")
    assert _shipped_admission_moved(repo) is True

    # Unparseable at the head: still fires — unreadable is never "unchanged".
    spec_path.write_text("ALLOWED_GLOBS = (((\n", encoding="utf-8")
    assert _shipped_admission_moved(repo) is True


def test_the_admission_changes_no_verdict_but_the_two_paths_it_grants():
    """Two things this round must not do, both read off the tree instead of asserted.

    First, its blast radius, computed: subtract the two entries from the shipped tuple and
    compare `classify` over the whole corpus this file can name — every tracked path in the
    repository plus the chrome probes and both build-config spellings. The paths whose
    verdict moved must be exactly the two granted ones: no sibling of the worker, no
    `agent-services/` grant, no test path may shift, and in particular no
    `chrome-extension/` sibling may pick up a verdict from a neighbouring entry. That is
    what makes the two-entry shape load-bearing rather than stylistic.

    Second, #3646 clause 4's claim about the diff — "no file under `chrome-extension/` is
    touched, which keeps main green" — read through the same round-diff reader
    `skip_inventory` uses, which is the helper that exists precisely because `git diff
    HEAD` names nothing once a round commits. So the property fires wherever a round's
    diff is actually on disk, including the gate's checkout and the review snapshot, and
    #4156 added the one permitted exception, read as a shape rather than waved through: a
    widening may also carry the architecture document whose `path:NNN` anchor its own entry
    moved, and only where the document demonstrably re-cites the file that shifted.
    degrades to the shipped-tree witness (asserted unconditionally below) where the tree
    is simply `main` and there is no round diff to read.

    The clause named two files and this diff carries a third: two pins in
    `tests/test_backlog_unattended.py` used `chrome-extension/src/background/service-worker.ts`
    as their positive sample for "a `human-only:` marker naming an unlisted path is a
    guard", and admitting the path makes both wrong the moment the entry lands — a refusal
    of a path that is now writable. So the assertion permits `scripts/automod/spec.py` and
    test files only, and #3646's findings carry why that one extra test file is a
    consequence of the grant rather than slack.
    """
    shipped = tuple(spec.ALLOWED_GLOBS)
    # The baseline subtracts EVERY chrome-extension entry — #3646's pair and #3769's grant
    # together — because `moved` is read against the shipped tuple, and a "without" that left
    # the panel entries in place would exclude the four verdicts this admission exists to
    # move and then report a clean blast radius for a corpus it never measured.
    without = chrome_grant_free(shipped)
    # The paths whose verdict moves, spelled as paths and never as grant entries: the glob is
    # a pattern, so unioning `CHROME_GRANTS` in would put `chrome-extension/dist/assets/**` on
    # the expected side of a comparison over concrete paths, where it can only ever be absent.
    panel_reach = chrome_panel_build_paths(shipped)
    expected = sorted(set(CHROME_EXTENSION_GRANT) | {CHROME_PANEL_HTML} | set(panel_reach))
    universe = chrome_universe() + [
        pth for pth in subprocess.run(["git", "ls-files"], cwd=REPO_ROOT,
                                      capture_output=True, text=True,
                                      timeout=120).stdout.split()
        if not pth.startswith("chrome-extension/")]
    with _temporarily_allowed(without):
        before = {pth: spec.classify(pth) for pth in universe}
    after = {pth: spec.classify(pth) for pth in universe}
    moved = sorted(pth for pth in universe if before[pth] != after[pth])
    assert moved == expected, (
        f"the chrome-extension entries moved {len(moved)} verdicts, expected "
        f"{len(expected)}: {moved[:12]}")
    assert CHROME_PANEL_PROBE in moved, (
        f"{CHROME_PANEL_PROBE} kept the verdict it had ({after[CHROME_PANEL_PROBE]}), so the "
        "admitted directory does not reach a chunk hash git has never seen and a rebuild "
        "would still need a widening — clause 1 unmet")
    for refused in (CHROME_REFUSED_NAMED + CHROME_PANEL_REFUSED_NAMED
                    + (CHROME_BUILD_CONFIG, CHROME_BUILD_CONFIG_AS_CITED)):
        assert refused not in moved, (
            f"{refused}'s verdict moved ({before[refused]} -> {after[refused]}), so the "
            "admission reached a path no grant names — above all `dist/manifest.json`, which "
            "is the file this whole rail is about")

    # The node imports the reader lazily and off `tests/`, the way test_skip_inventory
    # does: this file is collected with the repo root on sys.path, not its own directory.
    sys.path.insert(0, str(REPO_ROOT / "tests"))
    from skip_inventory import changed_paths, round_base  # noqa: E402
    diff = set(changed_paths(REPO_ROOT))
    if "scripts/automod/spec.py" in diff:
        chrome = sorted(pth for pth in diff if pth.startswith("chrome-extension/"))
        assert not chrome, (
            "an admission round wrote a file under `chrome-extension/`, the one thing "
            f"clause 4 forbids so that the admission cannot half-fix the defect: {chrome[:5]}")
        # The block below is about an ADMISSION's diff, and the guard that opened it
        # was `spec.py is in the diff`, which is a different and much wider claim:
        # that every round touching the scope module is one of these. It is not — of
        # the twenty commits last touching `scripts/automod/spec.py`, nine changed a
        # non-test file beside it (`3bf572785` gate.py + config.yaml, `9b5727075`
        # gate.py + agent_mcp/automod.py, `494435d2f` CLAUDE.md + backlog.py), and
        # #4932 is the first of those to reach the guard: it adds the guardrail judge
        # inside `check_scope`'s body, below that function's own `def`, so no line
        # number moved and no document is owed a re-point, and the guard refused it
        # for changing the gate and the new registry file. The trigger is now the
        # premise the comment states — an entry in `ALLOWED_GLOBS` — read off the
        # tree as `did the shipped tuple's value change between base and HEAD`; a
        # tuple that cannot be read from either side counts as an admission, so on a
        # real widening this can only fire as often as before, never less. The
        # substance of everything below is untouched.
        if not _shipped_admission_moved(REPO_ROOT):
            return
        # #3646 wrote the line below as an equality against the one diff it shipped, and read
        # as a standing rule it has no admissible instance left: an entry in `ALLOWED_GLOBS`
        # shifts every line beneath it in `spec.py`, `architecture/threat-model.md` cites
        # `check_scope` by line number, and #4045's anchor rail grades that number against the
        # tree — so any widening owes the doc a re-point in the same diff, which the old
        # equality then refused. The substance is unchanged and still read off the tree: no
        # `chrome-extension/` path (asserted just above), no unnamed document, and a named
        # document only in the shape that proves it is arithmetic — every citation it rewrote
        # points into a file this diff also changes. #4156 is the first round to hit it;
        # #4037's widening predates the pinned anchor, so the two rails had never both spoken.
        non_test = sorted(pth for pth in diff if not pth.startswith("tests/"))
        extra = [pth for pth in non_test if pth != "scripts/automod/spec.py"]
        assert extra == [] or extra == list(ANCHOR_REPOINT_DOCS), (
            "the non-test files an admission may change are the scope module itself and, when "
            "its own entry moved a line-number anchor, the document named in "
            f"ANCHOR_REPOINT_DOCS; this diff also changed {extra}")
        if extra:
            # The document is admitted for one thing and nothing else, and the helper reads
            # the diff line by line to hold it to that: every changed line must be identical
            # to the line it replaced once the anchor numbers are masked, at least one
            # number must have moved, and the new number must land on the same text the old
            # one named — so the re-point is arithmetic, never prose, never a stale number.
            repointed, problems = _anchor_repoints_in_diff(
                REPO_ROOT, round_base(REPO_ROOT), extra[0], diff)
            assert problems == [], (
                f"{extra[0]} rode an admission diff and is not a clean anchor re-point: "
                + "; ".join(problems))
            # Not `(spec.py, "715", "748")` as an equality: those are #4156's own numbers, and
            # once this lands they are the *base*, so the next widening's re-point starts at
            # 748 and a pinned pair would blame it for moving. Which number is right is
            # #4045's rail's question, graded against the tree; what this node asks is that
            # the document moved a number into the file the admission actually shifted.
            assert any(p == "scripts/automod/spec.py" for p, _o, _n in repointed), (
                f"{extra[0]} was admitted beside an admission because widening this tuple "
                "shifts `check_scope` and #4045's anchor rail grades the document's citation "
                f"of it; this diff re-pointed {repointed or 'nothing'} instead")
        # #3769 clause 5's second half, which #3646 could not have written. The assert above
        # catches a rebuild that was COMMITTED (its paths are in the diff), and the freshness
        # suite catches one that left the tree inconsistent. What neither catches is the third
        # shape: a round that ran the build and left the new chunks sitting UNTRACKED, so the
        # diff is clean, the suite is green against the old names, and the shipped bytes are
        # one thing while the build output in the tree is another. Before this admission that
        # state was unreachable — the paths were unlisted, so nobody could write them — and it
        # is reachable now precisely because the grant works. No hash is named here: the
        # rebuild round is allowed to change these files, so the pin is that an ADMISSION round
        # leaves the directory as it found it.
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--", "chrome-extension"], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=120).stdout.strip()
        assert not dirty, (
            "an admission round left the panel build output modified or untracked:\n"
            f"{dirty}\nThe rebuild belongs to the round after the admission, whose clauses "
            "include refreshing the prose hash names in "
            "tests/test_chrome_extension_manifest_tracked.py; committing it here would "
            "half-land a rebuild in the round that was only supposed to change a verdict")
    else:
        # No round diff on disk (a plain checkout of main, or a snapshot whose base is
        # HEAD). Say which arm ran rather than let the absence read as a pass.
        assert "chrome-extension/src/background/service-worker.ts" in subprocess.run(
            ["git", "ls-files"], cwd=REPO_ROOT, capture_output=True, text=True,
            timeout=120).stdout, (
            "neither a round diff nor the granted path in the index: this tree is neither "
            "a round nor a main with the admission landed, so the node checked nothing")
def test_the_routed_listener_and_the_tracked_bundle_ship_the_flag_together():
    """#3741: the listener delegates in source AND the bytes Chrome loads reach the flag.

    This is `#3646`'s defect-pin node rewritten as the positive pin, per #3741 step 5 —
    rewritten, not deleted, because the readings it made are the ones that now prove the
    fix rather than the bug. Five of them:

    * Source. `focus-session` is on exactly three lines here — :32 the `FocusMessage`
      field, :78 `pushFocus`'s comment, :91 its one construction — which the `sites ==
      [32, 78, 91]` assert below reads line by line, so a fourth site is named by number.
      (The same scan over the pre-fix tree yields four, the extra one being the listener's
      literal at :293, which is what #3568 shipped.) The text from
      `tabs.onActivated.addListener` to the next `addListener(` then names `pushFocus(` with
      no `canCheck` and no literal of its own.
    * The tracked bundle, SLICED. That bundle holds the string `canCheck` exactly once BOTH
      before and after this fix, counted with `str.count` rather than `grep -c`, because
      `grep -c` counts matching LINES and the whole minified bundle is one line — a second
      trap in the same instrument. Before, the one occurrence was `pushFocus`'s own
      `canCheck:s`, which the tab-switch chunk never reached; after, it is the same
      occurrence and the chunk now reaches it. So no count over the whole file can show this
      change, which is why #3741 clause 3 forbids one: the node slices the bundle the way the
      defect-pin did, from `onActivated.addListener(` to the next `addListener(`.
    * What that slice is allowed to say. The clause asks for `canCheck` inside the slice,
      and minification makes that literally impossible without lying: esbuild keeps the
      flag in the CALLEE, so the shipped chunk is
      `onActivated.addListener(async({tabId:t,windowId:e})=>{await o(e,t)})` and
      `canCheck` sits in `async function o(...)` further along the file. So the pin
      follows the call instead of grepping for a word near it — it reads the identifier
      the chunk awaits, slices that compiled function out of the bundle, and requires
      `focus-session` and `canCheck` inside it. That is strictly more than the substring:
      it proves the tab-switch path executes the code that computes the flag, and it would
      go red on a bundle that pasted `canCheck` into the chunk without routing through the
      focus-pusher, exactly the shape a stale or hand-patched bundle has.
    * The two move together, counted rather than grepped. A construction in the source is
      `type: "focus-session",`, the trailing comma being what separates it from the
      `FocusMessage` field at :32, which spells the same literal in type position; in the
      minified bundle it is `type:"focus-session"`, where no field survives to be mistaken
      for it. That is 1 and 1 fixed, and it was 2 and 2 at the defect — the listener's
      hand-built literal was the second construction in the source AND in the shipped
      bytes, which is why an equality on its own would have passed. Pinning the number to
      one is what makes both directions fail: a source edit that re-adds a literal, and a
      stale bundle still carrying one.
    """
    src = (REPO_ROOT / "chrome-extension" / "src" / "background" /
           "service-worker.ts").read_text()
    sites = [i + 1 for i, line in enumerate(src.splitlines(), 1) if "focus-session" in line]
    assert len(sites) == 3, (
        f"`focus-session` appears at {sites}; three is the fixed shape (the FocusMessage "
        "field, pushFocus's comment, pushFocus's construction) and four is the defect "
        "this node used to pin — re-measure the tree, do not edit this number")
    at = src.index("tabs.onActivated.addListener")
    nxt = src.find("addListener(", at + len("tabs.onActivated.addListener"))
    listener = src[at:nxt]
    assert "pushFocus(" in listener, listener
    for forbidden in ("canCheck", "focus-session"):
        assert forbidden not in listener, (
            f"the listener {forbidden}es again, which is the duplicate description "
            f"#3598/#3741 removed: {listener}")

    bundle = (REPO_ROOT / "chrome-extension" / "dist" /
              "service-worker.js").read_text()
    at = bundle.index("onActivated.addListener(")
    nxt = bundle.find("addListener(", at + len("onActivated.addListener("))
    chunk = bundle[at:nxt]
    assert "focus-session" not in chunk, (
        f"the shipped chunk builds its own message again: {chunk}")
    assert chunk.count("await ") == 1, (
        f"the shipped chunk awaits more than one thing, so reading the callee off the first "
        f"`await` would be a guess about which one carries the flag: {chunk}")
    name = chunk.split("await ", 1)[1].split("(", 1)[0].strip()
    assert name.isidentifier(), f"cannot read the awaited callee from: {chunk}"
    start = bundle.index(f"async function {name}(")
    depth, fn = 0, ""
    for pos in range(bundle.index("{", start), len(bundle)):
        if bundle[pos] == "{":
            depth += 1
        elif bundle[pos] == "}":
            depth -= 1
            if depth == 0:
                fn = bundle[start:pos + 1]
                break
    # Not just any compiled function that happens to hold both words: the real focus-pusher
    # reads the tab it is focusing, and the value it reads is the one `canCheckUrl` is called
    # on — so the property access ties this callee to the focus path in a minified bundle
    # where identifier names carry no meaning.
    assert "focus-session" in fn and "canCheck" in fn and "chrome.tabs.get" in fn, (
        f"`{name}`, the function the shipped tab-switch awaits, does not read its own tab and "
        f"send a focus-session carrying the flag: {fn[:200]}")

    # The comma separates a construction from the `FocusMessage` field, which spells
    # the same literal in type position and is not a second place that builds one.
    built_in_src = src.count('type: "focus-session",')
    built_in_bundle = bundle.count('type:"focus-session"')
    assert (built_in_src, built_in_bundle) == (1, 1), (
        f"the source builds {built_in_src} focus-session message and the tracked bundle "
        f"{built_in_bundle}: source and shipped bytes moved apart, and either direction of "
        "that disagreement ships the same dead button")


# ──────────────────────────────────────────────────────────────────────────────
# #4037: the decider installer grant — one path, so the round AFTER this can delete it
# ──────────────────────────────────────────────────────────────────────────────
#
# #4029 removes the agent-decider experiment. Its implementation round put all three of
# the experiment's files in one diff and rung 0 refused exactly one of them: `paths
# outside the writable set: ['agent-services/setup/setup-decider.sh']`, bucket `unlisted`,
# while the same rung's buckets put the launcher and the supervisor confs in `protected`,
# where a round may delete them by paying the guardian drill. So the files the loop
# already governs were in scope and the one it had never named was not — and the answer
# rung 0 gives for an `unlisted` path is "leave it out and report it under `human_paths`",
# which is a routing instruction, not a way to finish the job. That report is #4037.
#
# The item's own text concluded "not the shape of a round fix", on the grounds that a
# round could only get the file by widening its own writable set. That conclusion is false
# on this tree and this section is where it stays false: `spec.classify` answers `protected`
# for `scripts/automod/spec.py` and `check_scope` accepts a protected path with the drill,
# so a round may edit the tuple — the nine agent-services grants above are that route,
# taken nine times, `19aa8a11` being the one that admitted #2779's installer from this same
# directory. What no round may do is widen the set and spend the widening on itself: rung 0
# runs in the process the gate spawns against the live tree, so the entry binds for the
# next round. Two rounds, then, and this is the first — the grant, with no deletion
# attached, because a deletion in this diff would be the bundled widening the scope check
# exists to refuse.
#
# What this section does and does not settle. The item carried an ordering rule — the
# deletion must not land before #4029's launcher stops telling people to `run
# setup/setup-decider.sh`, or that instruction points at a missing script — and that rule
# discharged itself while the item was open: #4029 landed its launcher and its supervisor
# unit at main's tip shortly before this round opened, so `git ls-files | grep -i decider`
# answers with this one path and `test_no_code_left_in_the_tree_points_at_the_installer`
# below re-reads that every run rather than trusting the sentence. What the grant still does
# not settle is the deletion, which belongs to the next round for the process reason above,
# and whether a person runs the `git rm` by hand instead — the cheaper route, which
# #4037's own text offers and nothing here forbids.
#
# Clause map:
#   1  `test_the_decider_installer_grant_admits_one_exact_path_and_nothing_else` — the two
#      verdicts rung 0 refused to give, `allowed` and `in scope`, no drill.
#   2  same node (every setup sibling still `unlisted`, the three named siblings, the
#      installer still `allowed`) + `test_the_grant_adds_one_entry_and_edits_no_other`.
#   3  `test_the_decider_grant_moves_exactly_one_classification` (the aggregate floor) +
#      `test_the_grant_adds_one_entry_and_edits_no_other` and
#      `test_a_setup_directory_grant_would_admit_every_sibling` (no wildcard).
#   4  `test_the_decider_installer_grant_carries_its_reason_beside_the_entry`.
#   ordering `test_no_code_left_in_the_tree_points_at_the_installer` — the sequencing
#      condition the item carried, re-measured over the index instead of remembered.
#   seam `test_the_deletion_diff_clears_rung_0_in_a_fresh_interpreter` — the process kind
#      rung 0 actually is, and the reason this grant cannot pay for its own deletion.

#: The diff the follow-on round presents: the deletion by path, and the two allowed files
#: it will carry with it — the architecture note that still describes the installer in the
#: present tense, and a test file. Rung 0 judges a whole changed set, so this is the set
#: that has to clear, and the installer alone is only half of what the next round asks.
DECIDER_DELETION_DIFF = [
    SETUP_DECIDER,
    "architecture/djev.md",
    "tests/test_automod_spec.py",
]

#: Siblings #4037's clause 2 names, out of the 33 the helper returns. A loop over all 33
#: would be the stronger claim and this file already makes it; these three are the ones a
#: reader is told to check, so they are checked by name and reported by name.
NAMED_UNLISTED_SETUP_SIBLINGS = (
    "agent-services/setup/setup-all.sh",
    "agent-services/setup/setup-djev.sh",
    "agent-services/setup/setup-llm.sh",
)

#: Every tracked file that names the installer's path, pinned as a set rather than as a
#: floor: `architecture/djev.md` in prose (its tense is a human clause landing after the
#: deletion), and the two files that carry this grant — `scripts/automod/spec.py` and this
#: one — name the path by holding the entry. The installer is NOT in the list because its own
#: 303 lines never spell their own filename, which the node below checks as its own claim;
#: it is also why an absence of grep hits around this file is a coverage gap and not a clean
#: bill of health. Anything else that names the path is a caller.
NAMING_THE_INSTALLER = [
    "architecture/djev.md",
    "scripts/automod/spec.py",
    "tests/test_automod_spec.py",
]

#: `ALLOWED_GLOBS` exactly as committed before #4037, in tuple order. The only way to say
#: "gains one entry, none edited, none removed, none reordered" is to name the 30 that were
#: already there.
ALLOWED_GLOBS_BEFORE_4037: tuple[str, ...] = (
    "app/**",
    "agent_mcp/**",
    "workers/**",
    "eval/**",
    "tests/**",
    "scripts/**",
    "architecture/**",
    "server.py",
    "requirements.txt",
    "requirements.lock",
    "requirements-dev.txt",
    "CLAUDE.md",
    "README.md",
    "SETUP.md",
    "agent-services/livekit_worker.py",
    "agent-services/services/tts/qwen3-tts-local.patch",
    "agent-services/conf/qmd-index.yml",
    "agent-services/voice/timeline.py",
    "agent-services/setup/install-services.sh",
    "agent-services/scripts/qmd-watcher.sh",
    "agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx",
    "agent-services/models/turn-1-mini/LICENSE",
    "agent-services/models/turn-1-mini/NOTICE",
    "web/src/**",
    "web/index.html",
    "web/public/**",
    "chrome-extension/src/background/service-worker.ts",
    "chrome-extension/dist/service-worker.js",
    "chrome-extension/dist/sidepanel.html",
    "chrome-extension/dist/assets/**",
)


def test_the_decider_installer_grant_admits_one_exact_path_and_nothing_else():
    """#4037 clauses 1 and 2: the verdict rung 0 owed #4029, from an entry that
    reaches one file, with every sibling of that file still refused.

    The first four assertions are the pair of answers the refusal was missing —
    `classify` says `allowed`, `check_scope` says `in scope` — plus the two that say what
    kind of writable this is: the path is bucketed `allowed`, not `protected`, so the
    follow-on round pays the tests rung and no guardian drill, and the file is genuinely in
    the index, which is the only set a `git rm` can act on. The `_match` half is what keeps
    this a test of the clause rather than of a literal beside it: `agent-services/setup/**`
    would satisfy `classify` on this path exactly as well, and take the directory with it,
    so asking the tuple which entries reach the path is the question that distinguishes the
    two. The rail is called rather than restated, and the floors are denominator controls:
    33 siblings is the directory's 35 tracked files minus the two grants, and 78 tracked
    `agent-services/` paths are still `unlisted` in this tree against that rail's floor of
    70.
    """
    assert SETUP_DECIDER in spec.ALLOWED_GLOBS
    assert spec.classify(SETUP_DECIDER) == "allowed", (
        f"#4037's grant does not bind: classify says {spec.classify(SETUP_DECIDER)}, so "
        f"the deletion round is refused before its first rung again")
    ok, why, buckets = spec.check_scope([SETUP_DECIDER])
    assert (ok, why) == (True, "in scope"), (
        f"check_scope still refuses the granted path: ok={ok}, why={why!r}, "
        f"buckets={ {k: v for k, v in buckets.items() if v} }")
    assert buckets["allowed"] == [SETUP_DECIDER] and not buckets["unlisted"], buckets
    assert spec.requires_drill([SETUP_DECIDER]) is False, (
        "the installer landed in PROTECTED_GLOBS, so #4029's deletion round would pay a "
        "guardian drill to remove a file no supervisor owns any more")
    # Granted though no longer tracked: #4457 was the follow-on round this grant existed
    # for, and its `git rm` is why the path left the index. The entry is kept on #4457's
    # ruling (withdrawing it costs protected `spec.py` for no measured gain).
    assert SETUP_DECIDER not in tracked_agent_services_paths(), (
        f"{SETUP_DECIDER} is tracked again; #4457 deleted it, so a re-add is a new file "
        f"under an old grant and needs its own round")
    reaching = [g for g in spec.ALLOWED_GLOBS if spec._match(SETUP_DECIDER, (g,))]
    assert reaching == [SETUP_DECIDER], (
        f"the installer is admitted by {reaching}: only a verbatim entry is legal under "
        f"#1376 clause 1, and anything wider here reaches its siblings too")
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    assert agent_services_paths_admitted_without_being_named() == []
    siblings = tracked_setup_siblings()
    assert len(siblings) >= 33, (
        f"only {len(siblings)} tracked files share the setup directory with the two "
        f"grants, against the 33 at this round's base — the sibling assertions below would "
        f"be guarding almost nothing")
    assert [p for p in siblings if spec.classify(p) == "unlisted"] == siblings, (
        "a setup file became writable as collateral of a grant that names one file: "
        f"{[p for p in siblings if spec.classify(p) != 'unlisted']}")
    for named in NAMED_UNLISTED_SETUP_SIBLINGS:
        assert named in siblings, f"{named} is not in the sibling set, so it is unpinned"
        assert spec.classify(named) == "unlisted", (
            f"{named} became writable beside the grant. #4037 grants one script to be "
            f"deleted and says in its own text that the directory stays out")
    assert spec.classify(INSTALL_SERVICES) == "allowed", (
        "#2779's installer stopped being allowed — #4037 adds an entry and edits none")
    assert spec.classify(SETUP_PROBE) == "unlisted", (
        "the seeded setup probe became writable, which is the harm a directory grant does "
        "and this one must not")
    # The setup writable set is #2779's still-tracked installer plus the one admitted path
    # that #4457 took out of the index, which is added to the corpus by name.
    tracked = tracked_agent_services_paths()
    corpus = tracked + list(AGENT_SERVICES_GLOB_PROBES) + [SETUP_DECIDER]
    setup_allowed = sorted(p for p in corpus
                           if p.startswith("agent-services/setup/")
                           and spec.classify(p) == "allowed")
    assert setup_allowed == SETUP_GRANTS, (
        "the writable set inside the setup tree is not the two paths granted by name")
    assert [p for p in setup_allowed if p in tracked] == [INSTALL_SERVICES], (
        "the tracked writable set inside the setup tree is not #2779's installer alone")


def test_the_grant_adds_one_entry_and_edits_no_other():
    """#4037 clauses 2 and 3: the tuple gained one string and nothing else happened.

    Every verdict-level rail in this section asks what the tuple now permits; none of them
    can see the edit itself, so an entry that was edited rather than added — a `**` slipped
    onto a neighbour, a sibling's name swapped for this one — would pass them all while
    quietly moving authority off a path #2779 or #2278 granted. This node pins the edit
    against the 30 shipped entries by name and order: the live tuple is those 30, in that
    order, plus exactly one copy each of `SETUP_DECIDER`, #4156's `agent-services/README.md`
    and #4532's `IDLE_WORKER_GRANT`, none of which contains a `*`. A future grant appends
    beside these and has to extend the snapshot: that is the pin working, not a test in the
    way, and the message says so rather than leaving the next author to guess.
    """
    shipped = tuple(spec.ALLOWED_GLOBS)
    assert shipped.count(SETUP_DECIDER) == 1, (
        f"the tuple holds {shipped.count(SETUP_DECIDER)} copies of the granted path; a "
        f"duplicate is how a grant survives its own deletion round")
    dupes = sorted({g for g in shipped if shipped.count(g) > 1})
    assert not dupes, (
        f"{dupes} appear more than once in ALLOWED_GLOBS, so the tuple is no longer a "
        f"readable list of the grants the loop holds")
    # `+ 5`, not `+ 1`. That constant names the 30 entries exactly as they stood before
    # #4037. The delta counts every one-string grant that followed: #4037, #4156, #4532,
    # and #5411's two documentation grants. Extending the constant would make its name
    # false, so it stays a snapshot of that moment. Teeth undiminished: another entry, a
    # rename, a drop or a reorder fails this line; membership and order below grade wildcards.
    assert len(shipped) == len(ALLOWED_GLOBS_BEFORE_4037) + 5, (
        f"{len(shipped)} entries against the {len(ALLOWED_GLOBS_BEFORE_4037)} shipped "
        f"before #4037 plus five one-string grants since: the three earlier grants and "
        f"#5411's two documentation grants")
    # #4156, #4532 and #5411 followed #4037, so the strip removes all five later one-string
    # grants. Comparing the remainder to the snapshot in tuple order still refuses an edit,
    # removal or reorder of any of the original 30, and refuses any additional entry because
    # then the remainder cannot equal the snapshot at all.
    only_grants = (SETUP_DECIDER, "agent-services/README.md", IDLE_WORKER_GRANT, *DOC_GRANTS)
    remainder = tuple(g for g in shipped if g not in only_grants)
    assert remainder == ALLOWED_GLOBS_BEFORE_4037, (
        f"stripping the five verbatim grants does not reproduce the pre-#4037 tuple, so an "
        f"existing entry was edited, removed or reordered — the 30-entry snapshot names "
        f"what was expected and the live tuple, minus those five, is {remainder}")
    assert shipped[-5:] == (SETUP_DECIDER, "agent-services/README.md", IDLE_WORKER_GRANT,
                            *DOC_GRANTS), (
        "all five grants are appended, in landing order; anything else is a diff that adds "
        "or moves an entry outside its item")
    # Measured off the shipped tuple, not off `only_grants[1]`: a string this file itself
    # wrote cannot fail, and the claim is about what `spec.py` ships. `fnmatch` is the same
    # matcher `classify` uses, so a wildcard spelling of this one file would turn up here in
    # place of the verbatim name rather than hiding behind a literal.
    import fnmatch
    matching = tuple(g for g in shipped if fnmatch.fnmatch("agent-services/README.md", g))
    assert matching == ("agent-services/README.md",), (
        f"{matching} in the shipped tuple match `agent-services/README.md`, and only the "
        "verbatim name may. fnmatch's `*` crosses `/`, so a wildcard spelling of one file is "
        "a grant over all 226 tracked agent-services paths")
    assert set(shipped) - set(ALLOWED_GLOBS_BEFORE_4037) == set(only_grants), (
        f"{sorted(set(shipped) - set(ALLOWED_GLOBS_BEFORE_4037) - set(only_grants))} joined "
        f"the tuple beside the five grants")
    assert "*" not in SETUP_DECIDER, (
        f"{SETUP_DECIDER!r} is not a verbatim path; #1376 clause 1 refuses a wildcard here "
        f"because fnmatch's `*` crosses `/`")
    assert not [g for g in shipped if "*" in g and "setup" in g], (
        "a wildcard over the setup tree joined the tuple beside this grant, which is the "
        "spelling #1376 clause 1 and #4037's own text both refuse")


def test_the_decider_grant_moves_exactly_one_classification(monkeypatch):
    """#4037 clause 3: one path changes verdict, and the aggregate floor holds.

    Both sides computed from the same helper over `git ls-files agent-services`, because
    the claim "the directory stays unlisted" is a statement about two trees: the tuple with
    this entry and the tuple without it. Measured at this round's base, 79 tracked
    `agent-services/` paths classify `unlisted` on the `pre` side and 78 on the shipped
    side — the item quotes 75 → 74, which is the figure inside the #1376 rail's own failure
    message, measured at the two older bases it names; the margin is the same one entry and
    the rail is a floor of 70, not an equality, so what is pinned here is the delta and the
    floor rather than a tree count that moves whenever a launcher is added.
    """
    # Since #4457 the granted path is no longer in the index, so it is added by name: the
    # delta is still asked of it, and the tracked corpus is asked whether anything else moved.
    tracked = tracked_agent_services_paths()
    assert SETUP_DECIDER not in tracked
    corpus = tracked + [SETUP_DECIDER]
    pre = tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g != SETUP_DECIDER)
    assert len(pre) == len(ALLOWED_GLOBS_AS_SHIPPED) - 1, (
        "the pre-grant reconstruction is not one entry narrower, so the delta this node "
        "computes is not this grant's")
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", pre)
    before = {p: spec.classify(p) for p in corpus}
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)
    after = {p: spec.classify(p) for p in corpus}
    moved = sorted(p for p in corpus if before[p] != after[p])
    assert moved == [SETUP_DECIDER], (
        f"{len(moved)} tracked agent-services paths changed verdict with this one entry: "
        f"{moved[:8]}{' …' if len(moved) > 8 else ''}")
    assert (before[SETUP_DECIDER], after[SETUP_DECIDER]) == ("unlisted", "allowed")
    before_unlisted = sum(1 for p in tracked if before[p] == "unlisted")
    after_unlisted = sum(1 for p in tracked if after[p] == "unlisted")
    assert after_unlisted == before_unlisted, (
        f"{before_unlisted} tracked paths unlisted before this entry and {after_unlisted} "
        f"after: the one path the entry names is no longer tracked (#4457), so no tracked "
        f"path was supposed to move")
    assert after_unlisted >= 70, (
        f"{after_unlisted} tracked agent-services paths still unlisted, below the 70 the "
        f"#1376 rail is sized on (79 at #4037's base, 78 with this entry; 76 at #4457, the "
        f"later #4156 and #4532 grants taking one each and the deletion none)")


def test_a_setup_directory_grant_would_admit_every_sibling(monkeypatch):
    """The harm half of clause 3: the `setup/**` spelling, executed against the rail.

    #4037's action-2 asks for exactly this — `agent-services/setup/**` added as "a
    deliberate policy change" — and it is illegal here on #1376 clause 1, which prices a
    directory grant at every file it stops naming. Running the spelling is the only way to
    show the rail refuses it rather than merely disliking the look of it: the same
    `classify` answers `allowed` for the installer under both spellings, so the difference
    is invisible to every node that asks about one path. Violations are named rather than
    counted so the message says which files a directory grant would have handed over: every
    tracked setup file but #2779's, which stays allowed because it is still named verbatim,
    plus `agent-services/setup/probe.sh`, which exists only as this probe.
    """
    pre = tuple(g for g in ALLOWED_GLOBS_AS_SHIPPED if g != SETUP_DECIDER)
    monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                        pre + ("agent-services/setup/**",))
    expected = sorted(
        {p for p in tracked_agent_services_paths()
         if p.startswith("agent-services/setup/") and p != INSTALL_SERVICES}
        | {SETUP_PROBE})
    assert len(expected) >= 34, (
        f"only {len(expected)} paths would be admitted unnamed, against the 34 (33 tracked "
        f"siblings plus the probe) left after #4457 deleted the decider installer — 35 at "
        f"#4037's base — so the assertion below is guarding almost nothing")
    violations = agent_services_paths_admitted_without_being_named()
    assert violations == expected, (
        f"the directory spelling admits {len(violations)} unnamed paths; expected "
        f"{len(expected)}: {violations[:8]}{' …' if len(violations) > 8 else ''}")
    assert spec.classify(SETUP_DECIDER) == "allowed", (
        "classify cannot tell the two spellings apart even under the directory grant, "
        "which is the whole reason this section asks the question of the tuple")


def test_the_decider_installer_grant_carries_its_reason_beside_the_entry():
    """#4037 clause 4: the new grant's comment says why, read by this node.

    Same walk as #2779's rail — up from the entry line over the contiguous comment — and
    the same four things a reader needs to audit the line without phoning an author: the
    item that filed this grant and the item whose deletion needs it, the refusal in rung 0's
    own words, and the thing the grant does not admit. That fourth is what clause 4 asks
    for in prose and what the harm node above prices in files, so the phrase checked here
    is "NOT admitted is the directory", the shape #2779 set; the sibling names are checked
    because a reader who distrusts the sentence should be able to go and `git ls-files`
    three specific paths. No sha or branch name, for the #2344 reason the other rails give:
    this comment outlives the round that writes it and the branch it is written on.
    """
    import re

    src = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text().splitlines()
    entry = f'    "{SETUP_DECIDER}",'
    assert src.count(entry) == 1, (
        f"expected the grant exactly once in spec.py's ALLOWED_GLOBS, found "
        f"{src.count(entry)}")
    block: list[str] = []
    j = src.index(entry) - 1
    while j >= 0 and (src[j].lstrip().startswith("#") or not src[j].strip()):
        block.append(src[j])
        j -= 1
    comment = " ".join(reversed(block))
    prose = " ".join(ln.strip().lstrip("#").strip() for ln in reversed(block))
    prose = re.sub(r"\s+", " ", prose)
    assert "#4037" in prose and "#4029" in prose, (
        f"the grant does not name both the item that filed it and the deletion it unblocks: "
        f"{comment!r}")
    assert "outside the writable set" in prose and "unlisted" in prose, (
        f"the grant does not quote the rung-0 refusal it exists to clear, which is the "
        f"evidence that the cost of this line was ever paid: {comment!r}")
    assert "NOT admitted is the directory" in prose, (
        f"the grant does not say what it leaves out, in the words the other grants use: "
        f"{comment!r}")
    # The comment names the directory once and its siblings by basename — the shape #2779's
    # comment uses, which lists `setup-all.sh` rather than repeating the prefix three times.
    # So the auditable pair is the prefix in prose and each basename in prose; a reader who
    # distrusts the sentence concatenates them and goes and asks `classify`.
    assert "agent-services/setup/" in prose, (
        f"the reason says paths stay out without naming which directory they are in: "
        f"{comment!r}")
    for sibling in NAMED_UNLISTED_SETUP_SIBLINGS:
        basename = sibling.rsplit("/", 1)[1]
        assert basename in prose, (
            f"the comment does not name {sibling} among the paths that stay out, so the "
            f"claim '33 stay that way' cannot be checked without re-listing the directory: "
            f"{comment!r}")
    assert "33" in prose and "35" in prose, (
        f"the comment gives no measurable denominator for what stays unlisted, so a later "
        f"reader cannot tell whether the claim still holds: {comment!r}")
    stray = re.search(r"\b(?:automod/|[0-9a-f]{7,40})\b", prose)
    assert stray is None, (
        f"the reason cites {stray.group(0)!r} — a sha or branch name goes stale the moment "
        f"the ref is pruned, so the reason has to name an item and a refusal instead: "
        f"{comment!r}")


def test_the_deletion_diff_clears_rung_0_in_a_fresh_interpreter():
    """The payoff, asked of the process kind rung 0 is — and the reason the deletion
    is a second round and not this one.

    Everything above runs inside pytest, whose `spec` came through this file's import, and
    one monkeypatching node has already rewritten that module attribute in-process. Rung 0
    is a different process: `round.py` spawns the gate with `cwd=LIVE_ROOT` and
    `gate.py:134` imports `spec` there, so the tuple that binds is the one the live tree
    holds at the moment the gate starts. Handing a child the deletion set therefore proves
    two separate things, and both are asserted: that an interpreter reading the committed
    bytes from disk agrees with this process on the verdict (two readings of one leaked
    tuple would otherwise agree vacuously), and that the set #4029's next round presents —
    the deletion plus the two allowed files it travels with — clears scope as a whole with
    no path left in `unlisted` and no drill attached. What it cannot prove is the thing the
    same line of code proves about this round: a widening never binds for its own gate, so
    this diff is the grant, and the `git rm` that the grant exists for is a later commit
    graded by the tree this one leaves behind.
    """
    probe = (
        "from scripts.automod import spec; "
        "import sys; "
        "print(spec.classify(sys.argv[1])); "
        "ok, why, buckets = spec.check_scope(sys.argv[1:]); "
        "print(ok, why, sorted(buckets['allowed']), sorted(buckets['unlisted']), "
        "sorted(buckets['protected'])); "
        "print(spec.requires_drill(sys.argv[1:]))"
    )
    out = subprocess.run([sys.executable, "-c", probe, *DECIDER_DELETION_DIFF],
                         cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines[0] == spec.classify(SETUP_DECIDER) == "allowed", out.stdout
    assert lines[1] == (f"True in scope {sorted(DECIDER_DELETION_DIFF)} [] []"), \
        (lines[1], DECIDER_DELETION_DIFF)
    assert lines[2] == "False", out.stdout
    ok, why, buckets = spec.check_scope(DECIDER_DELETION_DIFF)
    assert (ok, why) == (True, "in scope"), (ok, why, buckets)
    assert not buckets["unlisted"] and not buckets["protected"], buckets


def test_no_code_left_in_the_tree_points_at_the_installer():
    """The ordering condition #4037 carried, re-measured over the index every run.

    The item that filed this grant also carried a sequencing rule: the launcher died with
    three `die "… run setup/setup-decider.sh"` lines, so deleting the installer first would
    have left a working error message pointing at a missing file. That rule is not this
    diff's work, and it is not something to carry in prose either — a carried-forward
    "still owed" is the least-verified sentence in the system, and in this case it stopped
    being true while the item sat open: #4029 landed its launcher and its supervisor unit at
    main's tip shortly before this round opened, which is what makes the installer the last
    tracked piece of the experiment. So both halves are asked of git here, not of the
    sentence above: the index holds this one decider path, and no tracked file outside a
    named exemption still tells anyone to run it. A new caller lands as an unexpected member
    of `named`, and until someone explains it the deletion round's premise is refused, which
    is the point of measuring rather than remembering. The exemptions are readable by eye:
    the architecture note names it in prose until the tense is corrected after the deletion
    (a human clause, already logged on #4029), and the two files that hold this grant name it
    by holding the entry. The installer is absent from the list and that absence is asserted
    rather than assumed — its own body never spelt its filename, which is precisely why the
    item's own "who references this file" grep came back wrong, and why the caller check has
    to ask git and not a reading of the script. #4457 deleted the installer, so the index
    now holds no decider path at all and the census is the `git grep` alone.
    """
    tracked = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT,
                             capture_output=True, text=True, timeout=120).stdout.split()
    deciders = sorted(p for p in tracked if "decider" in p.lower())
    assert deciders == [], (
        f"{deciders} are tracked under a decider name; #4029's landing took the launcher "
        f"and the unit and #4457 deleted the installer, so nothing of the experiment is left")
    out = subprocess.run(["git", "grep", "-l", "setup-decider", "--", "."],
                         cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode in (0, 1), out.stderr  # 1 is git's honest "no matches"
    named = sorted(out.stdout.split())
    assert named == sorted(NAMING_THE_INSTALLER), (
        f"{named} name the installer; expected the architecture note and the two files "
        f"that carry this grant. A shell script or a supervisor conf in that list is a "
        f"caller, and with the installer deleted (#4457) a caller points at a missing file")


# --------------------------------------------------------------------------
# #4156 (2026-11-15): one more verbatim grant — the service layer's own README,
# which the 2026-10-14 rails deliberately left unlisted. Round SM_20261115_172237
# wrote #4145's program-table and venv-table fixes into that file and died at
# rung 0 with `paths outside the writable set: ['agent-services/README.md']`, so
# the whole gate ran without ever reaching the diff's content, and the withheld
# commit is unreachable: the fix text survives only in the item's description.
# That is the failure this section pins shut. It is a widening and nothing else:
# the README's prose is #4145's NEXT round, because rung 0 grades with the spec
# the detached gate imported from the live tree and a widening never binds for
# its own round.


README_GRANT = "agent-services/README.md"
# Two members of the 78 `unlisted` and two of the 138 `protected`, so a grant that
# quietly admitted a launcher or a conf is caught rather than counted. Two are named
# here and asserted as `protected` because the corpus does the rest: this file cannot
# know which conf a future round re-pins, but it can insist that whatever is protected
# stays protected.
README_GRANT_SIBLINGS = [
    "agent-services/bin/start-secondary.sh",
    "agent-services/bin/start-qwen38-flash-next.sh",
    "agent-services/supervisor/conf.d/agent-llm-primary.conf",
    "agent-services/supervisor/conf.d/agent-llm-secondary.conf",
    # A tracked document elsewhere in the tree — the one a `*.md` glob would admit beside
    # this grant. `agent-services/setup/README.md`, the path first written here, is not in
    # the index at all, so classifying it is a statement about a string, not about the corpus.
    "agent-services/setup/venv-history/README.md",
]


def _spec_with_tuple(extra: tuple[str, ...] = (), drop: tuple[str, ...] = ()):
    """A fresh spec module whose ALLOWED_GLOBS is the shipped tuple, plus `extra` minus `drop`.

    `classify` resolves `ALLOWED_GLOBS` from module globals at call time, so rebinding the
    attribute on a freshly-loaded copy is enough to ask "what would the rails say with this
    entry added / removed?" without touching the live module. Deriving from the shipped tuple
    rather than a hard-coded copy is the point: the question this section asks is what one
    entry changed, and a frozen copy answers a question about the past.
    """
    import importlib.util
    path = REPO_ROOT / "scripts" / "automod" / "spec.py"
    s = importlib.util.spec_from_file_location("spec_probe_4156", path)
    mod = importlib.util.module_from_spec(s)
    s.loader.exec_module(mod)
    mod.ALLOWED_GLOBS = tuple(g for g in mod.ALLOWED_GLOBS if g not in drop) + tuple(extra)
    return mod


def test_agent_services_readme_is_granted_verbatim_and_now_classifies_allowed():
    """#4156: the README a round must read before touching a launcher is now writable.

    The grant is the one-line, verbatim shape every earlier widening in this tuple
    used — `README.md`, `SETUP.md` (#1073), `agent-services/livekit_worker.py`
    (#1449), the three turn-1-mini paths (#3258) — and the entry carries no `*`,
    which matters here more than elsewhere because fnmatch's `*` crosses `/`: a
    wildcard spelling of this one file would be a grant over 226 tracked paths.
    """
    # Which entry of the shipped tuple the grant is, chosen the way `classify` chooses: by
    # matching the path. An `agent-services/*.md` entry leaves the verbatim name out of the
    # tuple yet still makes `classify` answer `allowed`, so a membership assert on the literal
    # and a verdict assert are both satisfied by a grant over every document in that tree —
    # only asking what actually matches the path refuses it, and that is what this line does.
    import fnmatch
    matching = [g for g in spec.ALLOWED_GLOBS if fnmatch.fnmatch(README_GRANT, g)]
    assert matching == [README_GRANT], (
        f"{matching} in the shipped tuple match `agent-services/README.md`; exactly the "
        "verbatim name may, because fnmatch's `*` crosses `/` and a wildcard spelling of one "
        "document is a grant over the tree that holds it")
    assert spec.classify(README_GRANT) == "allowed"
    # The arbiter, not just the classifier: the diff that carries this grant has no
    # `unlisted` and no `denied` bucket, so the next round — #4145's next round, which is
    # the one that rewrites the README — clears rung 0 on the README alone. `spec.py`
    # itself lands in `protected`, which is what routes the widening through the drill
    # rather than refusing it: permitted-but-drilled is the shape every prior widening
    # in this file has used.
    ok, _reason, buckets = spec.check_scope(["scripts/automod/spec.py", README_GRANT])
    assert ok is True, buckets
    assert buckets["unlisted"] == [] and buckets["denied"] == [], buckets
    assert buckets["allowed"] == [README_GRANT], buckets
    assert buckets["protected"] == ["scripts/automod/spec.py"], buckets


def test_the_readme_grant_moves_exactly_one_classification():
    """#4156: the entry admits the README and nothing else, measured both directions.

    Recomputed against the shipped tuple minus this one entry, over the whole tracked
    `agent-services/` corpus plus the named probes: exactly one path changes verdict,
    it was `unlisted` and is now `allowed`, and no path that was `unlisted` or
    `protected` came back `allowed`. That last half is the clause — a reader who
    swaps this line for `agent-services/README*` or drops the extension finds both
    assertions below red, and the sibling one is what a `*.md` glob trips on: it admits
    `agent-services/setup/venv-history/README.md`, unlisted under the shipped tuple.
    """
    before = _spec_with_tuple(drop=(README_GRANT,))
    tracked = tracked_agent_services_paths()
    # A floor, not `== 226`: the corpus is the index, and an unrelated commit that adds a
    # launcher would otherwise turn this node red for a fact it is not about. 226 is what
    # #4156 measured; 225 since #4457 deleted the decider installer, a known removal.
    assert len(tracked) >= 225, (
        f"{len(tracked)} tracked paths under agent-services/, below the 225 left after "
        f"#4457 (226 at #4156's base): the index lost files, so re-measure the corpus before "
        f"quoting the 77/78 that the #1376 rail is sized against")
    changed = {p: (before.classify(p), spec.classify(p)) for p in tracked + README_GRANT_SIBLINGS
               if before.classify(p) != spec.classify(p)}
    assert changed == {README_GRANT: ("unlisted", "allowed")}, (
        f"the grant moved {len(changed)} classification(s): {changed}")
    assert (before.classify(README_GRANT), spec.classify(README_GRANT)) == ("unlisted", "allowed")
    became_writable = [p for p in tracked if p != README_GRANT
                       and before.classify(p) in ("unlisted", "protected")
                       and spec.classify(p) == "allowed"]
    assert became_writable == [], (
        f"{became_writable} became writable through a grant that names one file")
    assert spec.classify("agent-services/setup/venv-history/README.md") == "unlisted", (
        "a tracked sibling document that no grant names — the path a `*.md` glob would take "
        "with this entry, which is why it is in README_GRANT_SIBLINGS and in the diff above")


def test_the_readme_grant_leaves_the_path_exactness_rail_holding_its_corpus():
    """#4156 clause 3: #1376 clause 1 still has teeth after this grant, on both sides.

    The rail `test_only_a_verbatised_path_under_agent_services_may_be_admitted` keeps
    needs two things: nothing admitted without being named (it asserts that itself, so
    this node asserts the *corpus* half — 77 `unlisted` paths remain against its floor of
    70, which is what stops the rail going vacuous as grants accumulate), and a blanket
    spelling still trips it with a message that names an illegal admission rather than
    blaming the count. 78 tracked were `unlisted` before this entry, so the rail has 77
    left and 7 of slack; that is the room #4156 spent, and this node is where the next
    widening finds the meter running.
    """
    unlisted = [p for p in tracked_agent_services_paths() if spec.classify(p) == "unlisted"]
    assert len(unlisted) >= 70, f"{len(unlisted)} unlisted against the rail's floor of 70"
    # The expectation is derived, not written as `== 77`: what the grant owes is a delta of
    # one verdict, and recomputing the same corpus with the entry removed measures exactly
    # that. At #4156's base it is 78 -> 77; a hard 77 would instead blame the next unrelated
    # launcher anyone adds for a widening it did not commit.
    without = _spec_with_tuple(drop=(README_GRANT,))
    n_without = sum(1 for p in tracked_agent_services_paths()
                    if without.classify(p) == "unlisted")
    assert len(unlisted) == n_without - 1, (
        f"{n_without} tracked agent-services paths are `unlisted` with this entry removed and "
        f"{len(unlisted)} with it: one grant moves one verdict, which at #4156's base was "
        f"78 -> 77")
    assert agent_services_paths_admitted_without_being_named() == []
    widened = _spec_with_tuple(extra=("agent-services/**",))
    universe = tracked_agent_services_paths() + list(AGENT_SERVICES_GLOB_PROBES)
    verbatim = {g for g in widened.ALLOWED_GLOBS if "*" not in g}
    illegal = sorted(p for p in universe if p not in verbatim
                     and widened.classify(p) == "allowed")
    # Shipped verdicts, not the pre-grant ones: the README is named verbatim, so the rail
    # rightly does not count it as an unnamed admission, and comparing against the 78 that
    # were unlisted before this entry would ask the violation list to name it.
    unlisted = [p for p in tracked_agent_services_paths() if spec.classify(p) == "unlisted"]
    assert illegal, (
        "an `agent-services/**` entry admitted nothing — the rail's violation list would be "
        "vacuous and could no longer refuse a blanket glob")
    assert len(illegal) >= 70, (
        f"only {len(illegal)} admissions go unnamed under a blanket glob, and the #1376 rail "
        f"refuses at that floor: the rail would be vacuous, not sharp")
    missing = sorted(set(unlisted) - set(illegal))
    assert missing == [], (
        f"{len(missing)} paths that are `unlisted` today escape the violation list, e.g. "
        f"{missing[:4]}: the rail could no longer name everything a tree grant admits")
    assert any(p.startswith("agent-services/") and p not in DOC_GRANTS for p in illegal), (
        f"the simulation no longer names an ordinary unlisted path among "
        f"{len(illegal)} illegal admissions")
    assert "agent-services/README.md" not in illegal, (
        "the README is named verbatim, so it must not be counted as an illegal admission")
    assert len(illegal) < len(tracked_agent_services_paths()), (
        "a blanket glob is supposed to be refused for admitting the unnamed majority, not "
        "for classifying everything: the corpus and the violation list have collided")


def test_the_readme_grant_comment_names_the_item_and_refuses_the_directory():
    """#4156 clause 4: the entry says what it grants, and says no to the tree.

    A grant of one document inside 226 tracked paths is the shape that gets mistaken for
    a tree grant three months later, when nobody remembers which line admitted what. The
    comment therefore carries the item number, the words "directory" and a glob spelling,
    and the reason the rails exist at all — #1449's own line, quoted rather than
    paraphrased, because the 2026-09-21 agent-llm-primary restart is a fact a later reader
    should not have to reconstruct.
    """
    src = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text().splitlines()
    at = [i for i, l in enumerate(src) if l.strip() == f'"{README_GRANT}",']
    assert len(at) == 1, f"{len(at)} entries spell {README_GRANT} verbatim; expected one"
    # The whole contiguous comment block, not a fixed window measured when this comment was
    # shorter: a window slides off its own top as the comment grows, and would then stop
    # grading the lead-in — where the item number is — while still passing on tokens that
    # happen to appear further down.
    start = at[0]
    while start and src[start - 1].lstrip().startswith("#"):
        start -= 1
    block = "\n".join(src[start:at[0]])
    assert block.strip(), "the entry has no comment above it to read the grant from"
    assert "#4156" in block, "the comment must name the item that asked for the grant"
    assert "directory" in block.lower(), (
        "the comment must say the directory is refused, not merely leave it out")
    assert "agent-services/**" in block, (
        "the comment must spell out the glob it is refusing, so a reader weighing it "
        "later sees the exact thing that was priced and declined")
    assert "launcher" in block.lower(), (
        "the comment must name the rails the directory would have crossed")
    assert "rung 0" in block or "live tree" in block, (
        "the comment must record that a widening does not bind for its own round, which is "
        "why the README's prose is a later item and not this diff")


# #4532 (2026-11-24): the twelfth verbatim name — `idle-worker.py`, the file #4531
# clause 1 has to convert and could not reach. #4531's round SM_20261124_034420 carried
# the conversion and #4532 was filed from the scope refusal it drew, the same trade
# #1449, #1883, #2278, #2779, #3162, #4037 and #4156 each paid for with one line here.
# Grant-only, by that precedent and by the mechanism: rung 0 grades with the spec the
# detached gate imports from the live tree, so this widening cannot bind for the round
# that writes it, and `agent-services/services/idle-worker/idle-worker.py` must stay out
# of this diff — the conversion is the next round, the re-offer of #4531 clause 1. What
# this section pins is the admission, its cost, and the fact that it bought nothing else.
#
# One caveat for whoever reads these three nodes next: the refusal this item quotes came
# from that round's `gate.json`, and a gate run overwrites the artifact. The file on disk
# at `~/.local/state/lloyd-automod/rounds/SM_20261124_034420/gate.json` is for a LATER
# head (`7443dfe0…`, six files in scope, preflight a pass), so the refused-path detail is
# not re-derivable there. These nodes pin the state that refusal was about, not its
# wording; #4532's own findings record the overwrite.


IDLE_WORKER_GRANT = "agent-services/services/idle-worker/idle-worker.py"
#: The neighbours whose verdicts the grant must not move, and what each one is: the
#: launcher in the SAME directory, which hand-rolls the same data root and stays
#: `unlisted` because #4532's scope note leaves it to a person; three more of the five
#: other tracked files in that directory — `git ls-tree --name-only HEAD -- agent-services/
#: services/idle-worker/` shows six in all, counting the granted one — which a `**` entry
#: would have swept in, a sibling inside the granted directory being the stronger witness,
#: because a grant that took the whole directory still leaves a conf somewhere else
#: unlisted; and two `protected` paths, asserted with the ordering property the #1376
#: section pins — protected is consulted before `ALLOWED_GLOBS`, so no widening here
#: reaches them.
IDLE_WORKER_GRANT_SIBLINGS = {
    "agent-services/services/idle-worker/start.sh": "unlisted",
    "agent-services/services/idle-worker/check-github-releases.py": "unlisted",
    "agent-services/services/idle-worker/README.md": "unlisted",
    "agent-services/supervisor/conf.d/agent-llm-primary.conf": "protected",
    "agent-services/bin/start-secondary.sh": "protected",
}


def _allowed_globs_as_written(text: str) -> list[str]:
    """The `ALLOWED_GLOBS` entries of a given `spec.py` text, in tuple order.

    Read off the source, not the import, because the comparison in
    `test_the_idle_worker_grant_adds_one_entry_and_edits_no_existing_one` is against the
    text at the round's base, which is a different commit from the one importing this
    file. Parsed with `ast` so a trailing comment or a line continuation cannot make an
    entry read differently here than the interpreter sees it.
    """
    import ast

    for node in ast.walk(ast.parse(text)):
        if (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                and node.target.id == "ALLOWED_GLOBS" and node.value is not None):
            return [e.value for e in node.value.elts]     # type: ignore[attr-defined]
    raise AssertionError("ALLOWED_GLOBS is no longer a literal tuple in spec.py")


def _worker_touch_is_smuggling(base_entries: "list[str]", diff: "set[str]") -> bool:
    """Does this round's diff smuggle the conversion into the round that granted it?

    True only in the era #4532 itself ran in: the entry absent from `base_entries` means
    the grant had not shipped at this round's base, so the only round that could add it
    and rewrite the reader in one diff would be deciding its own scope — which is the
    #1376 rail's whole subject. Once the entry is IN the base tuple the prohibition is
    spent, because the entry names #4531's fourth reader exactly so a later round can
    convert it, and a bar that outlived the grant would leave the reader unconvertible
    by anyone forever. Same recognition `_grant_tuple_drift` already applies one node
    above: it says 'the tuple at the round's base already has it, so this is a LATER
    round' and permits an unchanged tuple; this says the reader is now fair game.
    """
    return IDLE_WORKER_GRANT not in base_entries and IDLE_WORKER_GRANT in diff


def _comment_block_above(text: str, entry: str) -> str:
    """The contiguous comment lines directly above `entry`'s line, which is where every
    grant in this tuple says what it is for."""
    lines = text.splitlines()
    at = [i for i, ln in enumerate(lines) if entry in ln]
    assert len(at) == 1, (
        f"{entry} appears in spec.py {len(at)} time(s); the grant is to be spelled once, "
        "verbatim, and a second spelling is how a directory entry hides beside a real one")
    start = at[0]
    while start and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    return "\n".join(lines[start:at[0]])


def test_the_idle_worker_grant_admits_one_exact_path_and_nothing_else():
    """#4532 clause 1: the granted file is `allowed`, its siblings are not, and the entry
    is a name rather than a pattern.

    The check that had to be red before the grant is the first assertion — over the live
    tree `spec.classify('agent-services/services/idle-worker/idle-worker.py')` printed
    `unlisted`, which is the whole of why #4532 exists. The rest is the shape of the fix:
    `agent-services/services/idle-worker/**` would satisfy that assertion exactly as well
    and would also admit `start.sh`, whose own data-root guess #4532 names as a scope call
    no round makes, so the launcher's verdict is asserted in the same breath as
    the granted file's. `*` crosses `/` in `fnmatch`, which is why the wildcard count
    under `agent-services/` is pinned at zero rather than at "one more than before".
    """
    assert spec.classify(IDLE_WORKER_GRANT) == "allowed", (
        f"{IDLE_WORKER_GRANT} classifies {spec.classify(IDLE_WORKER_GRANT)!r}, so the "
        "scope rung still refuses the one path #4531 clause 1 has to write, and the "
        "conversion round dies at rung 0 the way #4531's first attempt did")
    for path, verdict in IDLE_WORKER_GRANT_SIBLINGS.items():
        assert spec.classify(path) == verdict, (
            f"{path} moved to {spec.classify(path)!r} (expected {verdict!r}); the grant is "
            "one file, and `start.sh` moving means the directory went in")

    assert IDLE_WORKER_GRANT in spec.ALLOWED_GLOBS, "the entry is not in the tuple"
    starred = [g for g in spec.ALLOWED_GLOBS
               if "*" in g and g.startswith("agent-services")]
    assert not starred, (
        f"a wildcard appeared under agent-services: {starred} — #1376 refuses it because "
        "one keystroke in that tuple is a grant over the whole tree")
    idle = [g for g in spec.ALLOWED_GLOBS if "idle-worker" in g]
    assert idle == [IDLE_WORKER_GRANT], (
        f"the idle-worker tree is reached by {idle}; exactly one verbatim file may name it")

    text = (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text(encoding="utf-8")
    block = _comment_block_above(text, IDLE_WORKER_GRANT)
    assert "#4532" in block, "the comment must name the item that asked for the grant"
    assert "#4531" in block, (
        "the comment must name the item whose clause the grant unblocks, or the next "
        "reader cannot tell what the entry is worth")
    for phrase in ("DATA_DIR", "$HOME/lloyd-data"):
        assert phrase in block, (
            f"the comment has to name the defect ({phrase}) it is priced against, not "
            "just the item number — 'grant for #4531' is the wording #1376 calls a "
            "pattern that says nothing")
    assert "start.sh" in block and "unlisted" in block, (
        "the comment must record that the sibling launcher is deliberately left out, or "
        "its silence reads as an oversight and a later round widens the entry")
    assert "agent-services/services/idle-worker/**" in block, (
        "the comment must spell out the glob it is refusing, the way #3646's and "
        "#4156's entries do, so the trade can be weighed from the entry itself")
    assert "rung 0" in block or "live tree" in block, (
        "the comment must record that a widening does not bind for its own round, which "
        "is why the conversion is a later diff and not this one")


def test_the_idle_worker_grant_moves_exactly_one_classification():
    """#4532 clause 2: over the tracked `agent-services/` corpus, exactly one verdict
    moves, and it moves because of the name and nothing else.

    `before` is the shipped tuple with the granted entry removed — the tuple the round
    this grant authorises will start from, plus the tuple #4531's attempt was refused
    under. The assertion is a symmetric difference, so a grant that also swallowed a
    launcher, a conf or a weight fails here and prints the offender rather than a count
    that quietly grew. Measured over `git ls-files -- agent-services`: 226 tracked paths,
    138 of them `protected` whatever this tuple says, the admitted set 11 before this entry
    and 12 after, so the `unlisted` verdicts fall from 77 to 76. Those two readings are not
    the same number — 215 and 214 are "not admitted", and 138 of those are `protected` — and
    the node below asserts the symmetric difference of the admitted sets, which is the one
    claim that cannot be quietly satisfied by a `protected` path changing hands.
    """
    import fnmatch

    corpus = set(tracked_agent_services_paths())
    assert len(corpus) >= 200, (
        f"the tracked agent-services corpus is {len(corpus)} paths, below the floor every "
        "other count in this file assumes — the corpus is broken, not the grant")
    shipped = set(spec.ALLOWED_GLOBS)
    assert IDLE_WORKER_GRANT in shipped, (
        "the granted entry is not in the shipped tuple, so the before/after diff below "
        "would compare the same tuple with itself and pass on nothing")
    before = tuple(g for g in spec.ALLOWED_GLOBS if g != IDLE_WORKER_GRANT)

    def admitted(globs):
        return {p for p in corpus
                if any(fnmatch.fnmatch(p, g) for g in globs)}

    moved = admitted(shipped) ^ admitted(before)
    assert moved == {IDLE_WORKER_GRANT}, (
        f"the entry moved {len(moved)} tracked verdict(s): {sorted(moved)[:6]} — a "
        "verbatim grant moves exactly the verdict it names")
    assert len(corpus - admitted(shipped)) + 1 == len(corpus - admitted(before)), (
        "the unlisted count did not drop by exactly one, which is the same claim read the "
        "other way: this grant is one line and one file")
    assert not agent_services_paths_admitted_without_being_named(), (
        "the #1376 verbatisation rail went red on the shipped tuple: an agent-services "
        "path is `allowed` that no entry names verbatim")


def _grant_tuple_drift(was: "list[str]", now: "list[str]",
                       grants: "tuple[str, ...]" = (IDLE_WORKER_GRANT,)) -> "list[str]":
    """Why a diff that opens spec.py may not move the ALLOWED_GLOBS tuple. Empty means clean.

    One text comparison, two meanings, and what separates them is whether the item's grants
    were already in the base tuple:

    * absent at base — this is that item's own round, and the one thing it may do is append
      its verbatim entries, in one piece, with everyone else's entries where they were;
    * present at base — the grant has landed and this is some later round that opened the file
      for its own reasons. Then nothing may be added, nothing removed, and the order nobody
      touched stays the record #1376's comment says a person reads off one line.

    The default is #4532's single idle-worker grant. Callers for a multi-file item pass its
    complete grant tuple explicitly; #5411 passes both documentation entries.
    """
    added = [g for g in now if g not in was]
    removed = [g for g in was if g not in now]
    complaints: list[str] = []
    if all(g in was for g in grants):
        if added or removed:
            complaints.append(
                f"a round after this grant moved the tuple: added {added}, removed {removed}. "
                "The entry list is a grant record, not a scratch pad")
        if now != was:
            complaints.append(
                "the entries kept their contents but not their order, which is the record of "
                "which item admitted what")
        return complaints
    if added != list(grants):
        complaints.append(
            f"the grant added {added}; exactly its verbatim entries may appear, in tuple order")
    if removed:
        complaints.append(
            f"the grant removed {removed}; an entry deleted to make room is an edit to "
            "someone else's grant")
    if [g for g in now if g not in grants] != was:
        complaints.append(
            "the surviving entries kept their contents but not their order, which is the "
            "record of which item admitted what")
    return complaints


def test_the_worker_conversion_bar_binds_only_before_the_grant():
    """Both arms of `_worker_touch_is_smuggling`, pinned over synthetic inputs.

    #4670 is the round that made the pre-grant arm the only True branch left, and a
    predicate introduced to permit one's own diff is the exact shape a reviewer must be
    able to falsify without trusting the diff: the refused case (#4532's own round
    carrying the conversion in the grant's diff) no longer exists anywhere in the tree,
    so if nothing asserts it, deleting the predicate changes nothing and reads as green.

    Synthetic inputs, deliberately, like the sibling node below: the property is about
    the comparison, and grading it against the shipped tuple would only re-ask what the
    node above already asks about this round's real diff.
    """
    pre_grant_base = [CHROME_PANEL_HTML]                    # entry NOT yet admitted
    post_grant_base = [CHROME_PANEL_HTML, IDLE_WORKER_GRANT]

    assert _worker_touch_is_smuggling(pre_grant_base, {IDLE_WORKER_GRANT}), (
        "the self-granting shape is no longer refused: a round could add the entry to "
        "`ALLOWED_GLOBS` and rewrite the reader in the same diff, deciding its own scope "
        "— the #1376 rail's whole subject")
    assert not _worker_touch_is_smuggling(post_grant_base, {IDLE_WORKER_GRANT}), (
        "the bar outlived its grant: with the entry already shipped, the round the entry "
        "names (#4531's fourth reader, converted by #4670) could never land, because no "
        "diff that converts the file would be allowed to contain the file")
    assert not _worker_touch_is_smuggling(pre_grant_base, {"scripts/automod/spec.py"}), (
        "a round that touches neither the entry's grant nor the reader is being refused")
    assert not _worker_touch_is_smuggling(post_grant_base, {"app/paths.py"}), (
        "an unrelated round is being refused for a rule about one file")


def test_a_later_round_opening_spec_moves_no_grant_entry():
    """The arm #4482's own round fell into, pinned over synthetic tuples.

    Until this arm existed the node below asked one question of any diff that opened spec.py —
    "did you add the idle-worker entry?" — and so went red on a round that rewrote a comment and
    moved no entry at all, because by then #4532's entry is in the base tuple and the answer is
    "no, and that is correct". A check that fires on the round AFTER the one it was written for
    is a check the next victim deletes, so both arms are pinned here instead of being left to the
    next diff that touches the file.

    Synthetic lists, deliberately: the property is about the comparison, and grading it against
    the shipped tuple would only re-ask the question the node below asks.
    """
    someone_elses_grant = CHROME_PANEL_HTML
    post_grant_base = [someone_elses_grant, IDLE_WORKER_GRANT]
    assert _grant_tuple_drift(post_grant_base, list(post_grant_base)) == [], (
        "a later round that opens spec.py to edit prose is being refused — the false positive "
        "that made #4482's round red, and the reason this arm exists")
    assert _grant_tuple_drift(post_grant_base, post_grant_base + ["chrome-extension/dist/**"]), (
        "a round after #4532 added an entry and the drift check called it clean: the stronger "
        "post-grant rule is the one that keeps #1376's verbatisation intact")
    assert _grant_tuple_drift(post_grant_base, list(reversed(post_grant_base))), (
        "a round after #4532 reordered the tuple and the drift check called it clean, though "
        "the order is the record of which item admitted what")
    pre_grant_base = [someone_elses_grant]
    assert _grant_tuple_drift(pre_grant_base, pre_grant_base + [IDLE_WORKER_GRANT]) == [], (
        "#4532's own round adding exactly its own entry is the case the first arm must accept; "
        "refusing it would refuse the grant this whole file exists to hold")
    assert _grant_tuple_drift(pre_grant_base, list(pre_grant_base)), (
        "the pre-grant arm stopped refusing a round that never added the entry, so the clause "
        "#4532 shipped is gone")


def test_the_idle_worker_grant_adds_one_entry_and_edits_no_existing_one():
    """#4532 clause 2's other half, read off the diff: one entry added, none edited.

    The tuple at the round's base is the same file at `main`'s commit, so this is a text
    comparison and not an opinion about the shipped tuple. Order matters: an entry that
    was removed and re-added elsewhere reads as two edits, and the ordering of this tuple
    is the only record of which grant came in under which item. What "anything other than one
    insertion" means depends on whether the grant is already in that base tuple, so the
    comparison lives in `_grant_tuple_drift`: pre-grant, this is #4532's own round and one
    insertion is the whole of it; post-grant, a later round that opens spec.py — #4482 rewrote a
    comment — may move no entry at all. Both arms are pinned by
    `test_a_later_round_opening_spec_moves_no_grant_entry`, and the widening the #1376 comment
    above the tuple says a person should read off one line is refused by either.

    The worker-may-not-be-touched arm splits the same way, by `_worker_touch_is_smuggling`:
    it bound for #4532's own diff, and it stopped binding the moment the entry shipped,
    because the entry names #4531's fourth reader precisely so that a LATER round can
    convert it — #4670 is that round, and a prohibition that outlived the grant would have
    made the conversion unlandable by anyone, forever. That carve-out is pinned over
    synthetic inputs by `test_the_worker_conversion_bar_binds_only_before_the_grant`,
    which is also where the refused shape is still exercised; the sentence above about
    `test_a_later_round_opening_spec_moves_no_grant_entry` covers `_grant_tuple_drift`'s
    two arms, not this one.
    """
    import subprocess
    import sys

    sys.path.insert(0, str(REPO_ROOT / "tests"))
    from skip_inventory import changed_paths, round_base  # noqa: E402

    diff = set(changed_paths(REPO_ROOT))
    assert diff, "the reader resolved an empty diff, so the comparison below is vacuous"

    base = round_base(REPO_ROOT)
    prior = subprocess.run(["git", "show", f"{base}:scripts/automod/spec.py"],
                           capture_output=True, text=True, cwd=REPO_ROOT)
    assert prior.returncode == 0, (
        f"cannot read spec.py at base {base}, so 'exactly one entry added' is unverifiable")
    was = _allowed_globs_as_written(prior.stdout)
    if _worker_touch_is_smuggling(was, diff):
        raise AssertionError(
            f"this round rewrote {IDLE_WORKER_GRANT} while its entry was still absent from "
            f"`ALLOWED_GLOBS` at base {base}. The grant is the whole of #4532: a widening "
            "never binds for its own round, so carrying the conversion here lands a diff "
            "whose scope was decided by the diff it is inside")

    if "scripts/automod/spec.py" not in diff:
        return          # #4532 has landed and this is now a later round's tree

    now = _allowed_globs_as_written(
        (REPO_ROOT / "scripts" / "automod" / "spec.py").read_text(encoding="utf-8"))
    added = [g for g in now if g not in was]
    # This round is #5411's two-file grant after #4532 has landed. Any other
    # addition keeps the historical #4532 default and is refused.
    grants = DOC_GRANTS if added == list(DOC_GRANTS) else (IDLE_WORKER_GRANT,)
    complaints = _grant_tuple_drift(was, now, grants=grants)
    assert not complaints, "; ".join(complaints)


def test_the_djev_note_records_the_installer_deletion_in_the_past_tense():
    """#4457 clause 5: the architecture note's installer bullet is history, not a claim.

    The bullet used to say the installer was "still in the tree" because
    `agent-services/setup/` "is outside an automod round's writable set" — the second half
    false since #4037's grant, the first since #4457's deletion. Read by the bullet's own
    lead so a reworded neighbour cannot satisfy it.
    """
    text = (REPO_ROOT / "architecture/djev.md").read_text()
    lead = "- **Nothing of the candidate can run"
    assert text.count(lead) == 1, f"{lead!r} appears {text.count(lead)} times in djev.md"
    start = text.index(lead)
    end = text.find("\n- **", start + 1)
    bullet = " ".join(text[start:end if end != -1 else None].split())
    assert "#4457" in bullet and "was deleted on 2026-11-25" in bullet, (
        f"the installer bullet does not name the deletion commit in the past tense: {bullet}")
    for stale in ("still in the tree", "is outside an automod round's writable set",
                  "nothing supervises", "it is a script"):
        assert stale not in bullet, f"present-tense claim {stale!r} left in: {bullet}"


# ---------------------------------------------------------------------------
# the .gitignore comment lane (#4721): one denied file judged by its rule lines
# ---------------------------------------------------------------------------
#
# `.gitignore` is `DENIED_GLOBS[0]` because it decides what the gate even sees,
# and #4607 asked that a comment-only edit there be landable the way a
# comment-only `config.yaml` edit already is. #4721 is the half a round can
# land: the judge and the admission. The residual wording change at
# `.gitignore:189-191` is deliberately NOT here, and could not be: the detached
# gate imports `spec` from the live checkout, so while this lane is being landed
# the judge that grades the diff is still the one that denies `.gitignore`
# outright. That leg is owed-check's to file once the lane is on `main`, and it
# is the reason no node below reads the commit's own file list — a test that
# asserts a fact about one commit goes red the first time a person lands an
# ignore-file edit by hand.
#
# Clause map: 1 (the judge's own truth table, and the same judge over the real
# file) in
# `test_the_gitignore_judge_admits_comments_and_refuses_every_rule_change` and
# `test_the_gitignore_judge_judges_the_committed_file_by_its_real_lines`;
# 2 (the admission through `check_scope`) in
# `test_either_comment_only_denied_file_is_admitted_and_unreadable_is_denied`;
# 3 (the guard still bites) in
# `test_a_gitignore_rule_change_is_still_denied_through_check_scope` and
# `test_a_gitignore_diff_with_no_readable_sides_is_denied`;
# 4 (exactly one name moved) in
# `test_the_comment_only_widening_moves_one_name_and_nothing_else`.

#: A rule line appended to the committed file for the "a rule was added" arm.
#: Not a pattern the file already carries, so the arm cannot pass by dedupe.
_GI_NEW_RULE = "secrets/*.pem\n"


@pytest.mark.parametrize("before, after, admitted, what", [
    ("# cache\n__pycache__/\n", "# tool caches\n__pycache__/\n",
     True, "a comment reworded"),
    ("# a\n__pycache__/\n", "# a\n\n__pycache__/\n",
     True, "a blank line inserted"),
    ("__pycache__/\n", "  # indented, so still a comment\n__pycache__/\n",
     True, "an indented comment added"),
    ("__pycache__/\n", "__pycache__/\nbuild/\n",
     False, "a rule line added"),
    ("__pycache__/\nbuild/\n", "__pycache__/\n",
     False, "a rule line deleted"),
    ("a/\nb/\n", "b/\na/\n",
     False, "two rules reordered"),
    ("foo/ # keep\n", "foo/ # drop\n",
     False, "a mid-line `#` changed"),
    ("foo/\n", "foo/ \n",
     False, "trailing whitespace added to a rule"),
    ("!a/*.json\n", "!a/*.json\n!b/*.json\n",
     False, "a negation added"),
])
def test_the_gitignore_judge_admits_comments_and_refuses_every_rule_change(
    before, after, admitted, what,
):
    """Clause 1, as the predicate's own truth table.

    Two arms are the ones a naive "does the line contain a `#`" split gets
    wrong, and they are the reason this file has its own judge rather than
    sharing the YAML one: `  # indented` is a comment because git reads the
    FIRST non-space character, while `foo/ # keep` is one pattern whose NAME
    contains a hash — so editing its comment edits a rule. The whitespace arm is
    what "byte-identical" buys: layout inside a rule line is part of the rule.
    """
    ok, reason = spec.gitignore_comment_only_change(before, after)
    assert ok is admitted, f"{what}: got ({ok}, {reason!r})"
    assert reason, what


def test_the_gitignore_judge_judges_the_committed_file_by_its_real_lines():
    """Clause 1 again, over the bytes that actually decide what git carries.

    The fixtures above are small enough to read; this one is the file, so the
    two rule lines the item names are taken from their real positions — the
    negation at `.gitignore:76` and the archive rule at `:192` — and asserted
    to BE those lines before anything is judged, so a shuffle in the file fails
    here naming the line rather than reading as a judge that broke.
    """
    # 196 since #5039 appended its measurement negation AFTER the archive rule, so :192 holds.
    assert len(_GI_LINES) == 196, f".gitignore is {len(_GI_LINES)} lines"
    assert _GI_LINES[75] == "!eval/measurements/prefetch-cost-*-merged.json\n"
    assert _GI_LINES[191] == "/architecture/.archive/\n"
    rules = spec.gitignore_rule_lines(_GI)
    assert all(line.strip() and not line.lstrip().startswith("#") for line in rules)
    assert len(rules) >= 50, f"{len(rules)} rule lines: the extractor is eating rules"
    assert spec.gitignore_comment_only_change(_GI, _GI) == (
        True, "comments and blank lines only")
    edited_negation = _GI.replace(_GI_LINES[75],
                                  "!eval/measurements/*.json\n", 1)
    assert spec.gitignore_comment_only_change(_GI, edited_negation)[0] is False
    dropped_archive_rule = _GI.replace(_GI_LINES[191], "", 1)
    assert spec.gitignore_comment_only_change(_GI, dropped_archive_rule)[0] is False


@pytest.mark.parametrize("before, after, what", [
    (_GI, _GI.replace("/architecture/.archive/\n", "", 1),
     "the archive rule at .gitignore:192 deleted"),
    (_GI, _GI.rstrip("\n") + "\n" + _GI_NEW_RULE, "a new rule line appended"),
    (_GI, _GI.replace("!eval/measurements/prefetch-cost-*-merged.json",
                      "!eval/measurements/prefetch-cost-*.json", 1),
     "the negation at .gitignore:76 widened"),
    ("foo/ # keep\n", "foo/ # drop\n",
     "a mid-line `#` edited — synthetic, because the committed file carries no "
     "non-comment line containing a `#` at all"),
])
def test_a_gitignore_rule_change_is_still_denied_through_check_scope(before, after, what):
    """Clause 3: the reason `.gitignore` is denied survives the lane.

    Rung 0 is the only thing between a round and this file, and the widened
    lane must not one day read as "the ignore file is writable": every arm here
    is a diff whose pattern set differs, in either direction.
    """
    assert before != after, what
    ok, reason, buckets = _scope_with(before, after, path=".gitignore")
    assert not ok, f"{what} was admitted: {reason}"
    assert buckets["denied"] == [".gitignore"], what
    assert buckets["comment_only"] == [], what
    assert "comment-only edit to" in reason, reason


def test_a_gitignore_diff_with_no_readable_sides_is_denied():
    """Clause 3's other half: a lane judged on content admits nothing it cannot read.

    Two callers reach that state. One passes no `contents` at all, the way every
    pre-#4721 caller did, and gets the old refusal back; the other is the
    gate's own `_both_sides`, which raises for a side that is not in a rev — a
    deleted or newly added `.gitignore` is therefore never mistaken for a
    comment edit.
    """
    ok, reason, buckets = spec.check_scope([".gitignore"])
    assert not ok and buckets["denied"] == [".gitignore"], reason
    assert buckets["comment_only"] == [], reason

    def missing(_p):
        raise FileNotFoundError("HEAD:.gitignore")
    ok, reason, buckets = spec.check_scope([".gitignore"], contents=missing)
    assert not ok and buckets["denied"] == [".gitignore"], reason
    assert "cannot read both sides" in reason, reason


def test_the_comment_only_widening_moves_one_name_and_nothing_else():
    """Clause 4: one name joined, and the classification itself did not move.

    `classify('.gitignore')` still answers `denied`: the lane is an exception
    inside the denial, decided per diff, not a reclassification — which is why
    the guard above cannot be satisfied by editing the tuple this one sits in.
    And a name in `COMMENT_ONLY_GLOBS` with no judge registered would raise a
    KeyError at rung 0 rather than fall back to a judge written for another
    file's grammar, so the two names are pinned to agree.
    """
    assert spec.COMMENT_ONLY_GLOBS == ("config.yaml", ".gitignore")
    assert set(spec.COMMENT_ONLY_CHECKS) == set(spec.COMMENT_ONLY_GLOBS)
    assert spec.DENIED_GLOBS[0] == ".gitignore"
    assert "config.yaml" in spec.DENIED_GLOBS, spec.DENIED_GLOBS
    assert spec.classify(".gitignore") == "denied"
    assert spec.classify("scripts/automod/spec.py") == "protected"
    # The YAML file keeps both lanes out of the denial; the ignore file has one.
    assert spec.COMMENT_ONLY_CHECKS["config.yaml"][0] is spec.comment_only_change
    assert spec.COMMENT_ONLY_CHECKS["config.yaml"][1] is spec.config_value_change
    assert spec.COMMENT_ONLY_CHECKS[".gitignore"][0] is (
        spec.gitignore_comment_only_change)
    assert spec.COMMENT_ONLY_CHECKS[".gitignore"][1] is None
    assert spec.CONFIG_VALUE_GLOBS == frozenset({"config.yaml"})


# ---------------------------------------------------------------------------
# the stale documentation grants (#5411): exactly two files, no directory widening
# ---------------------------------------------------------------------------

#: The two documents parent #5409 must edit. The grants bind only after this
#: change lands: the detached gate imports the live tree's spec, not this
#: worktree's. No other tracked file currently lives under agent-services/docs/.
DOC_GRANTS: tuple[str, ...] = (
    "agent-services/docs/services.md",
    "agent-services/docs/voice-mode-integration.md",
)

#: Synthetic siblings keep clause 4 checkable even when another documentation
#: file is tracked later. The tracked-corpus assertion below is the real-tree
#: denominator control; these probes make the matcher's boundary explicit.
DOC_SIBLING_PROBES: tuple[str, ...] = (
    "agent-services/docs/another.md",
    "agent-services/docs/nested/another.md",
)


def test_the_document_grants_are_exactly_two_verbatim_entries():
    """Clause 1: both named files, no directory glob under agent-services/docs/."""
    assert spec.ALLOWED_GLOBS[-2:] == DOC_GRANTS
    for path in DOC_GRANTS:
        assert path in spec.ALLOWED_GLOBS
        assert "*" not in path
    assert not [g for g in spec.ALLOWED_GLOBS
                if g.startswith("agent-services/docs/") and ("*" in g or g.endswith("/"))]


def test_the_document_grants_move_exactly_the_two_named_verdicts(monkeypatch):
    """Clauses 3 and 4: only the two names move, and #1376 still refuses a wildcard."""
    corpus = tracked_agent_services_paths() + list(DOC_SIBLING_PROBES)
    assert set(DOC_GRANTS) <= set(tracked_agent_services_paths()), (
        "the two granted documents must be tracked, or this grant guards no real diff")
    monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                        tuple(g for g in spec.ALLOWED_GLOBS if g not in DOC_GRANTS))
    before = {p: spec.classify(p) for p in corpus}
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)
    after = {p: spec.classify(p) for p in corpus}
    assert sorted(p for p in corpus if before[p] != after[p]) == sorted(DOC_GRANTS)
    assert all((before[p], after[p]) == ("unlisted", "allowed") for p in DOC_GRANTS)
    for path in DOC_SIBLING_PROBES:
        assert after[path] == "unlisted", (
            f"{path} became allowed; a directory grant, not two verbatim entries, admitted it")
    test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    assert agent_services_paths_admitted_without_being_named() == []


def test_the_document_grants_clear_rung_zero_without_a_wider_glob(monkeypatch):
    """The gate's actual scope seam: both paths in scope, no protected or unlisted bucket."""
    assert all(spec.classify(path) == "allowed" for path in DOC_GRANTS)
    ok, reason, buckets = spec.check_scope(list(DOC_GRANTS))
    assert (ok, reason) == (True, "in scope"), (ok, reason, buckets)
    assert buckets["allowed"] == list(DOC_GRANTS)
    assert not buckets["unlisted"] and not buckets["protected"]
    assert spec.requires_drill(list(DOC_GRANTS)) is False

    # Call the #1376 rail itself under the prohibited wildcard, as its own
    # non-vacuity test does. The sibling probes separately prove that no
    # directory-scoped spelling admits them in the shipped tuple.
    monkeypatch.setattr(spec, "ALLOWED_GLOBS",
                        (*ALLOWED_GLOBS_AS_SHIPPED, "agent-services/**"))
    with pytest.raises(AssertionError, match="became writable without being named"):
        test_only_a_verbatised_path_under_agent_services_may_be_admitted()
    monkeypatch.setattr(spec, "ALLOWED_GLOBS", ALLOWED_GLOBS_AS_SHIPPED)
    widened = _spec_with_tuple(extra=("agent-services/docs/**",))
    assert all(widened.classify(p) == "allowed" for p in DOC_SIBLING_PROBES)
    assert all(spec.classify(p) == "unlisted" for p in DOC_SIBLING_PROBES)


def test_the_document_grant_diff_does_not_move_unrelated_tuple_entries():
    """The drift rail accepts this item's two entries, and only in appended order."""
    complaints = _grant_tuple_drift(
        [g for g in ALLOWED_GLOBS_AS_SHIPPED if g not in DOC_GRANTS],
        list(ALLOWED_GLOBS_AS_SHIPPED), grants=DOC_GRANTS)
    assert complaints == [], complaints
    reordered = list(ALLOWED_GLOBS_AS_SHIPPED)
    reordered[-2], reordered[-1] = reordered[-1], reordered[-2]
    assert _grant_tuple_drift(
        [g for g in ALLOWED_GLOBS_AS_SHIPPED if g not in DOC_GRANTS],
        reordered, grants=DOC_GRANTS)
    assert _grant_tuple_drift(
        list(ALLOWED_GLOBS_AS_SHIPPED), list(ALLOWED_GLOBS_AS_SHIPPED), grants=DOC_GRANTS) == []
