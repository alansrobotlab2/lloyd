"""Tests for `scripts/autonomy/validate_tasks.py`, the autonomy-task linter.

The linter is a CLI and nothing imports it: ripgrep over the checkout finds
`validate_tasks` only in prose (SETUP.md, architecture/autonomy*.md), no
`.github/workflows/`, no other test. So every test here runs the script as a
subprocess — the exit code is part of the contract (0 clean, 1 unparseable, 2
structural problems under `--strict`) and cannot be pinned from inside the
process.

What #811 added is the class these tests exist for: a field's value must
*resolve*, not merely be present. Three values pass the old linter and fail at
dispatch — a `depends_on` whose upstream is parked, a `model:` no engine serves,
and a `skill_name` with no SKILL.md behind it.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "autonomy" / "validate_tasks.py"

# Two keys, one of which declares an alias that is not its own key — so a test
# can tell "keys are accepted" apart from "aliases are accepted" apart from
# "anything goes". Mirrors the real config.yaml, which has only primary and
# secondary and is what `model: eco` fails against.
CONFIG = """models:
  primary:
    alias: primary
  secondary:
    alias: fast
"""


class Linter:
    """A fixture dir set with a task file per `add()` call."""

    def __init__(self, tmp_path: Path, *, config: str | None = CONFIG):
        self.autonomy_dir = tmp_path / "autonomy"
        self.autonomy_dir.mkdir()
        self.skills_dir = tmp_path / "skills"
        (self.skills_dir / "heartbeat").mkdir(parents=True)
        (self.skills_dir / "heartbeat" / "SKILL.md").write_text("# heartbeat\n")
        self.config_path = tmp_path / "config.yaml"
        self.config_path.write_text(config if config is not None else "models: {}\n")

    def add(self, filename: str, **fields) -> None:
        body = "\n".join(f"{k}: {v}" for k, v in fields.items())
        (self.autonomy_dir / filename).write_text(f"---\n{body}\n---\n\nbody\n")

    def run(self, *args: str) -> tuple[int, str]:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT),
             "--autonomy-dir", str(self.autonomy_dir),
             "--skills-dir", str(self.skills_dir),
             "--config", str(self.config_path), *args],
            capture_output=True, text=True, timeout=60,
        )
        return proc.returncode, proc.stdout + proc.stderr


# ── Clause 1/2: a depends_on whose upstream parses but is parked ─────────────

@pytest.mark.parametrize("upstream_status", ["paused", "draft", "failed", "done"])
def test_a_dependency_on_a_parked_upstream_names_file_upstream_and_status(tmp_path, upstream_status):
    """`2-y.md: depends_on 1 but #1 is status=paused` — all three facts in one line.

    #870 made dispatch *see* a paused upstream, so the linter is the only layer
    that says a chain is wired to something that will never run.
    """
    lint = Linter(tmp_path)
    lint.add("1-x.md", id=1, name="x", status=upstream_status, frequency="daily",
             skill_name="heartbeat")
    lint.add("2-y.md", id=2, name="y", status="up_next", frequency="daily",
             depends_on=1, skill_name="heartbeat")

    code, out = lint.run()

    assert code == 0, "a structural warning is only a failure under --strict"
    assert f"2-y.md: depends_on 1 but #1 is status={upstream_status}" in out


def test_a_parked_upstream_fails_the_strict_rung(tmp_path):
    """The premise's own check: paused upstream, strict, must not exit clean."""
    lint = Linter(tmp_path)
    lint.add("1-x.md", id=1, name="x", status="paused", frequency="daily",
             skill_name="heartbeat")
    lint.add("2-y.md", id=2, name="y", status="up_next", frequency="daily",
             depends_on=1, skill_name="heartbeat")

    assert lint.run("--strict")[0] == 2


@pytest.mark.parametrize("upstream_status", ["up_next", "in_progress"])
def test_a_healthy_chain_exits_clean_with_no_dependency_warning(tmp_path, upstream_status):
    """The check must not fire on a chain that can run, or it is just noise.

    The producer declares an `output_artifact` because #4564 clause 1 makes a live producer
    that declares none a warning, and this node's subject is a chain that is healthy in every
    class: it asserts `"structural warning" not in strict_out`, which held over this fixture
    until the day the linter grew a rule about the very field this file lacks. Leaving the
    declaration out would not have pinned a healthy chain, it would have pinned a chain that
    is healthy for one class and warned for another — and the assertion it failed on is the
    whole of what the node is for (`"depends_on" not in plain_out`: the parked-upstream
    warning stays silent when the upstream runs).
    """
    lint = Linter(tmp_path)
    lint.add("1-x.md", id=1, name="x", status=upstream_status, frequency="daily",
             skill_name="heartbeat",
             output_artifact="/tmp/x-{date}.md")
    lint.add("2-y.md", id=2, name="y", status="up_next", frequency="daily",
             depends_on=1, skill_name="heartbeat")

    plain_code, plain_out = lint.run()
    strict_code, strict_out = lint.run("--strict")

    assert "depends_on" not in plain_out
    assert plain_code == 0
    assert strict_code == 0, strict_out
    assert "structural warning" not in strict_out


def test_an_upstream_with_no_status_at_all_is_parked(tmp_path):
    """A missing status is not `up_next`: `_is_task_due` reports 'no status' and skips."""
    lint = Linter(tmp_path)
    lint.add("1-x.md", id=1, name="x", frequency="daily", skill_name="heartbeat")
    lint.add("2-y.md", id=2, name="y", status="up_next", frequency="daily",
             depends_on=1, skill_name="heartbeat")

    assert "2-y.md: depends_on 1 but #1 is status=unset" in lint.run()[1]


# ── Clause 3: the pre-existing not-found warning stays its own class ─────────

def test_an_absent_upstream_keeps_the_not_found_warning(tmp_path):
    """An id with no file stays a *membership* warning, worded as it always was."""
    lint = Linter(tmp_path)
    lint.add("4-w.md", id=4, name="w", status="up_next", frequency="daily",
             depends_on=99, skill_name="heartbeat")

    out = lint.run()[1]

    assert "4-w.md: depends_on '99' not found among parseable tasks" in out
    assert "is status=" not in out, "the two classes must not share wording"


def test_an_absent_upstream_and_a_parked_one_are_reported_separately(tmp_path):
    """One dir, both defects: two lines, each naming its own cause."""
    lint = Linter(tmp_path)
    lint.add("1-x.md", id=1, name="x", status="paused", frequency="daily",
             skill_name="heartbeat")
    lint.add("2-y.md", id=2, name="y", status="up_next", frequency="daily",
             depends_on=1, skill_name="heartbeat")
    lint.add("4-w.md", id=4, name="w", status="up_next", frequency="daily",
             depends_on=99, skill_name="heartbeat")

    out = lint.run()[1]

    assert "2-y.md: depends_on 1 but #1 is status=paused" in out
    assert "4-w.md: depends_on '99' not found among parseable tasks" in out
    assert "2 structural warning" in out


# ── Clause 4: model: against the models: keys and aliases ───────────────────

def test_an_unknown_model_names_the_file_and_the_value(tmp_path):
    """`model: eco` reaches the primary's endpoint under a name it does not serve."""
    lint = Linter(tmp_path)
    lint.add("85-e.md", id=85, name="e", status="draft", frequency="daily",
             skill_name="heartbeat", model="eco")

    code, out = lint.run()

    assert code == 0
    assert "85-e.md: model 'eco' is not a models: key or alias" in out
    assert "primary, secondary" in out, "the line has to say what IS valid"
    assert lint.run("--strict")[0] == 2


@pytest.mark.parametrize("model", ["primary", "secondary", "fast"])
def test_a_declared_key_or_alias_is_accepted(tmp_path, model):
    """`_get_model_env` matches a key then any alias; both must pass the linter.

    The config spells both slot switches ON. `CONFIG` alone carries no
    `secondary_enabled` key, and `app.llm_slots.is_enabled` answers False for a flag
    that is absent — the same rule that makes a missing flag a real retirement on the
    box — so under the bare fixture the #2632 arm would report `model: secondary` as a
    switched-off slot and this node would fail for a slot verdict it never set out to
    make. Its property is name acceptance, and a slot that is booted is the config
    where name acceptance is the only question left.
    """
    lint = Linter(tmp_path, config=_slot_config(True, True))
    lint.add("7-m.md", id=7, name="m", status="up_next", frequency="daily",
             skill_name="heartbeat", model=model)

    code, out = lint.run("--strict")

    assert "is not a models: key or alias" not in out
    assert "unchecked" not in out
    assert code == 0, out


def test_an_unreadable_config_warns_instead_of_passing(tmp_path):
    """No models: mapping means no verdict — which must never print as a clean pass."""
    lint = Linter(tmp_path, config="worker:\n  enabled: true\n")
    lint.add("7-m.md", id=7, name="m", status="up_next", frequency="daily",
             skill_name="heartbeat", model="eco")

    code, out = lint.run()

    assert "model 'eco' unchecked" in out
    assert lint.run("--strict")[0] == 2, "an unchecked value is not a passing value"


# ── Clause 5: skill_name / skill_path must resolve to a SKILL.md ─────────────

def test_an_unresolvable_skill_name_names_the_file_and_the_skill(tmp_path):
    """Dispatch fails this with 'Skill not found'; the linter sees it first."""
    lint = Linter(tmp_path)
    lint.add("9-s.md", id=9, name="s", status="up_next", frequency="daily",
             skill_name="totally-not-a-real-skill")

    code, out = lint.run()

    assert code == 0
    assert "9-s.md: skill_name 'totally-not-a-real-skill' resolves to no SKILL.md" in out
    assert str(lint.skills_dir) in out, "the line names the dir it looked in"


def test_a_skill_name_resolving_in_the_pointed_dir_is_accepted(tmp_path):
    """--skills-dir is what makes the check hermetic; a slug in it is clean."""
    lint = Linter(tmp_path)
    (lint.skills_dir / "nightly-thing").mkdir()
    (lint.skills_dir / "nightly-thing" / "SKILL.md").write_text("# nightly\n")
    lint.add("9-s.md", id=9, name="s", status="up_next", frequency="daily",
             skill_name="nightly-thing")

    code, out = lint.run("--strict")

    assert "resolves to no SKILL.md" not in out
    assert code == 0, out


def test_a_path_valued_skill_reference_must_be_a_file_that_exists(tmp_path):
    """`_load_skill_content` takes a path branch and never falls back to a slug."""
    lint = Linter(tmp_path)
    lint.add("9-s.md", id=9, name="s", status="up_next", frequency="daily",
             skill_name="~/nowhere/secondary_routing_eval.py")

    assert "9-s.md: skill_name '~/nowhere/secondary_routing_eval.py' " \
           "is not a file that exists" in lint.run()[1]


def test_an_unresolvable_skill_path_warns_too(tmp_path):
    """skill_path is the other key that carries a skill reference (#827's shape)."""
    lint = Linter(tmp_path)
    lint.add("9-s.md", id=9, name="s", status="up_next", frequency="daily",
             skill_path="gone-skill")

    assert "9-s.md: skill_path 'gone-skill' resolves to no SKILL.md" in lint.run()[1]


def test_the_no_skill_present_warning_is_unchanged(tmp_path):
    """The presence warning #811 must not disturb: same text, still fires alone."""
    lint = Linter(tmp_path)
    lint.add("9-s.md", id=9, name="s", status="up_next", frequency="daily")

    code, out = lint.run()

    assert "9-s.md: runnable but has no skill_name/skill_path" in out
    assert "resolves to no SKILL.md" not in out, "nothing names a skill to resolve"
    assert "1 structural warning" in out
    assert code == 0


# ── The seam: the linter must agree with what dispatch actually accepts ───────
#
# The linter runs in a shell; the thing it is predicting is `autonomy` deciding
# whether a task can run. A test that only exercises the linter against itself
# would pin a rule that quietly drifts from the loader — so these call the real
# dispatch functions over the same fixture and assert the two verdicts coincide.

# Each entry carries an `env:` block, because `_get_model_env` returns the env
# dict and an env-less entry would be indistinguishable from an unmatched one.
SEAM_CONFIG = """models:
  primary:
    alias: primary
    env:
      ANTHROPIC_BASE_URL: http://127.0.0.1:8096
  secondary:
    alias: fast
    env:
      ANTHROPIC_BASE_URL: http://127.0.0.1:8091
"""


@pytest.mark.parametrize("model", ["primary", "secondary", "fast", "eco"])
def test_the_model_check_accepts_exactly_what_the_dispatch_loader_resolves(
        tmp_path, monkeypatch, model):
    """`_get_model_env(name)` finds an env iff the linter's accepted set has `name`.

    That function answers an unmatched name with `{}` and no raise — which is how
    `model: eco` reached the primary's endpoint under a name it does not serve.
    If its matching rule ever moves, this is what says the linter moved with it.
    """
    from app import autonomy
    from scripts.autonomy import validate_tasks as vt

    (tmp_path / "config.yaml").write_text(SEAM_CONFIG)
    monkeypatch.setattr(autonomy, "LLOYD_HOME", tmp_path)

    assert bool(autonomy._get_model_env(model)) is (model in vt.model_names(tmp_path / "config.yaml"))


def test_the_skill_check_resolves_exactly_what_the_dispatch_loader_loads(
        tmp_path, monkeypatch):
    """`skill_resolves` is True iff `_load_skill_content` returns content.

    Covers both branches of the loader: the path branch (`/` or `.md`), which
    never falls back to a slug, and the slug branch against a skills root.
    """
    from app import autonomy
    from scripts.autonomy import validate_tasks as vt

    vault = tmp_path / "obsidian"
    slug_dir = vault / "skills" / "nightly-seam"
    slug_dir.mkdir(parents=True)
    (slug_dir / "SKILL.md").write_text("# nightly seam\n")
    real_path = tmp_path / "eval" / "secondary_routing_eval.py"
    real_path.parent.mkdir()
    real_path.write_text("print('here')\n")

    # Since #3403 the loader's skills root is `app.data_root.vault_root() / "skills"`, and
    # that function reads `LLOYD_VAULT_ROOT` on every call. Setting the override is now the
    # way to hand it a fixture root — and it is the honest one: the same name a bench trial
    # sets to stay off the live vault is the name this proves the dispatch loader honours,
    # which patching `Path.home()` here would have sidestepped.
    monkeypatch.setenv("LLOYD_VAULT_ROOT", str(vault))

    cases = {
        "nightly-seam": True,                      # slug that exists in the skills root
        "no-such-slug-xyz": False,                 # slug branch miss
        str(real_path): True,                      # path branch hit
        str(tmp_path / "gone.py"): False,          # path branch miss
    }
    skills_root = vault / "skills"
    for value, expected in cases.items():
        assert (autonomy._load_skill_content(value) is not None) is expected, value
        assert vt.skill_resolves(value, [skills_root]) is expected, value


# ── #1577: a `requires_slot:` naming a slot the box has switched off ──────────
#
# `requires_slot` names a supervisord program, and two of them are optional with a
# switch in config.yaml. `secondary_enabled: false` has been in force since
# 2026-09-20 (`551e9044`, "Retire the secondary slot and put DiffusionGemma (djev)
# on GPU 2"), yet #85 kept declaring `requires_slot: agent-llm-secondary` for a
# week and this linter printed a clean pass, because name resolution cannot see a
# flag: `secondary` is still a key of `models:`, so both `model: primary` and
# `model: secondary` resolve however the flag is set. The eval refused itself
# (`EXIT_SLOT_DISABLED = 7`) and the arm guard refuses a write (#1555); the static
# report is the half that was missing, and it is what would have made the
# retirement an obvious decision instead of a nightly 404-shaped mystery.

#: The programs the check can be told about: the retired slot, the other optional
#: slot, and a program with no switch at all.
SLOT_PROGRAMS = ["agent-llm-primary", "agent-llm-secondary", "agent-djev"]


def _slot_config(secondary_enabled: bool, djev_enabled: bool) -> str:
    """The `--config` yaml with both slot switches spelled out, so the two can be
    set independently. `djev.enabled` is the other real slot
    (`app.llm_slots._SLOTS`), and a linter that hardcoded the secondary's rule has
    somewhere to be wrong in the grid below rather than passing on the one slot it
    happened to know about."""
    return (CONFIG
            + f"secondary_enabled: {'true' if secondary_enabled else 'false'}\n"
            + f"djev:\n  enabled: {'true' if djev_enabled else 'false'}\n")


def test_a_switched_off_slot_names_the_file_the_program_and_the_flag(tmp_path):
    """One line, three facts: which file, which program, which key to change.

    "disabled" is not actionable. "`secondary_enabled` is false in config.yaml" is
    the sentence that ends the search, which is why `llm_slots` carries the flag
    string rather than a boolean.
    """
    lint = Linter(tmp_path, config=_slot_config(False, False))
    lint.add("85-r.md", id=85, name="r", status="draft", frequency="daily",
             skill_name="heartbeat", requires_slot="agent-llm-secondary")

    code, out = lint.run()

    assert code == 0, "a structural warning is a failure only under --strict"
    line = next(ln for ln in out.splitlines() if "requires_slot" in ln)
    # Warnings print indented under their header; the file name is what leads the
    # text itself, and it is what tells a reader which task file to open.
    assert line.lstrip().startswith("85-r.md:"), line
    assert "agent-llm-secondary" in line
    assert "secondary_enabled" in line, "the flag a person has to flip is the point"
    assert "switched-off" in line
    assert lint.run("--strict")[0] == 2, "the state that retired #85 must fail the strict rung"


@pytest.mark.parametrize("secondary_enabled,djev_enabled",
                         [(False, False), (True, True), (False, True), (True, False)],
                         ids=["off/off", "on/on", "off/on", "on/off"])
def test_the_slot_verdict_is_app_llm_slots_verdict_for_every_program(
        tmp_path, secondary_enabled, djev_enabled):
    """Three programs under both flags: the linter speaks iff `is_enabled` is False.

    `agent-llm-primary` has no switch, and `app.llm_slots`'s rule that a program
    which is not an optional slot is always enabled is what keeps this from becoming
    a second service registry — it must stay silent whatever the flags say. The two
    split cells (`off/on`, `on/off`) are the ones a table copy dies on: with both
    flags moved together, a check that read `secondary_enabled` for *every* program
    would agree with the module by accident. All three declarations go through one
    run, so the expectation for each is read off the line its own file is named on.
    """
    from app import llm_slots

    config = _slot_config(secondary_enabled, djev_enabled)
    parsed = yaml.safe_load(config)
    lint = Linter(tmp_path, config=config)
    files = {program: f"{n}-r.md" for n, program in enumerate(SLOT_PROGRAMS, start=1)}
    for program, fname in files.items():
        lint.add(fname, id=int(fname.split("-")[0]), name="r", status="up_next",
                 frequency="daily", skill_name="heartbeat", requires_slot=program)

    code, out = lint.run("--strict")
    lines = [ln for ln in out.splitlines() if "requires_slot" in ln]

    for program, fname in files.items():
        mine = [ln for ln in lines if ln.lstrip().startswith(fname + ":")]
        assert len(mine) <= 1, f"{fname} reported twice: {mine}"
        reported = bool(mine)
        enabled = llm_slots.is_enabled(program, parsed)
        assert reported is not enabled, (
            f"{program} with secondary_enabled={secondary_enabled}, "
            f"djev.enabled={djev_enabled}: llm_slots.is_enabled answers {enabled}, "
            f"the linter reported {mine or 'nothing'}")
        if reported:
            flag = llm_slots.slot_flag(program)
            assert flag in mine[0], (
                f"the line names a flag of its own, not the module's {flag!r}: {mine[0]}")

    anything_off = any(not llm_slots.is_enabled(p, parsed) for p in SLOT_PROGRAMS)
    assert code == (2 if anything_off else 0), out


def test_an_unreadable_config_leaves_a_slot_declaration_unchecked(tmp_path):
    """No verdict is not a switched-off verdict: `is_enabled` says False for a flag
    that is merely absent, so an unparseable config would otherwise invent a
    retired slot out of a broken file."""
    lint = Linter(tmp_path, config="models: [this never closes\n")
    lint.add("9-r.md", id=9, name="r", status="up_next", frequency="daily",
             skill_name="heartbeat", requires_slot="agent-llm-secondary")

    out = lint.run()[1]

    assert "requires_slot 'agent-llm-secondary' unchecked" in out
    assert "switched-off" not in out


# ── #2445: a `frequency:` word beside a `runs_per_day:` that contradicts it ───
#
# Task #30 carried `frequency: daily` (line 25 of its file) and `runs_per_day: 3`
# (line 39). `_frequency_interval_seconds` (app/autonomy.py:1227-1238) tries
# `runs_per_day` FIRST, so the task resolved 86400/3 = 28800 s and dispatched
# three times a day — measured as exactly 3 runs on every one of the eight UTC
# days 2026-10-01..2026-10-08 in `~/lloyd-data/workers.db`. The linter passed it:
# the whole frequency check sat behind `(not rpd or _is_nullish(rpd))`
# (validate_tasks.py:322), so a file carrying BOTH fields never had the two
# compared, and the run over 38 live files printed "✅ all task files parse and
# pass structural checks" with 0 warnings.


def test_a_frequency_word_contradicted_by_runs_per_day_names_the_file(tmp_path):
    """The warning has to carry both intervals, because which one wins is the finding.

    A reader who is told only "`daily` and 3 disagree" cannot tell whether the job
    is running too often or too seldom; the line says the scheduler dispatches at
    28800 s, which is the 8-hour cadence the item was filed over.
    """
    lint = Linter(tmp_path)
    lint.add("30-i.md", id=30, name="intel", status="up_next",
             frequency="daily", runs_per_day=3, skill_name="heartbeat")

    code, out = lint.run()

    assert code == 0, "a structural warning is only a failure under --strict"
    # Warnings are indented under the "structural warning(s)" header, so the
    # match is on the substring the other checks in this file use.
    line = next((l for l in out.splitlines() if "30-i.md:" in l), "")
    assert "30-i.md: frequency 'daily'" in line, \
        f"no frequency warning for this file: {out!r}"
    assert "runs_per_day" in line and " 3" in line, line
    assert "86400" in line and "28800" in line, (
        "the line must name the period the word declares AND the one runs_per_day "
        f"resolves to, or it cannot say which way the job is wrong: {line!r}")
    assert "runs_per_day wins" in line, (
        f"the line must say which field the scheduler obeyed: {line!r}")


def test_a_contradicted_frequency_fails_the_strict_rung(tmp_path):
    """`--strict` is the rung a job that runs 3x more than declared belongs on."""
    lint = Linter(tmp_path)
    lint.add("30-i.md", id=30, name="intel", status="up_next",
             frequency="daily", runs_per_day=3, skill_name="heartbeat")

    code, out = lint.run("--strict")

    assert code == 2, f"expected a strict failure, got exit {code}: {out!r}"
    assert "30-i.md" in out


@pytest.mark.parametrize("frequency,runs_per_day", [
    ("daily", 1),            # 14 board files, exactly: 86400/1 == 86400
    ("weekly", 0.14),        # #47/#54/#67: 617142.9 vs 604800, 2.04% — two decimals of 1/7
    ("hourly", 24),          # 3600 == 3600
    ("every-15min", 96),     # 900 == 900
    ("6x-daily", 6),         # #24: the label is OUTSIDE the map on purpose
    ("weekly", 0),           # a zero rpd is skipped by the scheduler, so the word rules
    ("daily", "three"),      # a non-number likewise
])
def test_an_agreeing_pair_or_a_label_outside_the_map_stays_silent(
        tmp_path, frequency, runs_per_day):
    """The other 17 board files must gain no warning, and #24's idiom must stay legal.

    `weekly` + `0.14` is the case an exact comparison would get wrong: three files
    carry it and it is 2.04% off 604800 s only because 0.14 is the two-decimal
    rounding of 1/7. #30's `daily` + `3` was 66.67% off, which is a contradiction
    and not a rounding artefact.
    """
    lint = Linter(tmp_path)
    lint.add("7-x.md", id=7, name="x", status="up_next",
             frequency=frequency, runs_per_day=runs_per_day,
             skill_name="heartbeat")

    code, out = lint.run("--strict")

    assert code == 0, f"{frequency}+{runs_per_day} warned: {out!r}"
    assert "7-x.md" not in out


def test_the_seventeen_board_files_that_agree_still_lint_clean(tmp_path):
    """The whole surviving board in one run, not one pair at a time.

    The 17 files that carry both fields, as measured on `~/obsidian/autonomy`
    on 2026-10-08: thirteen `daily`+1, three `weekly`+0.14, one `6x-daily`+6.
    Per-pair tests can each pass while a linter that warns on *any* pair still
    floods the real board; this run is the one that says they would not.
    """
    lint = Linter(tmp_path)
    board = [(f"{n}-x.md", "daily", 1) for n in
             (35, 51, 53, 65, 74, 76, 81, 82, 86, 90, 93, 94, 95)]
    board += [(f"{n}-x.md", "weekly", 0.14) for n in (47, 54, 67)]
    board += [("24-x.md", "6x-daily", 6)]
    assert len(board) == 17, board
    for name, frequency, runs_per_day in board:
        lint.add(name, id=name.split("-")[0], name="x", status="up_next",
                 frequency=frequency, runs_per_day=runs_per_day,
                 skill_name="heartbeat")

    code, out = lint.run("--strict")

    assert code == 0, f"a board file that agrees with itself warned: {out!r}"
    assert "Scanned 17 task files" in out, out


def test_a_label_outside_the_map_with_no_runs_per_day_still_warns(tmp_path):
    """#815's check is untouched by widening the gate around it.

    That warning is the reason #24's `runs_per_day: 6` going missing would be
    caught rather than parking a nightly pipeline in silence, so it must survive
    the branch rewrite that added the disagreement check beside it.
    """
    lint = Linter(tmp_path)
    lint.add("24-x.md", id=24, name="pipeline", status="up_next",
             frequency="6x-daily", skill_name="heartbeat")

    code, out = lint.run()

    assert code == 0
    assert "24-x.md: frequency '6x-daily' is not one of" in out, out
    assert "never dispatch it" in out, out


# ── The pre-existing contract, pinned so the new checks cannot quietly widen ──

def test_an_unparseable_file_still_exits_1_and_outranks_warnings(tmp_path):
    """Exit 1 (scheduler-invisible) beats exit 2, strict or not."""
    lint = Linter(tmp_path)
    # No leading '---' block at all, which is what _parse reports as
    # "no frontmatter" and the scheduler then drops silently.
    (lint.autonomy_dir / "1-bad.md").write_text("id: 1\nname: bad\n")
    lint.add("2-y.md", id=2, name="y", status="up_next", frequency="daily",
             depends_on=99, skill_name="heartbeat")

    code, out = lint.run("--strict")

    assert code == 1
    assert "INVISIBLE to the scheduler" in out
    assert "1-bad.md" in out


def test_notes_in_the_dir_are_not_linted(tmp_path):
    """Only NN-name.md files are task files; the scheduler ignores the rest."""
    lint = Linter(tmp_path)
    (lint.autonomy_dir / "meta-analysis-2026-06-03.md").write_text(
        "---\nid: 999\nstatus: paused\ndepends_on: 1\n---\nnotes\n")

    code, out = lint.run("--strict")

    assert "Scanned 0 task files" in out
    assert code == 0, out


# ── #2632: a `model:` naming a slot the box has switched off ─────────────────
#
# The `requires_slot:` arm above (#1577) guards a field NO task file declares: on
# 2026-10-12 `grep -ln requires_slot ~/obsidian/autonomy/*.md` returned nothing at
# all, while the one field that does carry a slot name — `model:` — was invisible to
# it. #68 `morning-brief-triage` has declared `model: secondary` since it was created,
# and `secondary_enabled: false` has been in force since `551e9044` (2026-09-20, "Retire
# the secondary slot and put DiffusionGemma (djev) on GPU 2"), so the check that exists
# could not see the one case it was written for, and the check that could not see this
# one was guarding nothing.
#
# The two slot guards both key on `requires_slot:` and skip `model:` for the same
# reason: `slot_arm_block` (app/autonomy.py:5706-5710) returns None for a task that
# declares none, and #1577's lint read that field alone. That is not an oversight to
# "fix" here — arming #68 is correctly *not* refused, and
# tests/test_autonomy_slot_arm_guard.py:113 pins exactly that
# (`assert A.slot_arm_block({"id": 68}, "up_next") is None`) and stays green. What was
# missing is the static report: a value that routes every run to the primary through
# `resolve_model_alias` (app/config.py:500-507) while the task file says otherwise is a
# stale line, and the linter is where a stale line gets said out loud.

#: `models:` alias → the supervisord program whose switch governs it. Restated here as
#: the test's own expectation, not imported: the split cells in the grid below die on
#: exactly this relation, and a test that imported the map would agree with a linter
#: that read the wrong flag for the wrong alias. `app/supervisor_client.py:72`
#: `_MODEL_ROW_ALIASES` is the tree's one alias↔row map and the linter imports it.
ALIAS_PROGRAM = {"primary": "agent-llm-primary", "secondary": "agent-llm-secondary"}

live_vault = pytest.mark.live_vault


def test_a_model_naming_a_switched_off_slot_names_the_file_the_value_and_the_flag(tmp_path):
    """One line, three facts: which file, which value, which key to change.

    This is the #68 case exactly — a `draft` task file, a slot nobody boots, and a
    name check that resolves it as clean because `secondary` is a `models:` key
    whatever the flag says. The retired #85 case above needed `requires_slot:` to be
    declared; this one needs only the field every task file already has.
    """
    lint = Linter(tmp_path, config=_slot_config(False, False))
    lint.add("68-b.md", id=68, name="b", status="draft", frequency="daily",
             skill_name="heartbeat", model="secondary")

    code, out = lint.run()

    assert code == 0, "a structural warning is a failure only under --strict"
    line = next(ln for ln in out.splitlines() if "switched-off" in ln)
    assert line.lstrip().startswith("68-b.md:"), line
    assert "model 'secondary'" in line, line
    assert "secondary_enabled" in line, "the flag a person has to flip is the point"
    assert lint.run("--strict")[0] == 2, (
        "the state #68 sat in for three weeks must fail the strict rung")


@pytest.mark.parametrize("secondary_enabled,djev_enabled",
                         [(False, False), (True, True), (False, True), (True, False)],
                         ids=["off/off", "on/on", "off/on", "on/off"])
def test_the_model_verdict_is_app_llm_slots_verdict_for_every_alias(
        tmp_path, secondary_enabled, djev_enabled):
    """Both aliases under both flags: the linter speaks iff the alias's slot is off.

    The four-way grid is the one the #1577 check already runs, and it is the shape a
    hardcoded rule dies on: `model: primary` names a program with no switch, so
    `app.llm_slots`'s rule that a non-optional program is always enabled has to keep
    it silent in every cell — including `off/*`, where a check that consulted
    `secondary_enabled` for every alias would report the primary as retired. The two
    split cells say the same about the other direction: a linter that flagged
    `secondary` whenever `djev.enabled` disagreed would go red in `off/on`.

    Both declarations go through one run, so each file's expectation is read off the
    line its own file is named on.
    """
    from app import llm_slots

    config = _slot_config(secondary_enabled, djev_enabled)
    parsed = yaml.safe_load(config)
    lint = Linter(tmp_path, config=config)
    files = {alias: f"{n}-m.md" for n, alias in enumerate(ALIAS_PROGRAM, start=1)}
    for alias, fname in files.items():
        lint.add(fname, id=int(fname.split("-")[0]), name="m", status="up_next",
                 frequency="daily", skill_name="heartbeat", model=alias)

    code, out = lint.run("--strict")
    lines = [ln for ln in out.splitlines() if "switched-off" in ln]

    for alias, fname in files.items():
        mine = [ln for ln in lines if ln.lstrip().startswith(fname + ":")]
        assert len(mine) <= 1, f"{fname} reported twice: {mine}"
        program = ALIAS_PROGRAM[alias]
        enabled = llm_slots.is_enabled(program, parsed)
        assert bool(mine) is not enabled, (
            f"model '{alias}' (program {program}) with secondary_enabled="
            f"{secondary_enabled}, djev.enabled={djev_enabled}: llm_slots.is_enabled "
            f"answers {enabled}, the linter reported {mine or 'nothing'}")
        if mine:
            flag = llm_slots.slot_flag(program)
            assert flag is not None, (
                f"{program} is an optional slot with no flag to name — the line "
                f"cannot cite one: {mine[0]}")
            assert flag in mine[0], (
                f"the line names a flag of its own, not the module's {flag!r}: "
                f"{mine[0]}")

    any_off = any(not llm_slots.is_enabled(ALIAS_PROGRAM[a], parsed) for a in files)
    assert code == (2 if any_off else 0), out


@pytest.mark.parametrize("bad_config", [
    pytest.param("models: [this never closes\n", id="unparseable"),
    pytest.param("secondary_enabled: true\n", id="no-models-block"),
])
def test_an_unreadable_or_models_less_config_leaves_the_model_check_unchecked(
        tmp_path, bad_config):
    """Clause 4, the `model:` half of the shape #1577 established.

    `is_enabled` answers False for a flag that is merely absent, so a config that
    cannot be read would otherwise print a retired-slot verdict nobody configured.
    The sentence has to say `unchecked`, and must not say `switched-off` — which is
    the same rule the `requires_slot:` arm applies, reached through the same
    `config_mapping` read rather than a second copy of it.

    Two bad shapes, because they fail differently. `unparseable` is YAML
    `yaml.safe_load` raises on, so NEITHER leg can answer and neither does.
    `no-models-block` is worse for a reader: the slot flags ARE readable and say the
    secondary engine is booted, so a check that conflated the two legs would print
    "all clear" about an alias that exists in no `models:` table at all. The name leg
    prints `unchecked` and the slot leg stays silent — that asymmetry is the point.
    """
    lint = Linter(tmp_path, config=bad_config)
    lint.add("68-b.md", id=68, name="b", status="draft", frequency="daily",
             skill_name="heartbeat", model="secondary")

    out = lint.run()[1]

    assert "model 'secondary' unchecked" in out, out
    assert "switched-off" not in out, out
    assert lint.run("--strict")[0] == 2, "an unchecked value is not a passing value"


def test_the_alias_to_program_map_is_the_service_registrys():
    """The linter must derive the slot from `supervisor_client`, not from a copy.

    `_MODEL_ROW_ALIASES` is where the tree says which model alias an engine row
    tracks. If that constant is renamed or reshaped, the import in the linter falls
    back to None and every `model:` line starts reporting `unchecked` — loud, but
    nobody runs this linter on a schedule the way CI runs pytest, so the drift needs
    a node that goes red here.
    """
    from app.supervisor_client import _MODEL_ROW_ALIASES
    from scripts.autonomy import validate_tasks as vt

    registry_map = {alias: program
                    for program, alias in _MODEL_ROW_ALIASES.items()}
    assert vt.MODEL_ROW_ALIASES == registry_map, (
        f"the linter maps model aliases to programs as {vt.MODEL_ROW_ALIASES} while "
        f"app/supervisor_client.py says {registry_map}; the map is imported rather "
        f"than restated precisely so the two cannot disagree")
    assert set(ALIAS_PROGRAM) <= set(registry_map), (
        f"this file expects {sorted(ALIAS_PROGRAM)} and the registry no longer "
        f"covers them: {sorted(registry_map)}")


#: §#68 of `architecture/autonomy-jobs.md` states the fleet's `model:` census in prose.
#: The real-board node below takes its expectation out of that sentence rather than from a
#: number typed into an assertion, because the typed number is what broke: the fleet gained
#: #98 `retag-untagged-facts` on 2026-10-14 and the node went red over a sentence in another
#: file nobody was editing — a failure whose fix is not the assertion the reader is shown.
#: Read from the doc, the same event names the parted sentence instead, and retyping the doc
#: is then the entire repair. This is the same bargain the doc's own header states for every
#: count it types: dated, and pinned to something re-derivable.
DOC = ROOT / "architecture" / "autonomy-jobs.md"

#: The census sentence, spelled the way the doc spells it since #2892: a FLOOR. The grep
#: command is part of the pattern on purpose: it is what fixes the number to the measurement
#: it reports, so a stray "`primary` 12 times" elsewhere in the document cannot be mistaken
#: for the census. The exact spelling — `answers `primary` 43 times`, no floor words — is
#: deliberately NOT matched any more: retyping that number was the whole repair three days
#: running (#2747 on 2026-10-15, #2814 on 2026-10-16, #2882 on 2026-10-17), so a doc that
#: has drifted back to an exact count is the defect and must raise, not parse.
DOC_CENSUS = re.compile(
    r"`grep -h '\^model:' ~/obsidian/autonomy/\*\.md`\s+"
    r"(?P<sentence>answers\s+`(?P<value>\w+)`\s+at\s+least\s+(?P<count>\d+)\s+times?"
    r"\s+or\s+beyond)")

#: How the doc spells the measurement the census reports, in backticks.
CENSUS_CMD = "`grep -h '^model:' ~/obsidian/autonomy/*.md`"


def census_prose(count: int, value: str = "primary") -> str:
    """One census sentence in the doc's own floor spelling, for the parser's own tests."""
    return f"{CENSUS_CMD} answers `{value}` at least {count} times or beyond"


def doc_model_census(doc_text: str) -> tuple[int, str]:
    """The FLOOR §#68 puts on the fleet's `model:` census, with the sentence that states it.

    The int is a MINIMUM, not the fleet's size: since #2892 the sentence reads "at least N …
    or beyond", so a fleet that grows past N satisfies it and only a fleet that drops under
    N contradicts the doc. That is the whole point of the floor — under the exact spelling
    this replaced, every task anyone filed parted the sentence and the repair was a retype.

    Raises rather than defaulting. A doc reworded past this shape has stopped being
    pinned to the fleet, and the node that depends on the pin must say so — the silent
    alternative is a node that quietly returns to green while measuring nothing against
    the sentence, which is the blind spot this replaced. Two sentences quoting different
    numbers raise for the same reason: the doc would be holding two censuses.
    """
    hits = list(DOC_CENSUS.finditer(doc_text))
    if not hits:
        raise AssertionError(
            "architecture/autonomy-jobs.md no longer states its `model:` census in the "
            "floor shape `answers `primary` at least N times or beyond`, so the doc and "
            "the fleet are no longer joined — restate the sentence in that shape, with the "
            "date it was measured, rather than dropping the join. An exact `answers "
            "`primary` N times` is NOT the shape: retyping that number was the entire "
            "repair on 2026-10-15 (#2747), 2026-10-16 (#2814) and 2026-10-17 (#2882)")
    numbers = {int(h.group("count")) for h in hits}
    if len(numbers) > 1:
        raise AssertionError(
            f"the doc states {len(hits)} `model:` censuses disagreeing with each other "
            f"{sorted(numbers)}; the node cannot tell which one the fleet is meant to match")
    return int(hits[0].group("count")), " ".join(hits[0].group("sentence").split())


def census_below_floor_message(fleet_count: int, floor: int, sentence: str) -> str:
    """What the real-board node says when the fleet drops UNDER §#68's floor — pinned,
    because it is the whole product of that failure: a reader with nothing but the
    assertion has to see the sentence, both numbers, which file to edit, and the fact that
    a floor moves only when tasks are RETIRED, never when they arrive.
    """
    return (
        f"{fleet_count} task files declare a `model:`; §#68 of "
        f"architecture/autonomy-jobs.md floors the census at {floor}, so the fleet has "
        f"fallen under the minimum the doc states — that happens only if task files were "
        f"retired, so confirm the retirement was intended before lowering the number. Its "
        f"sentence reads: {sentence!r}. Re-count with `grep -h '^model:' "
        f"~/obsidian/autonomy/*.md | wc -l`, retype that sentence with the new minimum and "
        f"the date it was measured; this assertion needs no edit, which is the point of "
        f"reading the number out of the doc.")


def fleet_reaches_census_floor(declared: list[str], floor: int, sentence: str) -> None:
    """The join between §#68's stated floor and a measured fleet: the fleet must REACH the
    minimum, never equal it.

    A function rather than an ``assert len(declared) >= stated`` inline in the real-board
    node, because that node carries ``@live_vault`` and the gate deselects it
    (``pytest.ini:14-15``): an inline comparison could only be pinned by reading the node's
    source, which cannot tell ``>=`` from ``==`` in any way a failing run demonstrates. Here
    both directions run at every gate —
    ``test_the_floor_join_lets_a_grown_fleet_pass_and_a_shrunken_one_fail``.
    """
    assert len(declared) >= floor, census_below_floor_message(
        len(declared), floor, sentence)


def test_only_primary_passes_the_model_check_for_task_105(tmp_path):
    """Clause 1's rule: of the three values #105 could have carried, one is clean.

    The file shipped `model: deepseek/deepseek-v3.2` — not a `models:` key and not an
    alias, so the board pointed at a name this box serves no row for. The tempting
    alternative is worse in a way a reader cannot see from the value alone:
    `secondary` IS a key of `models:`, and is still refused, because
    `secondary_enabled: false` in the checkout's own config means agent-llm-secondary
    is not booted — the #68 case #2632 exists for. `primary` is the only value that
    passes both arms, and it is what the other 46 board files carry.

    Passing the tracked config's bytes is what makes this gate-enforceable rather than a
    `live_vault` node: `~/lloyd/config.yaml` is a tracked file, the one a scheduled run
    reads, so the fixture is built from the fleet's real slot switches instead of from
    a hand-written two-key stub — and had `config=None` been used the linter's config
    file would not exist, every model line would print `unchecked … has no readable
    models: mapping`, and a node asserting a refusal would be answered by a warning that
    refuses nothing. The live copy of the task file is pinned beside it under
    `@live_vault`, because the automod gate deselects that mark (`pytest.ini:10-13`) and
    the value that closes #3633 lives in the vault.

    The three files carry different ids because a duplicated `id:` is its own warning,
    and each line below says which file the verdict belongs to.
    """
    lint = Linter(tmp_path, config=(ROOT / "config.yaml").read_text(encoding="utf-8"))
    lint.add("105-a-shipped.md", id=105, name="a", status="draft", frequency="daily",
             skill_name="heartbeat", model="deepseek/deepseek-v3.2")
    lint.add("105-b-secondary.md", id=106, name="b", status="draft", frequency="daily",
             skill_name="heartbeat", model="secondary")
    lint.add("105-c-fixed.md", id=107, name="c", status="draft", frequency="daily",
             skill_name="heartbeat", model="primary")

    code, out = lint.run()

    assert code == 0, "a structural warning fails the run only under --strict"
    assert "105-a-shipped.md: model 'deepseek/deepseek-v3.2' is not a models: key" in out, out
    assert "105-b-secondary.md: model 'secondary' names a switched-off slot" in out, out
    assert "105-c-fixed.md: model" not in out, (
        "`primary` was refused by the box's own config, so nothing on the board can "
        "be made green by naming it: " + out)
    assert lint.run("--strict")[0] == 2, out


@live_vault
def test_task_105_declares_primary_the_one_model_value_this_board_can_run():
    """Clause 1's own surface: the live front matter reads `model: primary`.

    A node that only scanned the whole board could go green because someone deleted
    the file, so this reads the one field on the one file: the shipped value
    (`deepseek/deepseek-v3.2`) and the tempting wrong fix (`secondary`, a key of
    `models:` whose switch is off) are named refused, and `primary` accepted, all by
    the linter's own `model_slot_problem` against the tracked config. The whole-board
    leg is `test_the_real_board_lints_clean_now_that_the_model_slot_check_is_live`;
    this is the half that says which value closed it.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "validate_tasks_3633", str(SCRIPT))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    text = (Path.home() / "obsidian" / "autonomy"
            / "105-check-health-census-weekly.md").read_text(encoding="utf-8")
    front = text.split("---", 2)
    assert len(front) == 3, "105-*.md has no front matter to read a model from"
    declared = yaml.safe_load(front[1]).get("model")
    assert declared == "primary", (
        f"#105 declares model: {declared!r}; the fleet has only `primary` live — "
        "`secondary` is a `models:` key with secondary_enabled: false "
        "(config.yaml:38), so it stays flagged")

    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    real_config = ROOT / "config.yaml"
    assert module.model_slot_problem("primary", config, real_config) is None
    assert module.model_slot_problem("secondary", config, real_config), (
        "a value this node accepts would be the warning the item is about")


@live_vault
def test_the_real_board_lints_clean_now_that_the_model_slot_check_is_live(tmp_path):
    """Clause 3's real-directory leg: no model/slot warning and no unchecked verdict, over
    `~/obsidian/autonomy`.

    The grid above proves the rule on fixtures; this proves the fleet satisfies it,
    which is the half that could only be true after the vault half of #2632 landed
    (`autonomy/68-morning-brief-triage.md` `model: secondary` → `primary`, vault
    commit c467ed53). Before that flip this node was the whole point: the one file
    naming the retired slot was #68, and the new check would have failed the strict
    rung over a task nobody runs.

    "Clean" is scoped to the classes this node is about, and the scoping started as #4564's:
    its acceptance check stated outright that after landing the linter "still names 24, 48,
    57, 58, 81, which is the point of a warning", so a node asserting an empty warning block
    over the live board would have been asserting that the class it tolerated had not fired —
    green only while the check was broken. That set has since emptied: #24, #48 and #81 declared
    on 2026-11-29 (#4689) and #57 and #58 on the same day (#4693), so the class now prints
    nothing. What pins that is THIS node's `owed: set[str] = set()` with `assert blamed <= owed`
    a few lines below — an empty set makes that assert demand every id absent, which is what the
    populated set could never do — plus the acceptance-check asserts in
    `test_the_last_two_undeclared_producers_now_name_a_file_the_engine_can_weigh`, which re-runs
    the linter over the same board and names the two notes by file. What the live tree can still put
    in the block is membership lag — a task file whose two doc rows have not been written yet —
    which is why the block is still read and every line in it still witnessed (a numbered task
    file that exists, naming a real dependent), and why `#56` is named absent: that half is the
    item's acceptance check, and it can only be taken over the real vault. The exit code follows
    the flag's meaning rather than a number: `--strict` exits 2 if a warning printed, 0 if none
    did — which is what it does today.

    `@live_vault` for the standing reason (`pytest.ini:10-13`): the vault is written
    by nightly jobs and by `autonomy_write_task`, so the automod gate deselects this
    and the fixture-backed nodes carry the rule there. Run it with

        ~/lloyd/.venvs/lloyd/bin/python -m pytest \\
            tests/test_validate_tasks_linter.py -q -k real_board_lints_clean

    The config is the checkout's own (`DEFAULT_CONFIG`, two levels above the script),
    which is the config a scheduled run would read; only `--autonomy-dir`/`--skills-dir`
    defaults are relied on, so no path is hardcoded here.
    """
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--strict"],
        capture_output=True, text=True, timeout=180,
    )
    out = proc.stdout + proc.stderr

    assert "unchecked" not in out, out
    assert "UNPARSEABLE: 0" in out, out

    lines = out.splitlines()
    header = next((i for i, ln in enumerate(lines)
                   if "structural warning(s):" in ln), None)
    # The block is the INDENTED lines the script prints under its own header; the slice cannot
    # just take "everything after it", because stderr's app.paths worktree note is concatenated
    # onto this same string and starts at column 0.
    warned = ([ln.strip() for ln in lines[header + 1:] if ln.startswith("   ")]
              if header is not None else [])
    assert not [w for w in warned if "model" in w or "requires_slot" in w], (
        f"the model-slot class #2632 closed is warning again: {warned}\n{out}")
    # The five-producer owed list #4564 wrote is EMPTY since 2026-11-29: #24, #48 and #81
    # declared under #4689 and #57 and #58 under #4693, so this class has nothing left to
    # tolerate. A subset assert over a populated set stayed green with all five back — which is
    # how a tolerated class silently becomes the permanent one — so the ids are now demanded
    # absent, and any line of this class over the live tree is a producer nobody has ruled on.
    owed: set[str] = set()
    upstream = [w for w in warned if "UPSTREAM_NO_ARTIFACT" in w]
    blamed = {w.split(":", 1)[0].strip().split("-", 1)[0] for w in upstream}
    assert blamed <= owed, f"an undeclared producer nobody has ruled on: {sorted(blamed)}"
    # What the block MAY hold is membership lag — a task file whose two doc rows are not
    # written yet — and nothing else. Naming the tolerated class here rather than asserting
    # "every line is UPSTREAM" is what keeps this node from reddening on a nightly's gap.
    assert all("DOC_MEMBERSHIP" in w or "DRIFT_UNCLOSED" in w
               for w in warned if w not in upstream), (
        f"the live board gained a warning class with no node explaining it: {warned}\n{out}")

    # Each UPSTREAM_NO_ARTIFACT line is still witnessed, not waved through: the blamed file
    # must be a numbered task file that exists, and a line naming a file the directory does not
    # hold is the linter lying.
    for w in upstream:
        subject = w.split(":", 1)[0].strip()
        assert (Path.home() / "obsidian" / "autonomy" / subject).is_file(), (
            f"{w}\nblames {subject}, which is not a task file under ~/obsidian/autonomy")
        # One dependent reads "…md names it in `depends_on`", two read "…, …md name it in
        # `depends_on`", so the witness is that a task FILE stands in front of that verb — not
        # which verb the line picked.
        assert ".md name" in w, (
            f"{w}\ndoes not name the dependent that points at the producer")
    assert "56-nightly-trajectory-extraction.md" not in out, (
        "#56 is the producer this item closed: #51 and #57 depend on it, and it now "
        "declares the dated trajectory file it writes")
    assert proc.returncode == (2 if warned else 0), (
        "the flag's meaning is unchanged: any warning is exit 2 under --strict, none is 0")
    if not warned:
        assert "✅ all task files parse and pass structural checks" in out, out

    # §#68 of architecture/autonomy-jobs.md FLOORS this census in prose, so the expected
    # minimum is read out of that sentence and never typed here: the doc-claims suite cannot
    # see the vault's front matter, and this is the only node that reads both the directory
    # and the flags the sentence is about. Typed as an equality it went stale on 2026-10-14,
    # then again on 2026-10-16 and 2026-10-17; read as a floor, filing a task can never
    # redden this node — only retiring one can, and then the message says so.
    from scripts.autonomy import validate_tasks as vt
    declared = [ln.strip() for p in vt.DEFAULT_DIR.glob("*.md")
                for ln in p.read_text(errors="replace").splitlines()
                if ln.startswith("model:")]
    floor, sentence = doc_model_census(DOC.read_text(encoding="utf-8"))
    fleet_reaches_census_floor(declared, floor, sentence)
    assert set(declared) == {"model: primary"}, (
        f"a task file names an engine other than the primary: {sorted(set(declared))} "
        f"— §#68 states that every `model:` line in the declaring fleet reads `primary`, "
        f"the census having first been taken the day #2632 landed the check on 2026-10-13")


# ── #2747: the doc's census is a joined claim, not a number two files agree on ──
#
# `architecture/autonomy-jobs.md` §#68 says `grep -h '^model:' ~/obsidian/autonomy/*.md`
# answers `primary` at least N times or beyond. The live node above reads that FLOOR out of
# the sentence, and the nodes here are the gate-run half: they run in every checkout
# (`live_vault` is deselected by `pytest.ini:14-15`, so the real-board node is exercised only
# by #83's nightly Pre-Flight and by hand), and they pin the parser, the floor shape, the
# join's two directions, the failure text, and the absence of a hand-typed expectation.
# #2892 moved the sentence from an exact count to a floor after the same number had been
# retyped on three consecutive days — #2747 39→40, #2814 40→41, #2882 41→43 — which is the
# event that proves a typed ceiling on a growing fleet is unenforceable where no gate runs.


def test_the_census_expectation_is_parsed_out_of_the_doc_sentence():
    """Clauses 1 and 2's gate-run half: the expectation is a parse of a FLOOR, and it is dated.

    Two synthetic sentences quoting different minima are parsed to those two numbers, so the
    value demonstrably comes from the text and not from a constant the parser happens to
    agree with. Then the real doc is read: it must hold exactly one census, it must state
    `primary` (the value #2632 settled the fleet on), it must be FLOOR-spelled — "at least",
    a number, "or beyond", and the word "minimum" beside it, so a reader is not left to infer
    that the count is not a count — the measurement command must still sit immediately in
    front of it, and an ISO date must sit inside the 200 characters before the number (the
    doc's own header rule is that "every count the doc does type carries the date it was
    true", and an undated floor is a claim no later reader can tell stale from correct).

    The NUMBER is deliberately not pinned here, only its shape. A typed count in a node that
    runs at the gate is the same #2747 defect one file over: the count is the fleet's, the
    fleet grows, and `pytest.ini:14-15` deselects the one node that may lawfully compare it
    to the directory. So this node proves the doc still floors the census at some positive
    size on the primary, and only `@live_vault`
    `test_the_real_board_lints_clean_now_that_the_model_slot_check_is_live` asks whether the
    fleet reaches that size.
    """
    assert doc_model_census(census_prose(40)) == (
        40, "answers `primary` at least 40 times or beyond")
    assert doc_model_census(f"…prose… {census_prose(41)} …prose…") == (
        41, "answers `primary` at least 41 times or beyond")
    assert doc_model_census(
        f"{CENSUS_CMD} answers `primary` at least 1 time or beyond\n") == (
        1, "answers `primary` at least 1 time or beyond"), (
        "the parser's plural allowance has to hold at one, or a fleet that shrank to a "
        "single declaring task file would read as a broken doc")

    text = DOC.read_text(encoding="utf-8")
    stated, sentence = doc_model_census(text)
    assert stated > 0, (
        f"the census floor parsed to {stated}; a zero would state no floor at all")
    assert re.fullmatch(r"answers `primary` at least \d+ times? or beyond", sentence), (
        f"§#68 must state the census as a floor in the shape answers `primary` at least "
        f"<digits> times or beyond — the value is `primary` because every task file "
        f"declaring a `model:` reads `primary` — and it reads {sentence!r}")
    hit = DOC_CENSUS.search(text)
    window = text[max(0, hit.start() - 200):hit.end()]
    assert re.search(r"20\d\d-\d\d-\d\d", window), (
        f"the census sentence carries no date within 200 characters before the count: "
        f"…{window[-160:]!r} — an undated count is exactly the sentence that rotted here")
    assert text[hit.start() + len(CENSUS_CMD):hit.start("sentence")].strip() == "", (
        f"the measurement command no longer immediately precedes the census number: "
        f"{text[hit.start():hit.start('sentence')]!r} — the command is what fixes the "
        f"number to the measurement it reports")
    tail = text[hit.end():hit.end() + 160]
    assert "minimum" in tail, (
        f"the floor is not labelled in words: nothing within 160 characters after "
        f"{sentence!r} says the number is a minimum — {tail!r}. A bare 'at least N' reads "
        f"as a count to the next editor, which is how it got retyped instead of left alone")


def test_the_floor_join_lets_a_grown_fleet_pass_and_a_shrunken_one_fail():
    """Clause 3's gate-run leg: the join is ``>=``, demonstrated in both directions.

    The real-board node that runs this against `~/obsidian/autonomy` is deselected at the
    gate, so without this node the difference between ``>=`` and ``==`` would rest on a
    source-text regex in the rail below. Here a fleet of 41 against a floor of 40 passes —
    the exact event that reddened the old equality three times — and a fleet of 39 against
    the same floor fails naming the floor, the count, the sentence and the file.
    """
    sentence = "answers `primary` at least 40 times or beyond"
    fleet_reaches_census_floor(["model: primary"] * 41, 40, sentence)
    fleet_reaches_census_floor(["model: primary"] * 40, 40, sentence)
    with pytest.raises(AssertionError) as shrunk:
        fleet_reaches_census_floor(["model: primary"] * 39, 40, sentence)
    msg = str(shrunk.value)
    assert "39 task files declare a `model:`" in msg, msg
    assert "floors the census at 40" in msg, msg
    assert sentence in msg, msg


def test_a_reworded_or_doubled_census_breaks_the_join_loudly():
    """The parser may not degrade quietly, which is how the old pin went blind.

    A doc reworded past the floor shape used to leave the node asserting a number nobody had
    looked at; here it raises, and says which join broke. Two sentences quoting different
    numbers raise too — a doc holding two censuses cannot tell the node which minimum the
    fleet is meant to reach, and picking one at random is the same silent wrong answer.

    The two spellings #2892 retired raise as well. An exact `answers `primary` 43 times` is
    no longer the shape: parsing it would let the doc drift back to the sentence that had to
    be retyped on 2026-10-15, 2026-10-16 and 2026-10-17 and call that green. A floor with no
    "or beyond" is #1520's ceiling defect in floor clothing — true today, false the day the
    next task is filed — so it is refused for the same reason the numbering note refuses one.
    """
    with pytest.raises(AssertionError) as gone:
        doc_model_census("the fleet has forty model lines in it\n")
    assert "no longer states" in str(gone.value), str(gone.value)

    with pytest.raises(AssertionError) as exact:
        doc_model_census(f"{CENSUS_CMD} answers `primary` 43 times\n")
    assert "no longer states" in str(exact.value), str(exact.value)

    with pytest.raises(AssertionError) as capped:
        doc_model_census(f"{CENSUS_CMD} answers `primary` at least 43 times\n")
    assert "no longer states" in str(capped.value), str(capped.value)

    with pytest.raises(AssertionError) as doubled:
        doc_model_census(
            f"{census_prose(40)} … and elsewhere {census_prose(41)}\n")
    assert "disagreeing" in str(doubled.value), str(doubled.value)

    # A doc that repeats the *same* floor is dull, not broken: no raise.
    assert doc_model_census(
        f"{census_prose(40)} … {census_prose(40)}\n") == (
        40, "answers `primary` at least 40 times or beyond")

    # A stray "`primary` 12 times" with no measurement in front of it is not the census:
    # the command prefix is what joins the number to the thing it counts.
    with pytest.raises(AssertionError):
        doc_model_census("the model table lists `primary` 12 times in all\n")


def test_the_census_floor_is_the_only_one_in_architecture():
    """Clause 1's "stays the only census" leg, widened past §#68's own file.

    #1520 found its range bound duplicated in `index.md`, where "each of the 32 scheduled
    jobs" rotted inside three days while the note being repaired stayed green. A second
    census anywhere under `architecture/` is the same defect in another file, so this walks
    the directory: any sentence in either the retired exact spelling or the floor spelling
    must be the one §#68 sentence the parser already found.
    """
    doc_text = DOC.read_text(encoding="utf-8")
    stated, sentence = doc_model_census(doc_text)
    census_files = sorted(p.relative_to(ROOT).as_posix()
                          for p in (ROOT / "architecture").rglob("*.md")
                          if DOC_CENSUS.search(p.read_text(encoding="utf-8")))
    assert census_files == ["architecture/autonomy-jobs.md"], (
        f"a `model:` census in the floor spelling turned up in {census_files}; §#68 is the "
        f"only place the fleet's `model:` census belongs — a copy in another file is "
        f"re-typed by whoever notices it rotting, which is the #2747 loop again")
    # Wraps are formatting, not meaning: the doc breaks near 88 columns, so this leg reads
    # the flattened prose, exactly as `test_autonomy_jobs_doc_claims._flat` does for the
    # numbering note. An exact-string match against raw lines would fail on a rewrap.
    flat = re.sub(r"\s+", " ", doc_text)
    exact = re.findall(r"answers `primary` (?:at least )?\d+ times?", flat)
    assert len(exact) == 1 and exact[0] == f"answers `primary` at least {stated} times", (
        f"architecture/autonomy-jobs.md carries {len(exact)} census-shaped counts "
        f"{exact}, of which the parser found one floor of {stated}: {sentence!r}")


#: A census number typed into source, in EITHER spelling: the exact count the doc used until
#: #2892 and the floor it uses now. The floor form has to match too — a rail that matches
#: only the retired spelling reads an empty set the moment the doc stops typing an exact
#: count, and the ban below then passes over nothing while looking green.
TYPED_CENSUS = re.compile(
    r"answers\s+`primary`\s+(?:at\s+least\s+)?\d+\s+times?")


def typed_census_on_doc_reads(node_src: str) -> list[str]:
    """Lines of one test node that compare a TYPED census number against the real doc.

    The distinction this rail has to get right, because both spellings are in the file:
    `doc_model_census(census_prose(40)) == (40, "answers `primary` at least 40 times or
    beyond")` is the parser measured against prose the node itself wrote, and is fine. What
    must never come back is a typed number beside a value bound from `DOC.read_text` — that
    number is the fleet's, and the fleet grows, which is precisely the assertion that went
    red on 2026-10-14 (#2747), 2026-10-16 (#2814) and 2026-10-17 (#2882) over a file nobody
    was editing.
    """
    doc_names = set(re.findall(r"(\w+)\s*=\s*DOC\.read_text\b", node_src))
    for m in re.finditer(
            r"(\w+)(?:\s*,\s*(\w+))?\s*=\s*doc_model_census\(([^)]*)\)", node_src):
        arg = m.group(3).strip()
        if "DOC.read_text" in arg or arg in doc_names:
            doc_names.update(n for n in m.groups()[:2] if n)
    return [ln for ln in node_src.splitlines()
            if TYPED_CENSUS.search(ln)
            and any(re.search(rf"\b{re.escape(n)}\b", ln) for n in doc_names)]


#: One node in the shape the rail exists to refuse, and one in the shape it must keep
#: allowing. They sit at module level rather than inline in the rail node because the sweep
#: reads test NODES, and a fixture written inside the node it is meant to prove would be
#: read back as an offence by the very rule it demonstrates (it is: it was).
#: One node in the shape the rail exists to refuse, and one in the shape it must keep
#: allowing. They sit at module level rather than inline in the rail node because the sweep
#: reads test NODES, and a fixture written inside the node it is meant to prove would be
#: read back as an offence by the very rule it demonstrates (it is: it was). Both are written
#: in the doc's CURRENT floor spelling: a fixture left in the retired exact spelling would
#: still pass the detector check while proving nothing about the sentence the doc now holds.
OFFENDER_SRC = (
    'def test_bench_typed_count():\n'
    '    text = DOC.read_text(encoding="utf-8")\n'
    '    stated, sentence = doc_model_census(text)\n'
    '    assert sentence == "answers `primary` at least 40 times or beyond"\n')

ALLOWED_SRC = (
    'def test_bench_synthetic_prose():\n'
    '    assert doc_model_census(census_prose(40)) == (40, '
    '"answers `primary` at least 40 times or beyond")\n')

#: The same pair in the spelling #2892 retired, so the rail's reach across BOTH is shown:
#: widening TYPED_CENSUS for the floor must not have dropped the exact count, which is the
#: shape a rewording can slide back into.
OFFENDER_SRC_EXACT = (
    'def test_bench_typed_count():\n'
    '    text = DOC.read_text(encoding="utf-8")\n'
    '    stated, sentence = doc_model_census(text)\n'
    '    assert sentence == "answers `primary` 40 times"\n')


def test_the_real_board_node_holds_no_typed_census_and_names_the_floor_when_the_fleet_drops():
    """Clauses 3 and 4's regression rail, run at the gate where the live node is not.

    The first assertions are the ones that keep this fix from being undone by the next
    convenient edit: the real-board node must derive its expectation from the doc, must hand
    it to `fleet_reaches_census_floor` rather than comparing inline, must not compare the
    census with `==` at all, and must still assert the exact engine property. A typed number
    back in that node means it is failing on a fleet that grew rather than on a sentence the
    doc owns.

    Then the failure text, which is the only thing a reader gets at 03:00 in a nightly log:
    both numbers, the sentence verbatim, the command that re-counts, and the file to retype.

    The last leg generalises the first across the whole file, because #2814 found the same
    typed number living in a SECOND node — `test_the_census_expectation_is_parsed_out_of_the_doc_sentence`
    — which carries no `live_vault` mark and so runs at every gate: retyping the doc for a
    grown fleet turned that green node red. A typed census number compared against the doc is
    refused wherever the node is not marked `live_vault`, so only the node whose whole job is
    to measure the fleet can ever be reddened by the fleet. Since #2892 that ban reads BOTH
    spellings, because the doc's sentence no longer types an exact count and a rail matched
    to the retired spelling alone would sweep an empty set and report it as clean.
    """
    src = inspect.getsource(
        test_the_real_board_lints_clean_now_that_the_model_slot_check_is_live)
    assert "doc_model_census(DOC.read_text" in src, (
        "the real-board node stopped deriving its expectation from the doc")
    assert "fleet_reaches_census_floor(declared, floor, sentence)" in src, (
        "the real-board node no longer runs the census through the floor join, so the "
        "comparison is back inline where only a deselected node can see it")
    assert not re.search(r"len\(declared\)\s*==", src), (
        "an equality against the census count is back in the real-board node; equality is "
        "the shape that went stale on 2026-10-14, 2026-10-16 and 2026-10-17 when the fleet "
        "grew past the number the doc typed")
    assert re.search(r"set\(declared\)\s*==\s*\{\"model: primary\"\}", src), (
        "the exact-property leg left the real-board node: the floor says how many task "
        "files declare an engine, only this assertion says they all name the primary")

    parted = census_below_floor_message(
        39, 40, "answers `primary` at least 40 times or beyond")
    assert "39 task files declare a `model:`" in parted, parted
    assert "floors the census at 40" in parted, parted
    assert "'answers `primary` at least 40 times or beyond'" in parted, (
        f"the message must quote the sentence the fleet fell under, got {parted!r}")
    assert "grep -h '^model:' ~/obsidian/autonomy/*.md | wc -l" in parted, parted
    assert "retype" in parted and "no edit" in parted, (
        f"the reader must be told which file to retype and that this assertion is not it: "
        f"{parted!r}")

    # No node that the gate runs may compare a typed census number with the doc. The controls
    # first: the detector has to catch the shape in both spellings, and must NOT catch the
    # parser's own synthetic legs, or the rail would forbid the very tests that replaced the
    # pin — and a rail that only caught the retired exact spelling would be green on vacuity.
    caught = typed_census_on_doc_reads(OFFENDER_SRC)
    assert len(caught) == 1 and "at least 40 times" in caught[0], (
        f"the detector missed a typed floor compared against the doc: {caught}")
    caught_exact = typed_census_on_doc_reads(OFFENDER_SRC_EXACT)
    assert len(caught_exact) == 1 and "40 times" in caught_exact[0], (
        f"the detector lost the retired exact spelling when it widened to the floor: "
        f"{caught_exact}")
    assert typed_census_on_doc_reads(ALLOWED_SRC) == [], (
        "the detector must still allow parsing prose the node wrote itself — the number "
        "is only a stale claim when it is compared with the doc being read")

    src = Path(__file__).read_text(encoding="utf-8")
    offenders: dict[str, list[str]] = {}
    for node in ast.parse(src).body:
        if not (isinstance(node, ast.FunctionDef) and node.name.startswith("test_")):
            continue
        decs = " ".join(
            ast.get_source_segment(src, d) or "" for d in node.decorator_list)
        if "live_vault" in decs:
            continue
        body = ast.get_source_segment(src, node) or ""
        if hits := typed_census_on_doc_reads(body):
            offenders[node.name] = hits
    assert not offenders, (
        f"a typed census count is compared against the real doc in "
        f"{sorted(offenders)} — nodes the gate runs, since none is marked `live_vault`. "
        f"The count is the fleet's and the fleet grows: §#68's number went stale that way "
        f"twice. Assert the census's SHAPE here and leave the count to "
        f"`test_the_real_board_lints_clean_now_that_the_model_slot_check_is_live`: "
        f"{offenders}")


# ── #2895: DOC_MEMBERSHIP — the linter reads the doc's two membership tables ────
#
# The fleet's own membership was never one of this linter's classes, so a task file could
# land that the doc names nowhere and every check above would pass on it. Four rounds were
# spent on that gap from the wrong end (#1102, #2630/#2631, #2813, #2881): the only node that
# reconciled the two tables against the directory carries `@live_vault`, which the automod gate
# deselects (`scripts/automod/gate.py:641`), so the first thing in a day to read both sides was
# allowed to be a red suite.
#
# These nodes stay with the file's own convention — the linter is a CLI and nothing imports it,
# so every fact here comes out of a subprocess and an exit code. The parser is
# `scripts/autonomy/jobs_membership.py`, the same one both task-file writers reach on a create
# (`tests/test_autonomy_task_membership_at_filing.py`), which is the point of extracting it: the
# linter cannot hold a laxer rule than filing does.
#
# `--jobs-doc` is passed explicitly in every seeded node. Without it the check is SKIPPED for a
# non-default `--autonomy-dir`, by design — see
# `test_without_the_flag_a_fixture_directory_is_not_graded_against_the_shared_doc`.


def _membership_doc(tmp_path: Path, *, functions=(), tiers=()) -> Path:
    """A two-table membership doc in the live doc's shape.

    Which cell the ids sit in is the detail that decides whether this fixture means anything:
    the live rows are `| [Ingest](#ingest-68-30-53) | #68 #30 #53 | … |` and `| Writes durable
    state unattended | #30 #53 … |`, so the ids are in the SECOND cell of both tables and
    `jobs_membership.table_rows` reads `cells[1]`. A fixture that spelled them into cell 1
    parses as a table naming nobody — and "names nobody" is indistinguishable from "in sync" for
    any node that checks only one direction, which is the exact blind spot this class grew in.
    """
    headers = ("| Function | Jobs | What it is for |", "| Tier | Jobs | |")
    parts = []
    for hdr, ids in zip(headers, (functions, tiers)):
        rows = "".join(f"| Group {i} | #{i} | note |\n" for i in ids)
        parts.append(f"{hdr}\n|---|---|---|\n{rows}")
    d = tmp_path / "autonomy-jobs.md"
    d.write_text("\n\n".join(parts) + "\n", encoding="utf-8")
    return d


def _membership_run(tmp_path, lint_args: "Linter", doc: Path, *extra: str):
    return lint_args.run("--jobs-doc", str(doc), *extra)


def test_doc_membership_names_a_task_file_neither_table_lists(tmp_path):
    """The #2881 shape, from the linter's side: `41-….md` on disk, #41 named nowhere.

    Both table names appear in the line because the fix is one row in EACH, and a warning that
    names one sends a reader to add that one and leave the other wrong — #2881's third instance
    was precisely a job in the functions table and absent from the tier table. Naming the id is
    the other half of the value: "membership drift" without `#41` sends a person to diff the
    whole fleet by hand.
    """
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")
    lint.add("41-y.md", id=41, name="y", status="draft", frequency="daily",
             skill_name="heartbeat")
    doc = _membership_doc(tmp_path, functions=(40,), tiers=(40,))

    rc, out = _membership_run(tmp_path, lint, doc)
    hits = [ln for ln in out.splitlines() if "DOC_MEMBERSHIP" in ln]
    assert len(hits) == 2, out
    assert all("#41" in ln for ln in hits), hits
    assert any("functions table" in ln for ln in hits) and any(
        "write-authority" in ln for ln in hits), hits
    assert rc == 0, f"a doc that lags the fleet must cost a run nothing, got exit {rc}"


def test_doc_membership_names_a_row_with_no_task_file_behind_it(tmp_path):
    """The opposite direction, which is the one a filing check cannot catch by definition: the
    doc claims a job the fleet does not have (#87 #88 #89, and the three paper digests of #2630).

    The ghost rule discharges an id whose OWN row says Retired, read off the row rather than
    from a typed list — the case that forced the exemption is #36, whose membership row at
    `architecture/autonomy-jobs.md:933` says **Retired 2026-09-23** while its file sits in
    `_archived/`. The negative control below is the half that keeps the exemption honest: prose
    about somebody else's retirement must not discharge anything, or the exemption is an
    allowlist with extra steps.
    """
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")
    doc = _membership_doc(tmp_path, functions=(40, 41), tiers=(40,))

    rc, out = _membership_run(tmp_path, lint, doc)
    hits = [ln for ln in out.splitlines() if "DOC_MEMBERSHIP" in ln and "#41" in ln]
    assert len(hits) == 1, out
    assert "no task file" in hits[0] and "no Retired row" in hits[0], hits[0]

    # The discharging row's shape is #36's, at `architecture/autonomy-jobs.md:933`:
    # `| #36 | daily | the vault | **Retired 2026-09-23 (#1012)** — … |`. It starts with the ID,
    # which is what `RETIRED_MEMBERSHIP_ROW`'s `^\| #(\d+) \|` anchors on, and it sits outside
    # both membership tables — a row in a table this check reads would also NAME the id, and the
    # test would then be grading a doc that lists #41 rather than one that discharges it.
    discharged = tmp_path / "discharged.md"
    discharged.write_text(
        doc.read_text(encoding="utf-8")
        + "\n| #41 | daily | the vault | **Retired 2026-10-17** — merged into #40 |\n",
        encoding="utf-8")
    assert not [ln for ln in _membership_run(tmp_path, lint, discharged)[1].splitlines()
                if "DOC_MEMBERSHIP" in ln and "#41" in ln], (
        "a row that discharges its own id was still reported as a phantom")

    # The same words, and the same id, in a line that is not #41's own row: not a discharge.
    # Without this the exemption is an allowlist you can buy with any sentence in the doc.
    prose = tmp_path / "prose.md"
    prose.write_text(
        doc.read_text(encoding="utf-8")
        + "\nGroup 41, whose predecessor Retired in 2026, absorbs it.\n",
        encoding="utf-8")
    assert [ln for ln in _membership_run(tmp_path, lint, prose)[1].splitlines()
            if "DOC_MEMBERSHIP" in ln and "#41" in ln], (
        "prose mentioning a retirement discharged an id whose row does not say retired")


def test_doc_membership_is_the_directory_not_a_registration(tmp_path):
    """No allowlist, and no way to file a task quietly.

    This class turned on a hand-typed roster that nobody updated, so the property that decides
    whether the fix holds is this one: a file that appears in the directory is asked about on
    the NEXT run with no edit to any list, in any file, anywhere. Anything that needs
    registering is the same roster under a better name.
    """
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")
    doc = _membership_doc(tmp_path, functions=(40,), tiers=(40,))
    assert not [ln for ln in _membership_run(tmp_path, lint, doc)[1].splitlines()
                if "DOC_MEMBERSHIP" in ln], "a clean pair reported drift"

    lint.add("41-y.md", id=41, name="y", status="draft", frequency="daily",
             skill_name="heartbeat")
    hits = [ln for ln in _membership_run(tmp_path, lint, doc)[1].splitlines()
            if "DOC_MEMBERSHIP" in ln]
    assert len(hits) == 2 and all("#41" in ln for ln in hits), hits

    # A name that is not `NN-*.md` is not a fleet member, so the fleet's own `_config.md` and
    # any note dropped into the directory cannot manufacture a violation — and, symmetrically,
    # cannot hide one: `_config.md` beside a real unlisted id leaves exactly the two hits.
    (lint.autonomy_dir / "_config.md").write_text("---\ntype: note\n---\n\nx\n",
                                                  encoding="utf-8")
    (lint.autonomy_dir / "scratch.md").write_text("# scratch\n", encoding="utf-8")
    hits = [ln for ln in _membership_run(tmp_path, lint, doc)[1].splitlines()
            if "DOC_MEMBERSHIP" in ln]
    assert len(hits) == 2 and all("#41" in ln for ln in hits), hits


def test_doc_membership_reports_an_unreadable_doc_instead_of_passing(tmp_path):
    """An empty parse and a clean doc must be tellable apart from the output alone.

    `jobs_membership.table_rows` raises rather than returning no rows for exactly this reason,
    and the class surfaces both failure shapes as one reported line: a doc that is not on disk,
    and a doc whose two table headers have been reworded so the tables cannot be located. Both
    say `unchecked`, which no reader can mistake for a pass, and both are warnings, so
    `--strict` fails on them.
    """
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")

    rc, out = _membership_run(tmp_path, lint, tmp_path / "not-here.md")
    hits = [ln for ln in out.splitlines() if "DOC_MEMBERSHIP" in ln]
    assert len(hits) == 1 and "unchecked" in hits[0], out
    assert rc == 0
    assert _membership_run(tmp_path, lint, tmp_path / "not-here.md", "--strict")[0] == 2, (
        "an unchecked membership check is outside --strict, so it can pass silently")

    headerless = tmp_path / "reworded.md"
    headerless.write_text("# A doc whose tables were reworded\n\nnothing here\n",
                          encoding="utf-8")
    rc, out = _membership_run(tmp_path, lint, headerless)
    hits = [ln for ln in out.splitlines() if "DOC_MEMBERSHIP" in ln]
    assert len(hits) == 1 and "unchecked" in hits[0], out


def test_doc_depends_reports_a_dependency_claim_the_file_contradicts(tmp_path):
    """#4095 clause 4: `DOC_DEPENDS` rides out of the SAME seam as `DOC_MEMBERSHIP`, so a doc
    that lists a job correctly can still be reported for lying about its parent.

    Membership and dependency prose are different questions, and the seeded pair asks both at
    once: `41-y.md` declares `depends_on: 40`, the doc neither tables it nor states the edge —
    so one run must print TWO `DOC_MEMBERSHIP` lines (one per table) AND ONE `DOC_DEPENDS`
    line naming #41, with neither class swallowing the other. The prose is a `**#41 …**`
    passage denying the parent, which is the live #4095 shape, not a front-matter check: the
    linter already had a `depends_on`-points-at-a-parked-task rule (#870) and it stayed green
    over a doc that denied the edge existed.

    The exit-code bound is #2895's and must not move: a doc lagging the fleet is a warning
    (exit 0), `--strict` is what turns it into exit 2. What is NEW here is only that this class
    joins that same set rather than opening a second flag nobody would pass.
    """
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="up_next", frequency="daily",
             skill_name="heartbeat")
    lint.add("41-y.md", id=41, name="y", status="up_next", frequency="daily",
             skill_name="heartbeat", depends_on=40)
    doc = _membership_doc(tmp_path, functions=(40,), tiers=(40,))
    doc.write_text(
        doc.read_text(encoding="utf-8")
        + "\n**#41 backfills what #40 leaves.** It declares no `depends_on`, so nothing "
          "holds it back.\n",
        encoding="utf-8")

    rc, out = _membership_run(tmp_path, lint, doc)
    depends = [ln for ln in out.splitlines() if "DOC_DEPENDS" in ln]
    assert len(depends) == 1 and "#41" in depends[0], out
    assert "declares no `depends_on`" in depends[0], depends[0]
    assert "depends_on: 40" in depends[0], (
        f"the finding must state what the file declares, not only what the doc said: "
        f"{depends[0]}")
    membership = [ln for ln in out.splitlines() if "DOC_MEMBERSHIP" in ln]
    assert len(membership) == 2 and all("#41" in ln for ln in membership), (
        f"the two classes do not coexist — a job can be untabled AND misdescribed: {out}")
    assert rc == 0, f"a doc lagging the fleet must cost a run nothing, got exit {rc}"
    assert _membership_run(tmp_path, lint, doc, "--strict")[0] == 2, (
        "--strict did not cover the new class, so it sits outside the flag DOC_MEMBERSHIP "
        "is inside")

    matched = _membership_doc(tmp_path, functions=(40, 41), tiers=(40, 41))
    matched.write_text(
        matched.read_text(encoding="utf-8")
        + "\n**#41 backfills what #40 leaves.** It declares `depends_on: 40`, so the "
          "dependency gate is what orders it.\n",
        encoding="utf-8")
    rc_clean, out_clean = _membership_run(tmp_path, lint, matched)
    assert not [ln for ln in out_clean.splitlines()
                if "DOC_DEPENDS" in ln or "DOC_MEMBERSHIP" in ln], (
        f"a doc that tables the job and states its real edge was still reported:\n{out_clean}")
    assert rc_clean == 0, out_clean


def test_a_doc_with_unreadable_tables_is_reported_unchecked_for_its_prose_too(tmp_path):
    """The failure half of the new class, pinned because silence reads as a pass.

    The linter's membership reader returns early when the membership tables cannot be located,
    and the dependency check lives behind that return — so unless the early path says so, a doc
    with its headings reworded prints `DOC_MEMBERSHIP: unchecked` and NOTHING about
    dependencies, and a reader concluding the prose was graded would be wrong. Both classes now
    announce themselves unchecked on both failure paths: an unreadable doc, and a
    `jobs_membership.py` that will not import.

    (The reader's own name is not spelled out anywhere in this node on purpose. The node below
    that audits this file's drift nodes finds them by searching each node's source — docstring
    included — for that name, and a node that merely mentions it in prose would be drafted in
    among the ones that call it and be told to redirect a journal it never opens.)
    """
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="up_next", frequency="daily",
             skill_name="heartbeat")
    headerless = tmp_path / "reworded.md"
    headerless.write_text("# A doc whose tables were reworded\n\nnothing here\n",
                          encoding="utf-8")

    _, out = _membership_run(tmp_path, lint, headerless)
    assert "DOC_DEPENDS: unchecked" not in out, (
        "the tables' failure path was made to look like the prose ran")
    assert "DOC_MEMBERSHIP: unchecked" in out, (
        f"the pre-existing half of this bound is what the new line rides beside:\n{out}")

    linter_src = SCRIPT.read_text(encoding="utf-8")
    assert "DOC_DEPENDS: unchecked" in linter_src, (
        "the not-importable path no longer announces DOC_DEPENDS as unchecked")


def test_without_the_flag_a_fixture_directory_is_not_graded_against_the_shared_doc(tmp_path):
    """The scoping rule, pinned because it is the one thing here that could lie.

    With no `--jobs-doc` the class runs only when `--autonomy-dir` is the default fleet
    directory. Two reasons, and the second is the one a round can be burned by: `jobs_membership`
    resolves the doc relative to the tree that is RUNNING, so grading the real fleet against a
    checkout that is a day behind would report every job filed since that checkout as unlisted —
    a measurement of the worktree, not of the fleet. A test passing `--autonomy-dir tmp` is
    asking about one file's fields and has no opinion about a shared doc it did not name.
    """
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")

    rc, out = lint.run()
    assert "DOC_MEMBERSHIP" not in out, (
        "a redirected fixture directory was graded against a doc the caller never named")
    assert rc == 0
    # And it is not simply dead code: naming the doc turns the same directory into a report.
    doc = _membership_doc(tmp_path, functions=(), tiers=())
    assert any("DOC_MEMBERSHIP" in ln for ln in lint.run("--jobs-doc", str(doc))[1].splitlines())


def test_doc_membership_leaves_every_other_class_and_every_exit_code_alone(tmp_path):
    """The bound the item states outright, measured as exit codes.

    Four facts from this linter's own contract, each re-checked on a directory that ALSO carries
    membership drift, which is the only way to show the new class did not disturb the others: an
    unparseable file is exit 1, `--strict` turns structural warnings into exit 2, a bad
    `depends_on` is still named by file and upstream, and a clean run is exit 0. The one
    intentional difference is that DOC_MEMBERSHIP joins `warnings`, so it is exit 0 by itself and
    exit 2 under `--strict` — the doc is prose, and prose lagging the scheduler has never been a
    reason to fail the thing that dispatches jobs.
    """
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")
    doc = _membership_doc(tmp_path, functions=(40,), tiers=(40,))

    assert _membership_run(tmp_path, lint, doc)[0] == 0, "a clean case stopped being clean"

    lint.add("41-y.md", id=41, name="y", status="draft", frequency="daily",
             skill_name="heartbeat")
    assert _membership_run(tmp_path, lint, doc)[0] == 0
    assert _membership_run(tmp_path, lint, doc, "--strict")[0] == 2

    # A real structural violation keeps its own class, its own wording and its own code with
    # membership drift present beside it: #815's frequency vocabulary, unchanged.
    lint.add("42-z.md", id=42, name="z", status="up_next", frequency="hourly-on-the-hour",
             skill_name="heartbeat")
    rc, out = _membership_run(tmp_path, lint, doc)
    assert "hourly-on-the-hour" in out and rc == 0, out

    (lint.autonomy_dir / "43-broken.md").write_text(
        "---\ntype: autonomy\nid: [unclosed\n---\n\nx\n", encoding="utf-8")
    rc, out = _membership_run(tmp_path, lint, doc)
    assert rc == 1, f"DOC_MEMBERSHIP changed the unparseable exit code: {rc}\n{out}"
    assert "UNPARSEABLE" in out or "unparseable" in out, out


@pytest.mark.live_vault
def test_the_live_fleet_and_the_live_doc_reconcile_through_the_new_class():
    """What this round can honestly say about the real tree: the class is silent on today's
    fleet, and it is silent because #2881 hand-fixed both tables on 2026-10-17, not because the
    check skipped.

    Marked `@live_vault` for the reason the same file's own reconciling nodes are
    (`tests/test_autonomy_jobs_doc_claims.py:3349`, `:3377`): it reads `~/obsidian/autonomy`,
    which no round under test controls, so the gate deselects it and it runs under a bare
    `pytest tests/` and in the nightly. The seeded nodes above are what the gate sees — which is
    the shape this item exists to install.

    The fleet size is READ off the run and compared against the directory the run names, not
    typed into this file. The first draft asserted `"Scanned 43 task files" in out`, and 43 was
    simply how many files the fleet held on the morning #2881 hand-fixed the two tables
    (`f1cd276e`): the next task filed — WITH its two doc rows just as much as without — reddened
    this node, so it was a maintenance tripwire dressed as a check and could not tell "the fleet
    grew" apart from "the linter stopped counting". Counting the directory behind the scanner is
    the claim that survives a filing: it says the scanner saw the whole fleet, and it stays true
    whatever the fleet is. The `DOC_MEMBERSHIP` silence below is the part about the doc.
    """
    proc = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True,
                          timeout=180, cwd=str(ROOT))
    out = proc.stdout + proc.stderr
    scanned = re.search(r"^Scanned (\d+) task files in (.*)$", out, re.MULTILINE)
    assert scanned, f"the run printed no scan line this node can count:\n{out[:600]}"
    printed, scanned_dir = int(scanned.group(1)), Path(scanned.group(2).strip())
    # The same glob the scanner uses (`validate_tasks.py`: `*.md` whose name starts with
    # digits-and-a-dash), so this compares two readings of one rule and not a guess at it.
    on_disk = [p for p in scanned_dir.glob("*.md") if re.match(r"\d+-", p.name)]
    assert printed > 0, f"the directory the linter scanned came back empty: {scanned_dir}"
    assert printed == len(on_disk), (
        f"the linter counted {printed} task files while {len(on_disk)} numbered files sit in "
        f"{scanned_dir}: the count on the report is not the fleet, so the silence below proves "
        f"nothing about a fleet the scanner did not see\n{out[:400]}")
    hits = [ln for ln in out.splitlines() if "DOC_MEMBERSHIP" in ln]
    assert hits == [], "the live fleet and the live doc disagree:\n" + "\n".join(hits)


def test_the_live_doc_names_the_3012_pair_and_the_linter_reads_its_rows(tmp_path):
    """#3012 clause 5, run both ways so the class is a rail the gate can see.

    `test_the_live_fleet_and_the_live_doc_reconcile_through_the_new_class` reads the live
    board and asserts silence, and it carries `@live_vault` because that board is not the
    tree under test — which is precisely how #102 `find-all-arms-run` and #103
    `code-rules-census-weekly` stayed unlisted in BOTH membership tables for a day after
    they were filed with every gate-run node green. A silence only the nightly hears is
    not a rail. So this inverts which side is the fixture: the BOARD is seeded here (the
    two filed filenames and nothing else) and the DOC is the repo's own
    `architecture/autonomy-jobs.md`, which is a repo file rather than a vault one —
    `jobs_membership.JOBS_DOC` resolves it two levels above `scripts/autonomy/`, into the
    tree that is running, so a round's worktree doc is what gets read here.

    Silence on the real doc is one half. The other half is the mutation: that same text
    with every `#102`/`#103` token removed has to print two warnings per id, one per
    table, which is the four-line block #3012 quotes back from the Pre-Flight that found
    it. Without that second run, a row that stopped landing inside the table it is named
    for would read as success — #2631 is the record of a parse coming back clean over ids
    no row actually carried. Both runs filter to the two ids: a two-file board makes the
    doc's other 44 rows ghosts, and the ghost rule is the paired node above's subject, not
    this one's.
    """
    lint = Linter(tmp_path)
    lint.add("102-find-all-arms-run.md", id=102, name="Find-all arms run",
             status="draft", frequency="weekly", skill_name="heartbeat")
    lint.add("103-code-rules-census-weekly.md", id=103, name="Code rules census weekly",
             status="draft", frequency="weekly", skill_name="heartbeat")
    real = SCRIPT.resolve().parents[2] / "architecture" / "autonomy-jobs.md"

    def _pair(out: str) -> list[str]:
        return [ln for ln in out.splitlines()
                if "DOC_MEMBERSHIP" in ln and ("#102" in ln or "#103" in ln)]

    rc, out = _membership_run(tmp_path, lint, real)
    on_disk = len(list(lint.autonomy_dir.glob("*.md")))
    # An unchecked doc prints ONE `DOC_MEMBERSHIP: unchecked` line naming neither id, and
    # the filter below drops it — so silence would survive a doc the linter could not
    # parse at all. Exit code and scan line are what say the check ran.
    assert rc == 0, f"a doc that names the fleet must cost a run nothing, got exit {rc}"
    assert "DOC_MEMBERSHIP: unchecked" not in out, (
        f"the linter reported it could not read {real}, so the silence below is not a "
        f"verdict:\n{out[:500]}")
    scanned = re.search(r"^Scanned (\d+) task files in (.*)$", out, re.MULTILINE)
    assert scanned, f"the run printed no scan line this node can count:\n{out[:500]}"
    assert int(scanned.group(1)) == on_disk, (
        f"the run counted {scanned.group(1)} task files while {on_disk} sit in "
        f"{lint.autonomy_dir}: silence from a scan that saw no fleet is not evidence "
        "about a doc")
    assert _pair(out) == [], (
        f"a board holding 102-find-all-arms-run.md and 103-code-rules-census-weekly.md "
        f"is not named by the committed doc (exit {rc}):\n" + "\n".join(_pair(out)))

    text = real.read_text(encoding="utf-8")
    mutated = re.sub(r"#10[23]\b", "", text)
    assert mutated != text, (
        "the deletion landed on nothing, so the four warnings below would be a "
        "coincidence rather than a consequence of the rows"
    )
    doc = tmp_path / "autonomy-jobs-without-the-3012-rows.md"
    doc.write_text(mutated, encoding="utf-8")
    rc2, out2 = _membership_run(tmp_path, lint, doc)
    hits = _pair(out2)
    assert len(hits) == 4, (
        f"deleting both ids from both tables printed {len(hits)} warnings for them, not "
        f"the 4 the 2026-10-19 Pre-Flight printed for #3012 (two tables, two ids):\n"
        f"{out2[:700]}")
    for tid in ("#102", "#103"):
        named = [ln for ln in hits if tid in ln]
        assert len(named) == 2, f"{tid} should be missing from two tables, got {named}"
        assert any("functions table" in ln for ln in named) and any(
            "write-authority" in ln for ln in named), (
            f"{tid}'s warnings name only one of the two tables: {named}. #3012 is one row "
            "in EACH membership table, and a warning that names one sends a reader to add "
            "that one and leave the other wrong")


# ── #3270: DRIFT_UNCLOSED — the linter is the drift journal's reader ───────────
#
# `jobs_membership.report_at_filing` appends one row to
# `~/lloyd-data/_pipeline/arch-review/membership-drift.jsonl` the moment a CREATED task file's
# id is missing from a membership table, so the drift has a start date. Until this block the
# tree had no reader of it: `git grep -l -e membership-drift -e membership_drift` named the
# writer and two test files and nothing else, and the drift itself reached a human three times
# (#2813, #2881, #3012) only through the `@live_vault` reconciling nodes the automod gate
# deselects (`scripts/automod/gate.py:719`, `TESTS_MARK_EXPR = "not live_vault and not
# fault_injection"`). So a store whose whole subject is "someone will read this later" had no
# later reader, and the file's absence was indistinguishable from "no drift".
#
# These nodes make `scripts/autonomy/validate_tasks.py` that reader: one `DRIFT_UNCLOSED: #<id>`
# line per journal row whose id a named table still omits, carrying that row's `ts` date —
# because `ts` is the ONLY thing the journal knows that a fresh DOC_MEMBERSHIP scan does not
# (that class already prints live drift every run, at `doc_membership_warnings` below), so a
# line without the date would be a second copy of a check the linter already runs.
#
# Shape, and why it is this shape: the linter is a CLI and nothing imports it — the file's
# opening rule — but a journal a test must redirect is a value inside the process, and clause
# 3 names the seam: patch `jobs_membership.journal_path`, which `jm.report_at_filing` already
# resolves per call (`scripts/autonomy/jobs_membership.py:301`) and which
# `tests/test_autonomy_task_membership_at_filing.py:373` already patches. So the linter is
# loaded as a module here (`importlib`, with `ROOT` on `sys.path`, the
# `tests/test_autonomy_run_record.py:491` convention) and the store is redirected in that
# process. No node below carries `@live_vault`, so the gate runs every one of them, and none
# can see a row a filing between rounds happened to write.


def _load_linter():
    """`scripts/autonomy/validate_tasks.py` as a module, for the one class a subprocess cannot point at.

    The file's own rule is that the linter is tested as a CLI, because its exit code is part of
    the contract. That rule holds for every class below EXCEPT a store the caller has to
    redirect: `jobs_membership.journal_path()` is resolved inside the linter's process, so a
    seeded journal can only be handed to it by patching `jobs_membership` in the process that
    runs the check. `ROOT` goes on `sys.path` first because `validate_tasks.py` itself does
    exactly that at import, and `jm.journal_path` imports `app.paths` from there.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("validate_tasks_drift_under_test", str(SCRIPT))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _drift_row(task_id: int, tables_missing: list[str], ts: str) -> dict:
    """A journal row in the shape `jm.report_at_filing` writes (`jobs_membership.py:297-299`)."""
    return {"task_id": f"#{task_id}", "file": f"{task_id}-slug.md",
            "tables_missing": tables_missing, "doc_short_sha": "0" * 12, "ts": ts}


def _redirect_journal(tmp_path: Path, monkeypatch, *, rows=()) -> Path:
    """Point `jobs_membership.journal_path` at a fixture file holding `rows`, and return it.

    The patch is on the module, not on the linter, because that is the seam the writer uses too
    — redirecting the module is what makes ONE patch cover the reader and the writer alike. A
    `rows=()` call leaves the file uncreated, which is the normal state: task creates run about
    twice a week and the doc has been kept since #2881, so an empty store is not a fault.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts.autonomy import jobs_membership as jm

    journal = tmp_path / "arch-review" / "membership-drift.jsonl"
    if rows:
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(jm, "journal_path", lambda: journal)
    return journal


def _drift_run(lint: "Linter", doc: Path, module, capsys, *extra: str) -> tuple[int, str]:
    """One linter run in this process: its exit code and what it printed.

    In-process, and that is the whole point — `journal_path()` is resolved inside the linter, so
    a seeded store reaches the check only through a patch in the process that runs it. The CLI
    half of the contract is untouched: `module.main(argv)` is `main`'s real entry point, the
    argv is the same one the subprocess nodes pass, and the exit code comes back out of it.
    `_load_linter()` hands over a freshly executed module, so a node's patch cannot leak into a
    node that did not make one. `readouterr()` is drained first so the returned text is one run.
    """
    capsys.readouterr()
    rc = module.main(["--autonomy-dir", str(lint.autonomy_dir),
                      "--skills-dir", str(lint.skills_dir),
                      "--config", str(lint.config_path),
                      "--jobs-doc", str(doc), *extra])
    return rc, capsys.readouterr().out


def _drift_lines(out: str) -> list[str]:
    """The printed `DRIFT_UNCLOSED` lines of a run's stdout."""
    return [ln for ln in out.splitlines() if "DRIFT_UNCLOSED" in ln]


def test_a_journal_row_whose_id_no_membership_table_names_prints_one_drift_line(
        tmp_path, monkeypatch, capsys):
    """Clause 1: one line per open row, naming the id, the table(s) and the row's date.

    Two rows, deliberately differing in which tables they say are missing: #41 absent from
    BOTH, #42 absent from the functions table only — the #2881 shape, where a job landed in one
    table and not the other. Both ids sit outside the seeded doc, which names only 40, so a line
    about them can only come out of the journal and not out of this run's own scan.
    """
    _redirect_journal(tmp_path, monkeypatch, rows=[
        _drift_row(41, ["the functions table (`## The functions`)",
                        "the write-authority tier table"], "2026-10-17T12:34:56+00:00"),
        _drift_row(42, ["the functions table (`## The functions`)"],
                   "2026-10-18T09:00:00+00:00")])
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")
    doc = _membership_doc(tmp_path, functions=(40,), tiers=(40,))

    rc, out = _drift_run(lint, doc, _load_linter(), capsys)
    hits = _drift_lines(out)
    assert len(hits) == 2, f"two open rows printed {len(hits)} lines:\n{out}"
    assert all("#4" in ln for ln in hits), hits
    assert len([h for h in hits if "#41" in h]) == 1, hits
    assert len([h for h in hits if "#42" in h]) == 1, hits
    # `#41:` first, like every other warning class — a reader triages a report by its ids.
    assert hits[0].lstrip().startswith("#41:") and hits[1].lstrip().startswith("#42:"), hits

    # The date is the clause: `ts` is the journal's unique content, so a line without it is
    # DOC_MEMBERSHIP copied. `12:34:56` is asserted beside the date so a line that printed
    # today's stamp instead of the row's could not pass on the year alone.
    forty_one = hits[0]
    assert "2026-10-17" in forty_one and "12:34:56" in forty_one, forty_one
    assert "the functions table" in forty_one and "write-authority" in forty_one, forty_one
    forty_two = hits[1]
    assert "2026-10-18" in forty_two, forty_two
    assert "write-authority" not in forty_two, (
        f"a row that says only the functions table was missing named the tier table too: "
        f"{forty_two} — the fix is one row, and a line naming two sends a reader to edit a "
        f"table that is already right")

    # The count line is what says these are WARNINGS and not stray prints: two drift lines and
    # nothing else wrong with the board, so the report has to count exactly them.
    assert "2 structural warning(s):" in out, out
    assert rc == 0, f"drift a person can fix by editing a doc cost a validation run exit {rc}"


def test_a_row_closes_when_both_tables_name_the_id_and_an_absent_journal_prints_nothing(
        tmp_path, monkeypatch, capsys):
    """Clause 2: zero lines once the tables name every row's id, and zero lines with no file.

    The closing run mutates the DOC rather than the journal: a doc naming 40, 41 and 42 in both
    tables closes both rows, and the same text with every `#41` token deleted must reopen
    exactly #41 and still nothing for #42. Putting the ids on the board too would change the
    DOC_MEMBERSHIP count as well, and a passing filter could then be satisfied by the wrong
    class — so the board stays one file deep and every filter below names the class it reads.
    """
    _redirect_journal(tmp_path, monkeypatch, rows=[
        _drift_row(41, ["the functions table (`## The functions`)",
                        "the write-authority tier table"], "2026-10-17T12:34:56+00:00"),
        _drift_row(42, ["the functions table (`## The functions`)"],
                   "2026-10-18T09:00:00+00:00")])
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")
    closed_doc = _membership_doc(tmp_path, functions=(40, 41, 42), tiers=(40, 41, 42))

    rc, out = _drift_run(lint, closed_doc, _load_linter(), capsys)
    assert _drift_lines(out) == [], (
        "every journal id is named by both tables and the reader still reported drift:\n" + out)
    assert rc == 0

    # The mutation, so the silence above is a consequence of the rows and not of a reader that
    # never ran: deleting `#41` from both tables reopens #41 alone. `mutated != text` is the
    # control that keeps a regex which matched nothing from reading as a closed journal.
    text = closed_doc.read_text(encoding="utf-8")
    mutated = re.sub(r"#41\b", "", text)
    assert mutated != text, "the deletion landed on nothing, so the line below proves nothing"
    reopened = tmp_path / "autonomy-jobs-without-41.md"
    reopened.write_text(mutated, encoding="utf-8")
    _, out2 = _drift_run(lint, reopened, _load_linter(), capsys)
    hits = _drift_lines(out2)
    assert len(hits) == 1 and "#41" in hits[0], (
        f"deleting #41 from both tables printed {len(hits)} drift lines:\n{out2}")

    # No journal at all is the normal state, not a fault: the writer landed 2026-10-17 and no
    # create has reached an instrumented process since, so the store is empty on every machine
    # and on every gate run. It must print nothing and report nothing — a missing file that
    # reads as a failure would have this class muted inside a day.
    missing = tmp_path / "nowhere" / "membership-drift.jsonl"
    assert not missing.exists() and not missing.parent.exists()
    from scripts.autonomy import jobs_membership as jm
    monkeypatch.setattr(jm, "journal_path", lambda: missing)
    rc3, out3 = _drift_run(lint, closed_doc, _load_linter(), capsys)
    assert _drift_lines(out3) == [], out3
    assert "unchecked" not in out3, (
        f"an empty store was reported as an unread one:\n{out3}")
    assert "Traceback" not in out3 and rc3 == 0, out3
    assert "all task files parse" in out3, f"an absent journal did not report a clean run:\n{out3}"


def test_the_drift_lines_join_warnings_and_no_exit_rule_short_of_strict(
        tmp_path, monkeypatch, capsys):
    """Clause 4: exit 0 over a drifting journal, exit 2 under `--strict`, exit 1 still 1.

    The bound is `validate_tasks.py`'s own, stated where DOC_MEMBERSHIP joins the run: prose
    lagging the fleet by a day has never been a reason to fail a scheduler's validation, and
    `--strict`'s whole meaning is "treat structural warnings as failures". The unparseable half
    is the ordering that must not move: a journal row outranking a scheduler-invisible task
    file would send a reader off to fix a doc while the fleet silently dropped a job.
    """
    _redirect_journal(tmp_path, monkeypatch, rows=[
        _drift_row(41, ["the functions table (`## The functions`)",
                        "the write-authority tier table"], "2026-10-17T12:34:56+00:00")])
    lint = Linter(tmp_path)
    lint.add("40-x.md", id=40, name="x", status="draft", frequency="daily",
             skill_name="heartbeat")
    doc = _membership_doc(tmp_path, functions=(40,), tiers=(40,))

    linter = _load_linter()
    rc, out = _drift_run(lint, doc, linter, capsys)
    assert len(_drift_lines(out)) == 1 and rc == 0, (
        f"a drifting journal changed the exit code to {rc} without --strict:\n{out}")
    assert "1 structural warning(s):" in out, out

    rc_strict, out_strict = _drift_run(lint, doc, linter, capsys, "--strict")
    assert rc_strict == 2, (
        f"--strict did not turn a DRIFT_UNCLOSED warning into exit 2, got {rc_strict} — "
        f"DOC_MEMBERSHIP's warnings do, so this class would sit outside the flag:\n{out_strict}")
    assert len(_drift_lines(out_strict)) == 1, out_strict

    (lint.autonomy_dir / "43-broken.md").write_text(
        "---\ntype: autonomy\nid: [unclosed\n---\n\nx\n", encoding="utf-8")
    rc_unparse, out_unparse = _drift_run(lint, doc, linter, capsys)
    assert rc_unparse == 1, (
        f"an unparseable task file stopped being exit 1 with drift present: {rc_unparse}")
    assert len(_drift_lines(out_unparse)) == 1, (
        "the drift report disappeared beside an unparseable file — both are true at once")


def test_the_drift_nodes_carry_no_live_vault_mark_and_read_a_redirected_journal(
        tmp_path, monkeypatch):
    """Clause 3: the reader is graded by nodes the gate actually runs, on a redirected store.

    #3270 exists because the drift reached a human only through `@live_vault` nodes, and
    `scripts/automod/gate.py:719`'s `TESTS_MARK_EXPR = "not live_vault and not
    fault_injection"` deselects those at every gate. So the mark is the thing worth pinning
    here, read off this file's own AST rather than asserted once and left to drift.

    The containment half is the bound #2895 put on this journal — reading it from a promotion
    or rollback path would make documentation gate execution — pinned as a grep over
    `scripts/automod/`. Both commands are positive-controlled in the same node: a grep against
    a path that does not exist also returns nothing, which is the 0-hit trap the tree already
    has a rule about.
    """
    _redirect_journal(tmp_path, monkeypatch)      # this node satisfies its own redirect rule

    test_src = Path(__file__).read_text(encoding="utf-8")
    reader_calls = ("doc_membership_warnings", "_drift_run(")
    graded = [n for n in ast.parse(test_src).body
              if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")
              and any(call in (ast.get_source_segment(test_src, n) or "")
                      for call in reader_calls)]
    def _redirects_store(fn: ast.FunctionDef) -> bool:
        """Whether this node points the store somewhere: patches `journal_path`, or calls the
        helper that does. An AST walk and not a substring, because a node that merely names
        `journal_path` inside an assertion message would pass a prose check — and a check that
        passes on prose is a check that cannot fail.
        """
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Attribute) and sub.attr == "journal_path":
                return True
            if isinstance(sub, ast.Call) and getattr(sub.func, "id", "") == "_redirect_journal":
                return True
        return False

    assert len(graded) >= 3, (
        f"only {len(graded)} nodes in this file call the reader, and the clause needs the "
        "drift, closed and exit-code facts pinned by fixture-backed nodes")
    for node in graded:
        decs = " ".join(ast.get_source_segment(test_src, d) or ""
                        for d in node.decorator_list)
        assert "live_vault" not in decs, (
            f"{node.name} carries @live_vault, so the gate deselects the reader — which is the "
            "exact failure #3270 was filed for")
        assert _redirects_store(node), (
            f"{node.name} runs the reader without patching jobs_membership.journal_path, so it "
            f"grades whatever journal the machine running the gate happens to hold")

    def _git_grep(*pattern: str) -> list[str]:
        """`git grep -l` as a file list. rc 1 is git's own word for "selected nothing", which
        is what the containment assertion below IS — so only rc >= 2 or a message on stderr is
        a command that failed. A helper that asserted rc 0 here would fail the empty answer and
        could never see the strays it is looking for.
        """
        proc = subprocess.run(["git", "grep", "-l", *pattern], cwd=str(ROOT),
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode in (0, 1) and not proc.stderr.strip(), (
            f"git grep {' '.join(pattern)} did not run: rc={proc.returncode} "
            f"{proc.stderr.strip()}")
        return proc.stdout.split()

    strays = _git_grep("-e", "membership-drift", "--", "scripts/automod/")
    assert strays == [], (
        f"the drift journal is read under scripts/automod/, so a promotion or rollback path "
        f"now depends on documentation: {strays} — the bound at "
        f"tests/test_autonomy_task_membership_at_filing.py:303-305 puts the reader outside "
        f"the gate")
    hits = _git_grep("membership-drift", "--", "scripts/")
    assert any(h.endswith("validate_tasks.py") for h in hits), (
        f"the positive control for the grep above: `git grep -l membership-drift -- scripts/` "
        f"names {hits}, so no script reads the journal and the emptiness above is a dead "
        "instrument, not a bound")
    assert any(h.endswith("jobs_membership.py") for h in hits), hits

    # One more thing the redirect depends on, and it is not obvious: the linter has to hold the
    # SAME `jobs_membership` module object as the patch target. `import jobs_membership` off a
    # sys.path entry naming its directory builds a second object for the same file — and then
    # every node above reads the real journal while believing it seeded a fixture, which is a
    # test that passes by accident. `validate_tasks.py` imports it as `scripts.autonomy.…`, the
    # way both writers do, so there is exactly one object to patch.
    flat = [ln for ln in SCRIPT.read_text(encoding="utf-8").splitlines()
            if re.match(r"^\s*import jobs_membership\b", ln)]
    assert flat == [], (
        f"validate_tasks.py imports jobs_membership by bare file name ({flat}), which builds a "
        "SECOND module object for the same file — the redirect every node above depends on would "
        "then aim at the writers' copy and the reader would grade the real journal while the "
        "test believes it seeded a fixture. Measured, not theorised: with the flat import a "
        "seeded row printed zero lines. Import it as `scripts.autonomy.jobs_membership`, the way "
        "both writers do.")


# ── #3074: a path-valued skill reference is a path, and a miss on it is terminal ─
#
# The path branch of `_load_skill_content` carried the comment `# Path didn't exist
# — fall through to slug resolution below` directly above a `return None`, so the
# prose promised a retry the next statement refused to take. The no-retry rule is
# the contract — `skill_resolves` above states it and
# `test_the_skill_check_resolves_exactly_what_the_dispatch_loader_loads` pins the
# two verdicts coinciding — so the comment was the only wrong artefact, and the
# wrong artefact is what sends the next reader hunting for a fallback. These nodes
# pin the behaviour, the prose that describes it, and the way the mirroring file
# cites it. Nothing here changes dispatch.


def test_a_moved_skill_path_is_a_terminal_miss_and_never_retries_as_a_slug(
        tmp_path, monkeypatch):
    """`<tmp>/gone-skill/SKILL.md` (deleted) → None, while `gone-skill` → the body.

    One skill, spelled two ways: its slug is present in the patched skills root,
    and the path that named it is written and then removed, which is what a move
    leaves behind. A loader that retried a dead path as a slug would return the
    body for both values and the first assert is what catches it; the retry option
    #3074 explicitly rejected is therefore pinned out, not merely unimplemented.
    """
    from app import autonomy

    slug_dir = tmp_path / "obsidian" / "skills" / "gone-skill"
    slug_dir.mkdir(parents=True)
    body = "# gone skill\n"
    (slug_dir / "SKILL.md").write_text(body, encoding="utf-8")
    dead_path = tmp_path / "moved-away" / "gone-skill" / "SKILL.md"
    dead_path.parent.mkdir(parents=True)
    dead_path.write_text(body, encoding="utf-8")
    dead_path.unlink()

    # The skills root is `vault_root() / "skills"` since #3403, so the fixture is handed
    # over by its override name rather than by patching `Path.home()` — the same override a
    # sandboxed bench trial sets, which is what makes this node read as the real seam.
    monkeypatch.setenv("LLOYD_VAULT_ROOT", str(tmp_path / "obsidian"))

    assert autonomy._load_skill_content(str(dead_path)) is None, (
        "a path miss is no longer terminal: the path branch resolved a value that "
        "names a file which does not exist")
    assert autonomy._load_skill_content("gone-skill") == body, (
        "the slug branch must still find the same skill by name")


def test_no_prose_inside_the_loader_promises_a_slug_retry_for_a_path_miss():
    """The item's verify-after command, as a node: no `fall…` inside the loader.

    Read through `inspect.getsource` of the live function rather than a line range,
    so the guard follows the function when it moves and cannot be satisfied by an
    edit somewhere else in the file. It asserts three things: no sentence in the
    function offers a fall-through at all; the docstring says a path value is a path
    and nothing else and that a miss is terminal; and the comment over the path
    branch's `return None` says the same while that branch still ends in `return
    None` — a comment that merely stopped lying, next to a branch that had grown the
    retry, would still fail here.
    """
    from app import autonomy

    src = inspect.getsource(autonomy._load_skill_content)
    assert re.search(r"\bfall", src, re.IGNORECASE) is None, (
        "a sentence inside _load_skill_content offers a fall-through again — that "
        f"promise is what #3074 was filed over:\n{src}")

    defs = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef)]
    assert defs, f"no function definition parsed out of:\n{src}"
    doc = ast.get_docstring(defs[0]) or ""
    assert "path and nothing else" in doc, (
        f"the docstring must say a path value is a path and nothing else: {doc!r}")
    assert "terminal" in doc.lower(), (
        f"the docstring must say a miss on a path is terminal: {doc!r}")

    lines = src.splitlines()
    guard = next((i for i, ln in enumerate(lines) if '"/" in skill_name' in ln), None)
    assert guard is not None, f"the path/slug guard is gone from the loader:\n{src}"
    slug_start = next((i for i in range(guard + 1, len(lines))
                       if "obsidian" in lines[i]), None)
    assert slug_start is not None, f"the slug branch is gone from the loader:\n{src}"
    branch = lines[guard:slug_start]
    comments = " ".join(ln.strip() for ln in branch if ln.strip().startswith("#"))
    assert "terminal" in comments.lower(), (
        f"the comment over the path miss must say the miss is terminal, not stay "
        f"silent about it: {branch}")
    code = [ln.strip() for ln in branch
            if ln.strip() and not ln.strip().startswith("#")]
    assert code[-1] == "return None", (
        f"the path branch must end by returning None rather than reaching the slug "
        f"branch: {code}")


def test_the_linter_names_the_loader_instead_of_citing_its_line_numbers():
    """The mirroring file cites the symbol, because a bare number silently rots.

    `(:894)` and `(:883-891)` were true of a root-level `autonomy.py`; the move into
    `app/` (`f9863c64`) left them ~1900 lines short of the function they named, and
    nothing graded a code comment's line refs, so they sat there reading like
    instructions. The two sites that describe skill resolution now name
    `_load_skill_content`, and the vacuity guard below is what stops this node
    passing because a rename deleted the text it was looking at.
    """
    from scripts.autonomy import validate_tasks as vt

    text = SCRIPT.read_text(encoding="utf-8")
    lines = text.splitlines()
    anchor = next((i for i, ln in enumerate(lines)
                   if ln.startswith("DEFAULT_SKILLS_DIR")), None)
    assert anchor is not None, (
        "DEFAULT_SKILLS_DIR is gone, so the comment that mirrors the loader's skills "
        "root has nothing left to sit above")
    top = anchor
    while top > 0 and lines[top - 1].lstrip().startswith("#"):
        top -= 1
    skills_root_comment = "\n".join(lines[top:anchor])
    assert "_load_skill_content" in skills_root_comment, (
        f"the skills-root comment no longer names the loader it mirrors: "
        f"{skills_root_comment!r}")
    assert re.search(r"\(:\d", skills_root_comment) is None, (
        f"the skills-root comment cites a bare line number again: "
        f"{skills_root_comment!r}")

    defs = [n for n in ast.parse(inspect.getsource(vt.skill_resolves)).body
            if isinstance(n, ast.FunctionDef)]
    assert defs, "skill_resolves no longer parses as a function"
    doc = ast.get_docstring(defs[0]) or ""
    assert "_load_skill_content" in doc, (
        f"skill_resolves' docstring no longer names the loader it mirrors: {doc!r}")
    assert re.search(r"\(:\d", doc) is None, (
        f"skill_resolves' docstring cites bare line numbers again: {doc!r}")

    assert ":894" not in text and ":883-891" not in text, (
        "one of the two pre-app/ line numbers is back in "
        f"{SCRIPT.relative_to(ROOT)}: "
        f"{[ln for ln in lines if ':894' in ln or ':883-891' in ln]}")


# ── #3746: #108 Solidcraft Repo Sync is rowed, and its drift row closes ────────
#
# #108 arrived at 19:53Z on 2026-11-03 by an agent `Write` rather than the
# `autonomy_write_task` route, so no commit named it as it was filed: the filing guard
# appended two `membership-drift.jsonl` rows and the linter began printing two
# `DOC_MEMBERSHIP` lines for it, while the two `@live_vault` reconciling nodes above —
# deselected by the gate — were the only checks that could see it. The pair below closes
# both halves: the committed doc names it in both tables and takes the journal row back,
# and the live board prints no line naming it while still counting the whole fleet.


def test_the_committed_doc_rows_108_in_both_tables_and_closes_its_drift_row(tmp_path):
    """#3746 clauses 1-4 as one linter run the gate can see, plus the mutation and the close.

    The BOARD is seeded (one file, `108-solidcraft-repo-sync.md`, its real id, name,
    `status: up_next`, `frequency: daily` and `skill_name`), and the DOC is the repo's own
    `architecture/autonomy-jobs.md` — a tracked repo file, so a round's worktree doc is what
    gets graded here and the gate's selection runs this node. It is the #3012 shape, chosen
    because a silence only the nightly hears is not a rail: #102/#103 and then #107 each sat
    unrowed for hours with every gate-run node green.

    Two directions are asserted, because either one alone passes vacuously. With the
    committed doc: no `DOC_MEMBERSHIP` or `DRIFT_UNCLOSED` line names #108, the doc parsed
    (an `unchecked` line names no id and would slip past that filter), and the scan line
    counted the seeded file. With every `#108` token deleted from that same text: exactly
    two warnings, one per membership table — the pair #3746 was filed from.

    The drift half cannot be read off a live run here: `drift_journal_warnings` resolves its
    store through `app.paths.PIPELINE_DIR`, anchored to the tree the import came from, so
    from any automod worktree it reads the worktree's own empty `.lloyd-data/_pipeline/`
    (`scripts/autonomy/validate_tasks.py:415-421`) and prints nothing either way. So the row
    is SEEDED here, in the writer's own shape with the two table names read from
    `jobs_membership.TABLES` and the `ts` and `doc_short_sha` of the real
    `~/lloyd-data/_pipeline/arch-review/membership-drift.jsonl` rows #108's create wrote
    (2026-11-03T19:52:51.930471+00:00, doc b77b6b9cc904). Against the mutated doc that row
    is still open — one line, naming #108 — and against the committed doc it is closed,
    which is the close `drift_closed_since` (`:363`) performs and the thing the nightly will
    see happen in the live journal after this lands.
    """
    from scripts.autonomy import jobs_membership as jm
    from scripts.autonomy import validate_tasks as vt

    lint = Linter(tmp_path)
    lint.add("108-solidcraft-repo-sync.md", id=108, name="Solidcraft Repo Sync",
             status="up_next", frequency="daily", skill_name="solidcraft-repo-sync")
    real = SCRIPT.resolve().parents[2] / "architecture" / "autonomy-jobs.md"

    def _naming_108(out: str) -> list[str]:
        return [ln for ln in out.splitlines()
                if "#108" in ln and ("DOC_MEMBERSHIP" in ln or "DRIFT_UNCLOSED" in ln)]

    rc, out = _membership_run(tmp_path, lint, real)
    assert rc == 0, f"naming a fleet member must cost a run nothing, got exit {rc}:\n{out[:500]}"
    assert "DOC_MEMBERSHIP: unchecked" not in out, (
        f"the linter could not read {real}, so the silence below is not a verdict:\n{out[:500]}")
    scanned = re.search(r"^Scanned (\d+) task files in (.*)$", out, re.MULTILINE)
    assert scanned, f"the run printed no scan line this node can count:\n{out[:500]}"
    on_disk = len(list(lint.autonomy_dir.glob("*.md")))
    assert int(scanned.group(1)) == on_disk, (
        f"the run counted {scanned.group(1)} task files while {on_disk} sit in "
        f"{lint.autonomy_dir}: silence from a scan that saw no fleet says nothing about a doc")
    assert _naming_108(out) == [], (
        "a board holding 108-solidcraft-repo-sync.md is not fully rowed in the committed "
        "doc:\n" + "\n".join(_naming_108(out)))

    text = real.read_text(encoding="utf-8")
    mutated = re.sub(r"#108\b", "", text)
    assert mutated != text, (
        "the deletion landed on nothing, so the two warnings below would be a coincidence "
        "rather than a consequence of the rows this round added")
    doc = tmp_path / "autonomy-jobs-without-the-108-rows.md"
    doc.write_text(mutated, encoding="utf-8")
    rc2, out2 = _membership_run(tmp_path, lint, doc)
    hits = _naming_108(out2)
    assert len(hits) == 2, (
        f"deleting #108 from the committed doc printed {len(hits)} warnings for it, not the "
        f"2 the 2026-11-03 filing printed (one per membership table):\n{out2[:700]}")
    assert any("functions table" in ln for ln in hits) and any(
        "write-authority" in ln for ln in hits), (
        f"#108's warnings name only one of the two tables: {hits}. #3746 is one row in EACH, "
        "and a warning that names one sends a reader to add that one and leave the other wrong")

    row = {"task_id": "#108", "file": "108-solidcraft-repo-sync.md",
           "tables_missing": [name for name, _header in jm.TABLES],
           "doc_short_sha": "b77b6b9cc904",
           "ts": "2026-11-03T19:52:51.930471+00:00"}
    journal = tmp_path / "membership-drift.jsonl"
    journal.write_text(json.dumps(row) + "\n", encoding="utf-8")
    still_open = vt.drift_journal_warnings(doc, journal=journal)
    assert len(still_open) == 1 and "#108" in still_open[0] and "DRIFT_UNCLOSED" in still_open[0], (
        f"the seeded row did not read as open against a doc with its rows deleted: {still_open}")
    assert vt.drift_journal_warnings(real, journal=journal) == [], (
        "the committed doc did not take #108's drift row back — `drift_closed_since` re-reads "
        "both tables per row, so an open line here means one of the two rows is missing or "
        "sits outside the table the row names")


@pytest.mark.live_vault
def test_the_live_board_prints_no_line_naming_108_while_counting_the_whole_fleet():
    """The acceptance check as written, run over the real board — fleet size READ, never typed.

    `@live_vault` for the reason its two siblings above carry it: `~/obsidian/autonomy` is
    not the tree under test, so the gate deselects this and the nightly and a bare
    `pytest tests/` run it. What the gate grades is the seeded node above.

    Two warnings, named so a reader who sees this red knows which side moved. It is silent on
    #107, the other live unrowed file, because #3738 owns that id's rows and was aborted
    before landing — the fleet-wide siblings at `:1537` and `:1579` are red on it, and this
    node deliberately asserts about #108 alone rather than pretending to the whole board.
    `cwd=ROOT` is the tree this file lives in, so the drift store it reads is that tree's:
    from `~/lloyd` (the nightly, and any human) it is `~/lloyd-data/_pipeline/`, where the two
    `DRIFT_UNCLOSED` lines #108's create wrote are observable, and from an automod worktree it
    is the worktree's empty `.lloyd-data/_pipeline/` and prints nothing either way. The seeded
    node above is therefore the pin for the close; this one is the pin for the board and the
    count.
    """
    proc = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True,
                          timeout=180, cwd=str(ROOT))
    out = proc.stdout + proc.stderr
    scanned = re.search(r"^Scanned (\d+) task files in (.*)$", out, re.MULTILINE)
    assert scanned, f"the run printed no scan line this node can count:\n{out[:600]}"
    printed, scanned_dir = int(scanned.group(1)), Path(scanned.group(2).strip())
    on_disk = [p for p in scanned_dir.glob("*.md") if re.match(r"\d+-", p.name)]
    assert printed > 0, f"the directory the linter scanned came back empty: {scanned_dir}"
    assert printed == len(on_disk), (
        f"the linter counted {printed} task files while {len(on_disk)} numbered files sit in "
        f"{scanned_dir}: the count on the report is not the fleet, so the silence below proves "
        f"nothing about a fleet the scanner did not see\n{out[:400]}")
    assert "DOC_MEMBERSHIP: unchecked" not in out, (
        f"the membership check reported it could not read its doc, so the silence below is "
        f"not a verdict:\n{out[:400]}")
    hits = [ln for ln in out.splitlines()
            if "#108" in ln and ("DOC_MEMBERSHIP" in ln or "DRIFT_UNCLOSED" in ln)]
    assert hits == [], (
        "#108 is still missing from a membership table, or its filing drift is still open "
        "after #3746 rowed it:\n" + "\n".join(hits))


# ── #4564: UPSTREAM_NO_ARTIFACT — a live producer that declares nothing to weigh ──
#
# `app.autonomy._cap_out_gap` opens with `if not task.get("output_artifact"): return None, {}`
# — its own comment is `# nothing to weigh: untouched` — so a run that stops at its turn cap in
# a task declaring no artifact is recorded `success` on any non-empty terminal text. That is
# `run_39_20261030_080034`: 91 turns, neither declared section landed, `status: success`,
# `failure_count: 0`, which is also why no cooldown armed. `_consumer_redrive` and
# `_upstream_artifact_on_disk` bail on the same missing declaration ("A producer that declares
# no artifact hands its consumer nothing to re-consume"), so one empty field costs the failure
# verdict AND the retry.
#
# The check keys on `depends_on` edges, not on a group in `architecture/autonomy-jobs.md`.
# Measured 2026-11-25: 4 of the 53 numbered task files declare the field (38, 39, 40, 42), and
# the ids a live `depends_on` names are 24, 38, 39, 40, 42, 48, 56, 57, 58, 81 — so three
# producers the item's §Distil framing never named (#24, #48, #81) were unbound all along,
# while three it did name (#47, #54, #83) are leaves whose gap certifies nothing downstream.

#: Every chain member below is a `daily` job with a skill the dispatcher can load, so no node
#: here is ever red for a class other than the one it names. `skill_name` is passed at each
#: call, not from here, so a reader sees the field the scheduler demands on the line itself.
CHAIN = {"frequency": "daily"}


def test_a_live_producer_with_no_declared_artifact_names_itself_and_its_dependent(tmp_path):
    """Clause 1: one line, naming the producer's id and the dependent that points at it.

    The live shape is #24 → #48: `48-entity-resolution-sweep.md:5` and
    `98-retag-untagged-facts.md:6` both declare `depends_on: 24` while #24 declares no
    `output_artifact`.

    The hole is walked, just not by this item's own group. #24's run of 2026-11-24 stopped
    at its turn cap at 76 iterations and was still recorded `success`, so both jobs waiting
    on it had their day certified by a run that finished nothing. #24 is written here the way
    it really is (`in_progress`, `6x-daily` + `runs_per_day: 6`) so the warning block carries
    this class and nothing else.
    """
    lint = Linter(tmp_path)
    lint.add("24-data-pipeline.md", id=24, name="Data Pipeline", status="in_progress",
             frequency="6x-daily", runs_per_day=6, skill_name="heartbeat")
    lint.add("48-entity-resolution-sweep.md", id=48, name="Entity Resolution Sweep",
             status="up_next", skill_name="heartbeat", depends_on=24, **CHAIN)

    code, out = lint.run()

    assert code == 0, "a missing declaration is an advisory; the default exit code must not move"
    lines = [ln for ln in out.splitlines() if "UPSTREAM_NO_ARTIFACT" in ln]
    assert len(lines) == 1, out
    assert ("24-data-pipeline.md: UPSTREAM_NO_ARTIFACT: #24 declares no `output_artifact`"
            in lines[0]), lines[0]
    assert "48-entity-resolution-sweep.md names it in `depends_on`" in lines[0], lines[0]
    assert "_cap_out_gap" in lines[0], (
        f"the line must say which guard is disabled, not just that a field is empty: {lines[0]}")


def test_one_producer_named_by_two_dependents_earns_one_line_naming_both(tmp_path):
    """#56's real shape: two dependents, one gap. The count is producers, not edges.

    `51-conversation-relation-linking.md:5` and `57-nightly-trajectory-mining.md:5` both say
    `depends_on: 56`, so an edge-per-line report would print #56 twice and make the fleet look
    worse than it is; clause 2's bound ("the warning's count is the number of real producers")
    is what this pins. Both dependents are named so a reader can see which two jobs a capped
    run of #56 certified for free.
    """
    lint = Linter(tmp_path)
    lint.add("56-nightly-trajectory-extraction.md", id=56, name="Trajectory Extraction",
             status="up_next", skill_name="heartbeat", **CHAIN)
    lint.add("51-conversation-relation-linking.md", id=51, name="Relation Linking",
             status="up_next", skill_name="heartbeat", depends_on=56, **CHAIN)
    lint.add("57-nightly-trajectory-mining.md", id=57, name="Trajectory Mining",
             status="up_next", skill_name="heartbeat", depends_on=56, **CHAIN)

    out = lint.run()[1]
    lines = [ln for ln in out.splitlines() if "UPSTREAM_NO_ARTIFACT" in ln]

    assert len(lines) == 1, f"one gap printed twice: {lines}"
    assert "51-conversation-relation-linking.md" in lines[0], lines[0]
    assert "57-nightly-trajectory-mining.md" in lines[0], lines[0]
    assert "name it in `depends_on`" in lines[0], (
        f"two dependents take a plural verb, one takes a singular — the line has to read "
        f"true either way: {lines[0]}")


def test_a_producer_that_declares_an_output_artifact_earns_no_warning(tmp_path):
    """Clause 2's first half: the declaration is the fix, so a declared producer is clean.

    This is the #56 half of the item landed as a fixture: the dated trajectory file
    `_pipeline/trajectories/{date}.jsonl` already exists one-per-run, so declaring it is the
    whole repair. Nothing else about the chain changes between this node and the two above,
    which is what makes the assertion a test rather than a tautology.
    """
    lint = Linter(tmp_path)
    lint.add("56-nightly-trajectory-extraction.md", id=56, name="Trajectory Extraction",
             status="up_next", skill_name="heartbeat",
             output_artifact="/home/alansrobotlab/lloyd-data/_pipeline/trajectories/{date}.jsonl",
             **CHAIN)
    lint.add("51-conversation-relation-linking.md", id=51, name="Relation Linking",
             status="up_next", skill_name="heartbeat", depends_on=56, **CHAIN)
    lint.add("57-nightly-trajectory-mining.md", id=57, name="Trajectory Mining",
             status="up_next", skill_name="heartbeat", depends_on=56, **CHAIN)

    plain_code, plain_out = lint.run()
    strict_code, strict_out = lint.run("--strict")

    assert "UPSTREAM_NO_ARTIFACT" not in plain_out, plain_out
    assert "structural warning" not in plain_out, plain_out
    assert plain_code == 0
    assert strict_code == 0, strict_out


def test_an_empty_output_artifact_declaration_counts_as_no_declaration(tmp_path):
    """`output_artifact: ""` is the same hole as no key, because the guard reads it the same way.

    `_cap_out_gap` tests `if not task.get("output_artifact")` and `_consumer_redrive` tests
    `not str(... or "").strip()`, so an empty or `null` value takes the same early return as a
    missing key. A linter that only asked whether the KEY was present would wave through a file
    that opted out in the one syntax a hand-edit produces.
    """
    for arm, value in enumerate(('""', "null")):
        root = tmp_path / f"arm{arm}"
        root.mkdir()
        lint = Linter(root)
        lint.add("24-data-pipeline.md", id=24, name="Data Pipeline", status="in_progress",
                 frequency="6x-daily", runs_per_day=6, skill_name="heartbeat",
                 output_artifact=value)
        lint.add("48-entity-resolution-sweep.md", id=48, name="Entity Resolution Sweep",
                 status="up_next", skill_name="heartbeat", depends_on=24, **CHAIN)

        out = lint.run()[1]
        assert "UPSTREAM_NO_ARTIFACT" in out, f"output_artifact: {value} read as a declaration"
        assert "#24 declares no `output_artifact`" in out, out


def test_a_leaf_that_nobody_depends_on_stays_quiet_however_empty_its_fields(tmp_path):
    """Clause 2's second half: the graph, not the field, is what makes a gap worth printing.

    Three live leaf jobs with no `output_artifact` at all: a leaf's capped run mislabels only
    its own outcome and holds no dependent, so warning here is the noise that would get this
    class muted. #47, #54 and #83 are the live trio of this item's six that are upstream of
    nothing — #47's declarations are the memory files it rewrites every run, which is exactly
    why its ruling is a design answer and is owed rather than guessed here.
    """
    lint = Linter(tmp_path)
    lint.add("40-producer.md", id=40, name="Config Application", status="up_next",
             skill_name="heartbeat", output_artifact="/tmp/learnings-{date}.md", **CHAIN)
    lint.add("47-dream-consolidation.md", id=47, name="Dream Consolidation",
             status="up_next", skill_name="heartbeat", depends_on=40, **CHAIN)
    lint.add("54-cross-domain-synthesis.md", id=54, name="Cross-Domain Synthesis",
             status="up_next", skill_name="heartbeat", **CHAIN)
    lint.add("83-nightly-skills-management.md", id=83, name="Skills Management",
             status="up_next", skill_name="heartbeat", **CHAIN)

    plain_code, plain_out = lint.run()
    strict_code, strict_out = lint.run("--strict")

    assert "UPSTREAM_NO_ARTIFACT" not in plain_out, plain_out
    for leaf in ("47-", "54-", "83-"):
        assert f"{leaf}" not in plain_out.split("structural warning")[-1], (
            f"a leaf was named in the warning block: {plain_out}")
    assert plain_code == 0
    assert strict_code == 0, strict_out


def test_the_warning_count_is_the_number_of_undeclared_producers(tmp_path):
    """The count is the bound clause 2 states: two undeclared producers, two lines, seven files.

    A per-file or per-edge count would make the fleet look bigger than it is and get this class
    ignored; the number over the real board is legible only if one line means one gap. That
    number is ZERO as of 2026-11-29 — the ten producers a live `depends_on` points at all
    declare, the last two (#57, #58) closing under #4693 — and it is pinned there by
    `test_the_real_board_lints_clean_now_that_the_model_slot_check_is_live`'s
    `owed: set[str] = set()` with `assert blamed <= owed`, plus the acceptance-check asserts in
    `test_the_last_two_undeclared_producers_now_name_a_file_the_engine_can_weigh`, since a seeded
    count like this one can never show the class emptying. The two seeded producers stay named and the three that stay quiet are
    each quiet for a different reason: #38 declares its artifact, #39 and #90 are named by
    nobody.
    """
    lint = Linter(tmp_path)
    lint.add("24-data-pipeline.md", id=24, name="Data Pipeline", status="up_next",
             skill_name="heartbeat", **CHAIN)
    lint.add("98-retag-untagged-facts.md", id=98, name="Retag Untagged Facts",
             status="up_next", skill_name="heartbeat", depends_on=24, **CHAIN)
    lint.add("38-signals.md", id=38, name="Signals", status="up_next",
             skill_name="heartbeat", output_artifact="/tmp/signals-latest.md", **CHAIN)
    lint.add("39-write.md", id=39, name="Knowledge Write", status="up_next",
             skill_name="heartbeat", depends_on=38, **CHAIN)
    lint.add("48-sweep.md", id=48, name="Entity Resolution Sweep", status="up_next",
             skill_name="heartbeat", **CHAIN)
    lint.add("74-classifier.md", id=74, name="KG Mention Classifier", status="up_next",
             skill_name="heartbeat", depends_on=48, **CHAIN)
    lint.add("90-leaf.md", id=90, name="Corpus Shape Trend", status="up_next",
             skill_name="heartbeat", **CHAIN)

    out = lint.run()[1]
    lines = [ln for ln in out.splitlines() if "UPSTREAM_NO_ARTIFACT" in ln]

    assert len(lines) == 2, f"expected #24 and #48, got: {lines}"
    assert any("#24 declares" in ln for ln in lines), lines
    assert any("#48 declares" in ln for ln in lines), lines
    assert "39-write.md" not in "".join(lines), (
        "#39 is a leaf; its own missing declaration is nobody's business")
    assert "38-signals.md" not in "".join(lines), "a declared producer is clean"


def test_a_parked_producer_and_a_parked_dependent_each_earn_no_line(tmp_path):
    """Live on both ends, because the two parked halves are already reported, or inert.

    Parked producer: `depends_on 1 but #1 is status=paused` (#870) already names that file, and
    a producer that does not dispatch cannot certify a capped day for anybody. Parked
    dependent: the edge holds nothing up today, and re-arming it re-arms this warning. A check
    that warned on both would fire on every parked chain on the board, which is how a warning
    class earns a `grep -v`.
    """
    lint = Linter(tmp_path)
    lint.add("1-parked-producer.md", id=1, name="Parked Producer", status="paused",
             skill_name="heartbeat", **CHAIN)
    lint.add("2-dependent.md", id=2, name="Dependent", status="up_next",
             skill_name="heartbeat", depends_on=1, **CHAIN)
    lint.add("56-live-producer.md", id=56, name="Live Producer", status="up_next",
             skill_name="heartbeat", **CHAIN)
    lint.add("57-draft-dependent.md", id=57, name="Draft Dependent", status="draft",
             skill_name="heartbeat", depends_on=56, **CHAIN)

    out = lint.run()[1]

    assert "1-parked-producer.md: UPSTREAM_NO_ARTIFACT" not in out, out
    assert "56-live-producer.md: UPSTREAM_NO_ARTIFACT" not in out, out
    assert "2-dependent.md: depends_on 1 but #1 is status=paused" in out, (
        f"the pre-existing parked-upstream class must still fire beside the new one: {out}")


def test_the_new_class_joins_warnings_and_moves_no_exit_code_without_strict(tmp_path):
    """Clause 3, on the DOC_MEMBERSHIP precedent: one fixture, both flags, the declaration as
    the only variable.

    Undeclared producer + dependent: default run exits 0 and prints the line; `--strict` exits
    2, because that flag's whole meaning is "treat structural warnings as failures". Declared
    producer: both exit 0. A check that failed the default run would be the dormant-kill failure
    mode this file's docstring exists to prevent — the 2026-05-28 bulk edit that
    dormant-killed ~85% of the autonomy system is the reason a warning class may never become
    an exit rule on its own say-so, and `validate_tasks.py`'s own DOC_MEMBERSHIP note spells out
    that a structural advisory "joins `warnings`, never the exit rules".
    """
    def board(declares: bool):
        root = tmp_path / ("declared" if declares else "undeclared")
        root.mkdir()
        lint = Linter(root)
        lint.add("24-data-pipeline.md", id=24, name="Data Pipeline", status="up_next",
                 skill_name="heartbeat", **CHAIN)
        lint.add("48-entity-resolution-sweep.md", id=48, name="Entity Resolution Sweep",
                 status="up_next", skill_name="heartbeat", depends_on=24, **CHAIN)
        if declares:
            (lint.autonomy_dir / "24-data-pipeline.md").write_text(
                (lint.autonomy_dir / "24-data-pipeline.md").read_text(encoding="utf-8")
                .replace("skill_name: heartbeat",
                         "skill_name: heartbeat\n"
                         "output_artifact: /tmp/pipeline-{date}.md"),
                encoding="utf-8")
        return lint

    undeclared = board(False)
    declared = board(True)

    plain_code, plain_out = undeclared.run()
    assert plain_code == 0, f"the class moved the default exit code: {plain_out}"
    assert "UPSTREAM_NO_ARTIFACT" in plain_out, plain_out
    assert "1 structural warning" in plain_out, plain_out
    assert undeclared.run("--strict")[0] == 2, "--strict does not cover the new class"

    declared_code, declared_out = declared.run()
    assert declared_code == 0, declared_out
    assert "UPSTREAM_NO_ARTIFACT" not in declared_out, declared_out
    assert declared.run("--strict")[0] == 0, (
        "a board whose producers declare their artifacts must be clean under --strict too")


# ──── #4693: the last two UPSTREAM_NO_ARTIFACT producers declare, one of them a file that ────
# ──── does not exist until the next pass writes it                                     ────
#
# #4564 owned the ruling on the five producers a live `depends_on` pointed at, and closed with
# 57 and 58 undecided. A closed item is not an owner, so this pass settles those two. The pair
# is deliberately asymmetric, which is the part a reader must not smooth over:
#
#   #58 declares `.../_pipeline/skills/consolidation-{date}.md`, which the run ALREADY writes.
#         Measured 2026-11-29: `consolidation-2026-11-28.md`, 12,293 B, mtime 2026-11-28
#         03:23:54 -0800 (11:23:54Z), an unbroken daily series back to 2026-09-26. It declares no
#         `artifact_complete_marker`: the report's front matter is `type`/`task`/`date`/
#         `generated`/`skipped_by_verdict`, its one line beginning `status` is prose at :110, and
#         the string `complete` occurs 0 times — the `48-entity-resolution-sweep.md` position.
#   #57 writes NO single dated file. Its per-run output is the fan-out
#         `candidates/candidate-<key>-<YYYYMMDD>.md` (one file per pattern key, so no `{date}`
#         template names it: 79 candidate files on disk 2026-11-29, exactly one dated 20261128),
#         `candidates/INDEX.md` (skipped by a zero-candidate pass, and
#         `scripts/rebuild-skill-candidates-index.py` is a second writer) and
#         `reviews/verdicts.jsonl` (appended to by `scripts/skill_verdicts.py` and
#         `scripts/extract-trajectories.py` as well). The last two pass a bytes+mtime test on
#         ANOTHER task's write, which is worse than nothing. So its skill procedure gained a step
#         5, and until that pass runs the declared path names no file at all.
#
# Which is the seam the second node below sits on: the linter clears the class on the DECLARATION
# (`validate_tasks.py:405` tests non-nullish only), while the engine's `_declared_artifact_evidence`
# (`app/autonomy.py:4144`) additionally requires >=512 B and an mtime at or after run start. A
# silent class is therefore not yet a weighted verdict.

ARTIFACT_ROOT = Path.home() / "lloyd-data" / "_pipeline" / "skills"
SKILL_PROCEDURE = Path.home() / "obsidian" / "skills" / "trajectory-skill-mining" / "SKILL.md"
SKILL_RUN_SUMMARY = SKILL_PROCEDURE.parent / "run-summary.md"


def _live_note(name: str) -> tuple[dict, str, str]:
    """A live task note as (front matter, body, front matter as TEXT).

    The text matters as well as the parsed mapping: `output_artifact` is asserted against the
    line the engine's own reader would see, so a value that got re-flowed, quoted or commented
    out cannot pass here while resolving to nothing downstream.
    """
    text = (Path.home() / "obsidian" / "autonomy" / name).read_text(encoding="utf-8")
    head, _, body = text.partition("---\n")[2].partition("---\n")
    return (yaml.safe_load(head) or {}), body, head


def _fm_line(head_text: str, key: str) -> str | None:
    """One top-level front-matter line's value, read as TEXT rather than through YAML."""
    for ln in head_text.splitlines():
        if ln.startswith(key + ":"):
            return ln.split(":", 1)[1].strip().strip("'\"")
    return None


@live_vault
def test_the_last_two_undeclared_producers_now_name_a_file_the_engine_can_weigh():
    """Clauses 1-4 over the real board: both declare, and #58's file is already there to weigh.

    `@live_vault` for the reason its siblings above carry it: this reads `~/obsidian/autonomy`,
    `~/lloyd-data/_pipeline/skills` and `~/obsidian/skills/trajectory-skill-mining/`, none of
    which is the tree under test, so the gate deselects it and a bare `pytest tests/` and the
    nightly run it. The seeded node after this one pins the mechanism it merely observes.

    #58: the template must resolve to bytes. Its `last_run` is
    `2026-11-28T11:24:08.936660+00:00`, whose date half is 2026-11-28, and
    `consolidation-2026-11-28.md` measured 12,293 B at mtime 11:23:54Z — inside that run. Only
    existence and size are asserted: the engine's second question is mtime at or after *run
    start*, a value no note front matter records, so the next pass's verdict is an owed check and
    not something this node can re-derive.

    #57: a declaration plus an instruction, never a file. `mining-<date>.md` did not exist when
    this was written, and asserting its ABSENCE would go red the first night the fix works. What
    is pinned is that the note says the instruction landed this pass and that the first binding
    run is the next scheduled one, and that the procedure the run is actually handed tells it to
    write the file on every pass, the empty ones included.
    """
    fm58, body58, head58 = _live_note("58-nightly-skill-consolidation.md")
    declared58 = _fm_line(head58, "output_artifact") or ""
    assert declared58.endswith("skills/consolidation-{date}.md"), (
        f"clause 1: #58 declares {declared58!r}, not the consolidation series")
    assert declared58.startswith("/home/"), (
        "clause 1: the declaration must be absolute — `_artifact_candidates` expands the "
        "template against the engine's paths, not a reader's cwd")
    assert "artifact_complete_marker" not in fm58, (
        "a completion marker was declared for a file that contains none; #58's `## Output` "
        "explains why that is the honest half")

    run_day = str(fm58.get("last_run") or "")[:10]
    assert run_day, f"#58 carries no `last_run` to resolve the template against: {fm58}"
    target = ARTIFACT_ROOT / f"consolidation-{run_day}.md"
    assert target.is_file(), (
        f"clause 1: the declared template resolves to {target}, which is not on disk")
    assert target.stat().st_size >= 512, (
        f"{target.name} is {target.stat().st_size} B, under the engine's "
        "`_ARTIFACT_MIN_BYTES = 512` (`app/autonomy.py:4100`) — the declaration would resolve "
        "to a file the verdict cannot weigh")

    assert "## Output — the declared `output_artifact`" in body58, (
        "clause 2: the note declares the field without saying what its verdict can and cannot "
        "see")
    assert "artifact_complete_marker" in body58 and "bytes+mtime" in body58, (
        "clause 2: that section must state that no marker exists and that a capped run's "
        "verdict is the bytes+mtime one, which is the `48-entity-resolution-sweep.md` position")

    fm57, body57, head57 = _live_note("57-nightly-trajectory-mining.md")
    declared57 = _fm_line(head57, "output_artifact") or ""
    assert declared57.endswith("skills/mining-{date}.md"), (
        f"clause 4: #57 declares {declared57!r}; step 5 of its procedure writes "
        "`mining-{date}.md` and the two have to agree exactly")
    assert "artifact_complete_marker" not in fm57, (
        "#57's summary carries no completion line either — the same reason as #58's")
    assert "## Output" in body57, (
        "clause 4: the note must carry the section that says the write instruction landed this "
        "pass")
    assert "next scheduled" in body57, (
        "clause 4: that section has to say the first binding run is the next scheduled one, "
        "because until then the declared path names nothing")
    assert fm57.get("depends_on") == 56, (
        "#57's place on the 56 -> 57 -> 58 -> 83 chain is why it is checked at all")

    # The procedure the run is handed, not the note that documents it: prose below a task note's
    # front matter reaches no worker (`_build_task_prompt` renders the SKILL.md and the
    # front-matter `description` only), so an instruction written into the note alone would be a
    # declaration nothing can satisfy.
    proc = SKILL_PROCEDURE.read_text(encoding="utf-8")
    assert "mining-<run-day>.md" in proc, (
        "clause 3: the procedure must name the file in the shape the run writes it")
    assert "the empty ones included" in proc, (
        "clause 3: an empty pass is the one that most often runs out of turns before saying so, "
        "so the instruction has to cover it by name")
    # Where the four record-fields live is a loader fact, not a style choice:
    # `_load_skill_content` (`app/autonomy.py:3590`) reads `SKILL.md` and nothing else, so a
    # sibling's text reaches no prompt — the fields are asserted against the sibling the pointer
    # names, and the pointer itself is asserted against `proc` just below.
    sibling = SKILL_RUN_SUMMARY.read_text(encoding="utf-8")
    for field in ("run day", "input window", "patterns evaluated",
                  "candidates written or skipped"):
        assert field in sibling, (
            f"clause 3: step 5 points at `run-summary.md` for what to record, and that file "
            f"does not name `{field}`")
    assert "`run-summary.md`" in proc, (
        "clause 3: step 5 must point at the sibling, since the loader folds nothing")
    body = proc.split("---\n", 2)[2]
    assert len(body) <= 12_000, (
        f"the procedure body is {len(body)} chars, past the 12,000 the lander refuses at "
        "`scripts/automod/vault_round.py:2980` (`SKILL_BODY_CHAR_CAP`). Step 5 was affordable "
        "only because step 0's result-line narrative and the ledger tail's two mirror paths "
        "moved to their siblings; the ceiling is where that trade is visible")
    assert SKILL_RUN_SUMMARY.is_file() and SKILL_RUN_SUMMARY.stat().st_size >= 512, (
        "`run-summary.md` holds step 5's shape, the 512 B floor and why not the index; without "
        "it the procedure points at nothing")

    out = subprocess.run([sys.executable, str(SCRIPT), "--strict"],
                         capture_output=True, text=True, cwd=ROOT)
    assert "UPSTREAM_NO_ARTIFACT" not in out.stdout, (
        "the acceptance check: with both notes declaring, the class must print zero times "
        f"(it printed twice before #4693). Output:\n{out.stdout}")
    if out.returncode != 0:
        # A strict run may still exit 2 on membership lag, which the OTHER lane tolerates
        # (`TOLERATED_LIVE_CODES`, read over this same live tree by a node with no mark). What may
        # NOT redden it is a warning of any other class — so the codes are read off EVERY warning
        # line (a line is `<file>.md: <CODE>: <text>`) instead of off a picked prefix subset, which
        # would let a new class through by not being one of the six ids named there, and would
        # select the class-free count header besides.
        codes = {ln.split(".md: ", 1)[1].split(":", 1)[0].strip()
                 for ln in out.stdout.splitlines() if ".md: " in ln}
        assert codes <= {"DOC_MEMBERSHIP", "DRIFT_UNCLOSED"}, (
            f"`--strict` exited {out.returncode} with a warning class besides membership lag: "
            f"{sorted(codes - {'DOC_MEMBERSHIP', 'DRIFT_UNCLOSED'})}\n{out.stdout}")


def test_a_declaration_silences_the_class_before_the_file_it_names_exists(tmp_path):
    """The seam between the two readers of `output_artifact`: a name is not yet a witness.

    #57's declaration is true the moment it is committed and its artifact is not, for exactly one
    pass. `validate_tasks.py:405` clears the class on the field being non-nullish;
    `_declared_artifact_evidence` (`app/autonomy.py:4144`) additionally requires >=512 B and an
    mtime at or after run start. Both answers are correct at their own seam — the linter asks
    whether anyone has ruled, the engine asks whether the day left evidence — but only a board
    under this node's control can show the two differing, because on the live board they agree
    today: #58's file exists and #57's first pass has not run.

    One producer and one dependent, built three times. Undeclared must name the gap. Declared must
    fall silent while the file it names does not exist. And declared-with-600-bytes-on-disk must
    print EXACTLY what declared-with-nothing printed (the `Scanned N task files in <dir>` header is
    normalised out, since it names each board's own path) — because "the same output either way" is
    what `>= 512 B` being somebody else's rule actually looks like from this side. If the silence
    ever starts requiring the bytes, the third board says so, and that is the day #57's `## Output`
    sentence stops being true and should be re-read.
    """
    declared_path = tmp_path / "mining-{date}.md"
    # Three boards, not two. `tmp_path` starts empty, so "no artifact yet" needs no assert about
    # it; the claim is carried instead by writing the bytes for the THIRD board and showing this
    # linter cannot tell the difference. A class silenced by a bare NAME and one silenced by a
    # 600-byte FILE print the same thing, and that is the only way to show this reader is blind to
    # size while `app/autonomy.py:4144` is not.
    (tmp_path / "missing").mkdir()
    missing = Linter(tmp_path / "missing")
    missing.add("90-p.md", id=90, name="Prod", status="up_next", frequency="daily",
                skill_name="heartbeat", output_artifact=str(declared_path))
    missing.add("58-c.md", id=58, name="Cons", status="up_next", frequency="daily",
                depends_on=90, skill_name="heartbeat")
    out_missing = missing.run("--strict")[1]
    assert "UPSTREAM_NO_ARTIFACT" not in out_missing, (
        "a declaration that names a file nobody has written yet stopped silencing the class")
    assert missing.run()[0] == 0, "a declared producer still costs an exit code"

    written_path = tmp_path / "mining-2026-11-29.md"
    written_path.write_text("# mining\n\n" + ("evidence " * 90), encoding="utf-8")
    assert len(written_path.read_bytes()) >= 512, (
        f"the fixture's own artifact is {len(written_path.read_bytes())} B, under the "
        "`_ARTIFACT_MIN_BYTES = 512` floor the engine applies — the contrast below would then "
        "compare two boards the engine agrees about as well")
    (tmp_path / "written").mkdir()
    written = Linter(tmp_path / "written")
    written.add("90-p.md", id=90, name="Prod", status="up_next", frequency="daily",
                skill_name="heartbeat", output_artifact=str(declared_path))
    written.add("58-c.md", id=58, name="Cons", status="up_next", frequency="daily",
                depends_on=90, skill_name="heartbeat")
    def _sans_header(out: str) -> str:
        # Every board prints its own `Scanned N task files in <dir>` line; dropping it is what
        # leaves the warnings to compare, so a new class on the byte-bearing board cannot hide
        # behind a path difference and the equality below means "same verdict".
        return "\n".join(ln for ln in out.splitlines() if not ln.startswith("Scanned "))

    out_written = _sans_header(written.run("--strict")[1])
    assert out_written == _sans_header(out_missing), (
        "this linter started weighing the artifact's bytes: 600 B on disk changed its output. "
        "That is `_declared_artifact_evidence`'s behaviour (`app/autonomy.py:4144`), not this "
        "one's, and the two differing answers are the whole reason #57's declaration can be "
        f"true a pass before its file exists.\nmissing:\n{out_missing}\nwritten:\n{out_written}")
    assert written_path.is_file() and len(written_path.read_bytes()) >= 512, (
        "the bytes this contrast rests on are gone, which would make the equality above a "
        "comparison of two empty cases")

    (tmp_path / "loud").mkdir()
    loud = Linter(tmp_path / "loud")
    loud.add("90-p.md", id=90, name="Prod", status="up_next", frequency="daily",
             skill_name="heartbeat")
    loud.add("58-c.md", id=58, name="Cons", status="up_next", frequency="daily",
             depends_on=90, skill_name="heartbeat")
    rc_loud, out_undeclared = loud.run()
    assert "UPSTREAM_NO_ARTIFACT" in out_undeclared, (
        "the mechanism went dead: an undeclared producer a live `depends_on` points at printed "
        "nothing, and every declared board above would then pass for the wrong reason")
    assert "90-p.md" in out_undeclared and "names it in `depends_on`" in out_undeclared, (
        f"the line does not name both sides of the gap: {out_undeclared}")
    assert loud.run("--strict")[0] == 2, (
        "the undeclared leg must still be what a strict run refuses on — that is the half that "
        "keeps a NEW producer from being mistaken for the two settled here")


# ── DOC_SKILL_CENSUS (#4962): the doc's two hand-typed figures, re-derived ────
#
# `architecture/autonomy-jobs.md` states how many `skill_name:` values and how many
# id-prefixed task files the board holds, and both figures are typed by hand. The node that
# re-derives them (`tests/test_autonomy_jobs_doc_claims.py::
# test_the_orphan_skill_claim_still_matches_the_live_board`) carries `@live_vault` and is
# deselected by the gate's `TESTS_MARK_EXPR`, so a landing could — and three times did
# (#4727, #4737, #4917) — put a task file on the board and leave the sentence behind for the
# nightly to find. These nodes are gate-visible on purpose: the check that replaces the
# nightly-only one must run in the harness that ships changes, which is the whole argument of
# `test_the_store_redirect_still_reaches_both_readers` above applied to a second class.
#
# Every node below takes its figures from the fixture rather than from the live doc, and none
# of them reads `~/obsidian`: the live pair is asserted where a live pair is honest, in the
# `@live_vault` node named above, and a gate-visible node that graded the shared vault would
# be the same instrument the item exists to fix.

def _census_doc(tmp_path: Path, ids, *, stated_declared: int, stated_files: int,
                wrap: bool = False, sentence: bool = True) -> Path:
    """A membership doc in the live doc's shape, with the census sentence spelled into it.

    The tables come from `_membership_doc`, because `doc_membership_warnings` parses them
    first and returns early on a doc whose headings it cannot find — a fixture without them
    would exercise the unchecked path while claiming to grade the census. The sentence is the
    live doc's wording; `wrap=True` breaks it after `across the` exactly as the markdown does
    at `architecture/autonomy-jobs.md:1244-1245`, and `sentence=False` leaves it out, which is
    the shape that must come back unchecked rather than in sync.
    """
    holder = tmp_path / "cd"
    holder.mkdir(parents=True, exist_ok=True)
    doc = _membership_doc(holder, functions=tuple(ids), tiers=tuple(ids))
    text = doc.read_text(encoding="utf-8")
    head = f"`skill_name` returns {stated_declared} values "
    tail = f"across the {stated_files} id-prefixed task files (measured 2026-12-07)."
    line = f"{head}{tail}" if not wrap else f"{head}\n{tail}"
    d = tmp_path / "autonomy-jobs.md"
    d.write_text(text + ("\n\n## The census\n\n" + line + "\n" if sentence else "\n"),
                 encoding="utf-8")
    return d


def _census_board(tmp_path: Path, ids) -> Path:
    """A board of `ids` where every job names a DIFFERENT skill.

    Distinct on purpose: a board whose files all declare `heartbeat` re-derives one declared
    value however many files it holds, which would let a fixture for "3 files, 3 values" pass
    against a counting rule that ignored the `skill_name:` line entirely.
    """
    lint = Linter(tmp_path)
    for i in ids:
        lint.add(f"{i}-job.md", id=i, name=f"job {i}", status="draft", frequency="daily",
                 skill_name=f"skill-{i}")
    return lint.autonomy_dir


def test_doc_skill_census_line_carries_stated_and_live_figures(tmp_path, monkeypatch):
    """Clause 3: one line, both numbers, into the warning set the doc checks already use.

    Called through `doc_membership_warnings` rather than the CLI because that is the function
    the clause names and the one both real callers use. The store is redirected, as the
    `test_the_store_redirect_still_reaches_both_readers` rule above requires, so this is also
    the node that proves emitting the line appends no journal row.
    """
    journal = _redirect_journal(tmp_path, monkeypatch)
    vt = _load_linter()
    board = _census_board(tmp_path, (40, 41, 42))
    doc = _census_doc(tmp_path, (40, 41, 42), stated_declared=2, stated_files=3)

    warns = vt.doc_membership_warnings(board, doc)
    hits = [w for w in warns if w.startswith("DOC_SKILL_CENSUS:")]
    assert len(hits) == 1, f"expected exactly one census line, got: {warns}"
    line = hits[0]
    assert "returns 2 values across the 3 id-prefixed task files" in line, line
    assert "3 declared values across 3" in line, line
    assert "autonomy-jobs.md" in line, line
    assert ".md: " not in line, (
        f"the line must not contain the substring the file-level warnings are located by: {line}")
    assert not journal.exists(), (
        "emitting a census warning appended to the drift journal, which is `report_at_filing`'s "
        "store: a second writer would put linter rows among the task creates")


def test_doc_skill_census_costs_a_non_strict_run_nothing_and_a_strict_run_exit_2(tmp_path):
    """The exit-code half: the line rides the same set as DOC_MEMBERSHIP and DRIFT_UNCLOSED.

    Report-only means exactly this — a doc that lags the board costs an ordinary lint nothing,
    and only `--strict`, the rung the nightly and the gate's own linter step use, turns it into
    a status. Asserting `0` here is what keeps a later hand from tightening it into a refusal:
    a task file withheld by its own documentation is the failure this item rules out by name.
    """
    root = tmp_path / "drift"
    root.mkdir()
    board = _census_board(root, (40, 41, 42))
    doc = _census_doc(root, (40, 41, 42), stated_declared=2, stated_files=3)
    plain = subprocess.run([sys.executable, str(SCRIPT), "--autonomy-dir", str(board),
                            "--jobs-doc", str(doc)], capture_output=True, text=True, timeout=60)
    out = plain.stdout + plain.stderr
    assert "DOC_SKILL_CENSUS" in out, out
    assert plain.returncode == 0, f"a stale census must not fail an ordinary lint: {out}"
    strict = subprocess.run([sys.executable, str(SCRIPT), "--autonomy-dir", str(board),
                             "--jobs-doc", str(doc), "--strict"],
                            capture_output=True, text=True, timeout=60)
    assert strict.returncode == 2, strict.stdout + strict.stderr
    under = (strict.stdout + strict.stderr).split("structural warning(s):", 1)
    assert len(under) == 2 and "DOC_SKILL_CENSUS" in under[1], (
        f"the line is printed outside the structural warning block: {strict.stdout}")


def test_doc_skill_census_agreement_is_silent_and_absence_is_unchecked(tmp_path, monkeypatch):
    """The two shapes that must print nothing — and the difference between them is the point.

    An agreeing pair prints nothing because there is nothing to fix. A doc with no census
    sentence prints nothing for the OPPOSITE reason: the check could not run, and `skill_census`
    answers `unchecked`. A caller that printed on `status != "ok"` would scream at every fixture
    doc in this file; one that treated `unchecked` as `ok` would call a doc whose sentence was
    deleted a doc in sync — the false negative that let the live sentence rot behind a landing
    in the first place, since the deleted-sentence board is indistinguishable from the
    in-sync one by any rule that only counts matches.
    """
    _redirect_journal(tmp_path, monkeypatch)
    vt = _load_linter()
    agree = _census_doc(tmp_path / "agree", (40, 41, 42), stated_declared=3, stated_files=3)
    board = _census_board(tmp_path / "agree", (40, 41, 42))
    assert [w for w in vt.doc_membership_warnings(board, agree)
            if w.startswith("DOC_SKILL_CENSUS")] == [], (
        "a doc whose figures match its board was warned about")

    mute_doc = _census_doc(tmp_path / "mute", (40, 41, 42), stated_declared=3, stated_files=3,
                           sentence=False)
    mute_board = _census_board(tmp_path / "mute", (40, 41, 42))
    assert [w for w in vt.doc_membership_warnings(mute_board, mute_doc)
            if w.startswith("DOC_SKILL_CENSUS")] == [], (
        "a doc making no census claim was warned about; the read is unchecked, which is not a "
        "finding — but see the clause pinned in tests/test_autonomy_task_membership_at_filing.py"
        ": the READ must still say unchecked, never ok")

    wrapped = _census_doc(tmp_path / "wrap", (40, 41, 42), stated_declared=3, stated_files=3,
                          wrap=True)
    wrapped_board = _census_board(tmp_path / "wrap", (40, 41, 42))
    assert [w for w in vt.doc_membership_warnings(wrapped_board, wrapped)
            if w.startswith("DOC_SKILL_CENSUS")] == [], (
        "a sentence that wraps after 'across the' — which is how the live doc writes it — was "
        "not matched, so the real census would be reported as no claim at all")


def test_the_landing_roster_advisory_appends_no_journal_row(tmp_path):
    """#5070 clause 5: the new landing-door rule is a reader, never a writer of this store.

    #4962's first refused round leaked eight fixture `kind: skill_census` rows into the real
    arch-review journal, and the guard written after it (`test_the_drift_nodes_carry_no_live_vault_mark_and_read_a_redirected_journal`)
    catches a node that reads an unredirected store by requiring every graded node to patch
    `journal_path`. This node deliberately does NOT patch it, and that is the whole test: if a
    landing-door advisory ever grew an append site, the bytes below would move and this node
    would go red. Widening that guard to let this node redirect would have removed the only
    instrument that can see a leak from the landing route, which is how the first leak passed.

    The pair is the pure rule (`_table_membership_lines`) over a fixture doc whose tier table
    omits #41 and whose board holds both files: one line naming that table. A doc the door can
    read but the linter never opens — that is the shape #5070 arms, and it is the one that must
    still write nothing.
    """
    import subprocess
    from scripts.autonomy import jobs_membership as jm
    from scripts.automod import vault_round as VR

    store = jm.journal_path()
    before = store.read_bytes() if store.exists() else None

    board = tmp_path / "board"
    board.mkdir()
    for i in (40, 41):
        (board / f"{i}-job.md").write_text(
            f"---\nid: {i}\nstatus: draft\n---\n\nbody\n", encoding="utf-8")
    doc = tmp_path / "autonomy-jobs.md"
    doc.write_text(
        "## The functions\n\n" + jm.FUNCTIONS_HEADER + "\n|---|---|---|\n"
        "| job-40 | #40 | one |\n| job-41 | #41 | two |\n\n"
        "## Tiers\n\n" + jm.TIERS_HEADER + "\n|---|---|---|\n| A | #40 | |\n"
        "\n## Measure\n\nprose\n", encoding="utf-8")

    lines = VR._table_membership_lines(doc.read_text(encoding="utf-8"), board, doc=doc)
    assert len(lines) == 1, f"exactly the tier table omits #41:\n{lines}"
    assert "#41" in lines[0] and "write-authority tier table" in lines[0], lines[0]

    after = store.read_bytes() if store.exists() else None
    assert after == before, (
        f"the landing-door advisory wrote to the drift journal at {store}: "
        f"{0 if before is None else len(before)} bytes became "
        f"{0 if after is None else len(after)}")

    # The same bound one level up, where a future round could put one: nothing under
    # `scripts/automod/` may resolve the store at all, so no promotion or rollback path can come
    # to depend on documentation (#2895's containment). Positive-controlled, because a grep
    # against a tree with no reader anywhere also returns nothing.
    def _grep(*args: str) -> list[str]:
        proc = subprocess.run(["git", "grep", "-l", *args], cwd=str(ROOT),
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode in (0, 1) and not proc.stderr.strip(), (
            f"git grep {' '.join(args)} did not run: rc={proc.returncode} "
            f"{proc.stderr.strip()}")
        return proc.stdout.split()

    strays = _grep("-e", "journal_path", "--", "scripts/automod/")
    assert strays == [], (
        f"the landing route now resolves the drift journal, so a promotion path depends on "
        f"documentation and the store needs a redirect guard here: {strays}")
    assert _grep("-e", "journal_path", "--", "scripts/"), (
        "no script resolves the journal at all, so the emptiness above is a dead instrument")
