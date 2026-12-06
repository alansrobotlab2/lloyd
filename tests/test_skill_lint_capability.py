"""skill-lint reads the capability declaration the corpus already carries (#4925).

11 live skills declare `prerequisites:` and 5 declare `platforms:` — the fossils of
a gate the predecessor harness had (`knowledge/software/openclaw-skills-catalog.md`
documents its loader: `requires.bins` is "binary must exist on PATH (host-side
check)"). Lloyd inherited the file format and not the check: `git grep -c
prerequisites` returns only a setup script, an architecture note and two eval
corpora, and `memo`, `remindctl` and `blogwatcher` are all absent from this box
while the skills that need them are still offered.

So `lint()` now resolves each declaration — `prerequisites.commands` through
`shutil.which`, `prerequisites.env_vars` through `os.environ`, `platforms:` through
the running OS — and publishes three states per scanned skill: `satisfied`, `unmet`,
`undeclared`. Absence gets its own count, because a two-state report makes
undeclared read as passing (the 2026-09-23 absent-vs-empty rule): 199 of the 211
skills lint scans today declare neither key.

Synthetic skills under a temp root, walked by the production walker, no vault. The
resolver takes `which` / `environ` / `sysname` so a node can name each key's
failure exactly; the nodes that do NOT inject them are the ones pinning that
production wires the real host instruments.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load():
    # By path, as task #70 runs it (`scripts/` is not a package).
    spec = importlib.util.spec_from_file_location(
        "skill_lint_capability", ROOT / "scripts" / "skill_lint.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LINT = _load()

#: On PATH on any box this suite runs on, so a `satisfied` fixture is not luck.
PRESENT_CMD = "python3"
#: Three words no package installs.
ABSENT_CMD = "skill-lint-no-such-binary-xyz"
#: Every process has PATH and nothing exports this.
PRESENT_ENV = "PATH"
ABSENT_ENV = "SKILL_LINT_CAPABILITY_ABSENT_ENV_VAR"
#: No `platform.system()` answer maps to this.
ABSENT_OS = "notarealplatform"


def _here_token() -> str:
    """A platform name the RUNNING OS answers to, taken from the reader itself.

    Asking the module keeps the fixture host-independent: on this box it is
    `linux`, on a macOS box `darwin`/`macos`, and a test that hardcoded `linux`
    would pass by failing to run anywhere else.
    """
    return sorted(LINT.os_platform_tokens())[0]


def _skill(name: str, *, commands=None, env_vars=None, platforms=None) -> str:
    """One fixture SKILL.md, otherwise clean so only capability can fire."""
    fm = [
        "---",
        f"name: {name}",
        "description: Use this skill when testing capability counts.",
        "tags: [demo]",
        "status: active",
    ]
    if platforms is not None:
        fm.append("platforms:")
        fm.extend(f"- {p}" for p in platforms)
    if commands is not None or env_vars is not None:
        fm.append("prerequisites:")
        if commands is not None:
            fm.append("  commands:")
            fm.extend(f"  - {c}" for c in commands)
        if env_vars is not None:
            fm.append("  env_vars:")
            fm.extend(f"  - {v}" for v in env_vars)
    fm.append("---")
    return "\n".join(fm) + f"\n# {name}\n"


#: name -> SKILL.md body. The states each is meant to land in are the assertion
#: below, so this table is the contract and the tests only read it.
_SKILLS = {
    "cap-all-keys": _skill("cap-all-keys", commands=[PRESENT_CMD],
                           env_vars=[PRESENT_ENV], platforms=[_here_token()]),
    "cap-bad-command": _skill("cap-bad-command", commands=[PRESENT_CMD, ABSENT_CMD]),
    "cap-env-only": _skill("cap-env-only", env_vars=[ABSENT_ENV]),
    "cap-platform-only": _skill("cap-platform-only", platforms=[ABSENT_OS]),
    "cap-multi-key": _skill("cap-multi-key", commands=[PRESENT_CMD],
                            env_vars=[PRESENT_ENV], platforms=[ABSENT_OS]),
    "cap-says-nothing": _skill("cap-says-nothing"),
}
_EXPECTED = {
    "cap-all-keys": "satisfied",
    "cap-bad-command": "unmet",
    "cap-env-only": "unmet",
    "cap-platform-only": "unmet",
    "cap-multi-key": "unmet",
    "cap-says-nothing": "undeclared",
}


def _records(tmp_path: Path, skills: dict | None = None):
    from agent_mcp.skills import iter_active_skills

    for name, text in (skills or _SKILLS).items():
        d = tmp_path / name
        d.mkdir()
        (d / "SKILL.md").write_text(text, encoding="utf-8")
    return list(iter_active_skills(roots=[tmp_path]))


def _states(result: dict) -> dict[str, str]:
    """Every scanned skill's state: the listed ones as declared, the rest undeclared."""
    declared = {r["name"]: r["state"] for r in result["capability"]["skills"]}
    return {n: declared.get(n, "undeclared") for n in result["names"]}


# ── clause 1: each key resolved through its own instrument ──────────────────

def test_commands_resolve_through_a_path_lookup():
    row = LINT.skill_capability(
        "demo", {"prerequisites": {"commands": [PRESENT_CMD, ABSENT_CMD]}},
        which=lambda name: "/usr/bin/python3" if name == PRESENT_CMD else None)
    assert row["state"] == "unmet"
    assert row["missing"] == [f"command:{ABSENT_CMD}"]


def test_env_vars_resolve_against_the_environment():
    row = LINT.skill_capability(
        "demo", {"prerequisites": {"env_vars": [PRESENT_ENV, ABSENT_ENV]}},
        environ={PRESENT_ENV: "/usr/bin"})
    assert row["state"] == "unmet"
    assert row["missing"] == [f"env:{ABSENT_ENV}"]


def test_platforms_resolve_against_the_running_os():
    row = LINT.skill_capability("demo", {"platforms": ["macos"]}, sysname="Linux")
    assert row["state"] == "unmet"
    assert row["missing"] == ["platform:macos"]
    same_on_mac = LINT.skill_capability("demo", {"platforms": ["macos"]},
                                        sysname="Darwin")
    assert same_on_mac == {"name": "demo", "state": "satisfied", "missing": []}


def test_a_skill_declaring_several_keys_is_unmet_when_any_one_fails():
    """The conjunction rule: one failing key is enough, and it names which."""
    row = LINT.skill_capability(
        "demo",
        {"prerequisites": {"commands": [PRESENT_CMD], "env_vars": [PRESENT_ENV]},
         "platforms": [ABSENT_OS]},
        which=lambda name: "/usr/bin/python3",
        environ={PRESENT_ENV: "/usr/bin"},
        sysname="Linux")
    assert row["state"] == "unmet"
    assert row["missing"] == [f"platform:{ABSENT_OS}"]
    # And with every key honourable it is satisfied, so the rule is a real
    # conjunction and not an unconditional `unmet`.
    ok = LINT.skill_capability(
        "demo",
        {"prerequisites": {"commands": [PRESENT_CMD], "env_vars": [PRESENT_ENV]},
         "platforms": [_here_token()]},
        which=lambda name: "/usr/bin/python3",
        environ={PRESENT_ENV: "/usr/bin"},
        sysname="Linux")
    assert ok["state"] == "satisfied"


def test_production_defaults_are_the_real_host_instruments():
    """No injection here: the defaults must be `shutil.which` / `os.environ` / `platform.system`.

    Every other node injects a fake resolver, which proves the reading but not the
    wiring — a default bound to a constant would pass those and still report a
    library of skills as satisfied. These two fixtures are host truths: `python3`
    and `PATH` exist wherever this suite runs, and the absent names do not.
    """
    ok = LINT.skill_capability("demo", {
        "prerequisites": {"commands": [PRESENT_CMD], "env_vars": [PRESENT_ENV]},
        "platforms": [_here_token()]})
    assert ok["state"] == "satisfied", ok
    bad = LINT.skill_capability("demo", {"prerequisites": {"commands": [ABSENT_CMD]}})
    assert bad["state"] == "unmet"
    assert bad["missing"] == [f"command:{ABSENT_CMD}"]


# ── clause 2: exactly one of three states, and absence is never `satisfied` ──

def test_every_scanned_skill_resolves_to_exactly_one_state(tmp_path):
    result = LINT.lint(skill_records=_records(tmp_path))
    states = _states(result)
    assert states == _EXPECTED
    for name, expected in _EXPECTED.items():
        assert states[name] == expected, name


def test_a_skill_declaring_neither_key_is_undeclared_not_satisfied(tmp_path):
    """`cap-says-nothing` must never land in the satisfied count.

    The one-state-per-skill rule with absence folded into the pass column is the
    whole failure this item is about: 199 of 211 skills would read as capable.
    """
    result = LINT.lint(skill_records=_records(tmp_path))
    assert result["capability"]["satisfied"] == 1
    assert result["names"].count("cap-says-nothing") == 1
    assert _states(result)["cap-says-nothing"] == "undeclared"


def test_a_skill_declaring_only_env_vars_is_checked_not_skipped(tmp_path):
    """`notion` declares `env_vars` and no `commands:` — 4 of the 11 do this.

    A reader scoped to `prerequisites.commands` alone would call it satisfied
    with an unset `NOTION_API_KEY`, which is the same absent-vs-empty defect one
    level down inside a single key.
    """
    result = LINT.lint(skill_records=_records(tmp_path))
    row = next(r for r in result["capability"]["skills"] if r["name"] == "cap-env-only")
    assert row["state"] == "unmet"
    assert row["missing"] == [f"env:{ABSENT_ENV}"]


# ── clause 3: the published bucket, over the same walk as `total` ───────────

def test_capability_sits_beside_authorship_and_size(tmp_path):
    result = LINT.lint(skill_records=_records(tmp_path))
    for key in ("authorship", "size", "capability"):
        assert key in result, key
    assert result["capability"]["scanned"] == result["total"]


def test_the_three_counts_sum_to_total_and_undeclared_is_its_own_figure(tmp_path):
    cap = LINT.lint(skill_records=_records(tmp_path))["capability"]
    assert cap == {**cap, **{
        "satisfied": 1, "unmet": 4, "undeclared": 1, "scanned": 6}}
    assert cap["satisfied"] + cap["unmet"] + cap["undeclared"] == cap["scanned"]
    # Undeclared is not reachable by shrinking the other two: it is printed, and
    # only the skills that declared anything are listed, so membership of the
    # 199-name set is `names` minus that list rather than a silent remainder.
    assert len(cap["skills"]) == cap["satisfied"] + cap["unmet"]


def test_the_report_prints_the_undeclared_count_as_its_own_number(tmp_path):
    result = LINT.lint(skill_records=_records(tmp_path))
    report = LINT.render_report(result)
    assert "### Capability (`prerequisites` / `platforms`)" in report
    assert "Satisfied: **1** · unmet: **4** · undeclared: **1** of 6." in report
    assert f"| `{'cap-env-only'}` | unmet | env:{ABSENT_ENV} |" in report


# ── the corpus-side tripwire the reader's scope depends on ──────────────────

def test_the_live_corpus_declares_no_prerequisite_key_this_reader_ignores():
    """`commands` and `env_vars` are the only sub-keys in the live set (2026-12-06).

    The reader deliberately resolves only those two, because those are the only
    ones that exist. A new sub-key (`config:`, `anyBins:`, the openclaw names)
    would otherwise be read as `declared` and then never checked — a skill that
    declared something scoring as honoured, which is the defect at file level this
    item exists to close. This node is what makes that a failure instead of a
    blind spot.
    """
    from agent_mcp.skills import iter_active_skills

    for record in iter_active_skills():
        fm = record.frontmatter or {}
        prereq = fm.get("prerequisites") or fm.get("requires")
        if isinstance(prereq, dict):
            unknown = set(prereq) - {"commands", "env_vars"}
            assert not unknown, f"{record.name}: unread prerequisites key {unknown}"


def test_platforms_is_the_supported_os_list_not_a_list_of_required_oses():
    """`platforms: [linux, macos]` is honoured by EITHER entry, unlike the two keys above.

    xitter declares `platforms: [linux, macos]` and runs on this box, so a reader that
    treated the list as an ALL would report a working skill as unmet — and a
    measurement that invents failures is the one people stop reading. The conjunction
    in `test_a_skill_declaring_several_keys_is_unmet_when_any_one_fails` is across
    KEYS; inside this key the rule is ANY, and the two must not be conflated.
    """
    declared = sorted({ABSENT_OS, _here_token()})
    honoured = LINT.skill_capability("demo", {"platforms": declared}, sysname="Linux")
    assert honoured == {"name": "demo", "state": "satisfied", "missing": []}
    away = LINT.skill_capability("demo", {"platforms": ["macos", "windows"]},
                                sysname="Linux")
    assert away["state"] == "unmet"
    # The reason names the whole set, because the set is the thing that failed.
    assert away["missing"] == ["platform:macos,windows"]


def test_the_live_census_never_reports_the_running_os_as_the_wrong_one():
    """The xitter shape, checked on the library rather than in a fixture.

    Every `platform:` reason the real scan prints must name only OSes this box is not:
    a declared set containing the running OS has to read as honoured. This is the
    corpus-side tripwire for the disjunction above — a regression here would show up
    as a false `unmet` on a skill that works, which is the failure mode that makes a
    published number get ignored.
    """
    from agent_mcp.skills import iter_active_skills

    here = LINT.os_platform_tokens()
    assert here, "no OS tokens for this box, so the assertion below is vacuous"
    for record in iter_active_skills():
        row = LINT.skill_capability(record.name, record.frontmatter or {})
        for reason in row["missing"]:
            if reason.startswith("platform:"):
                named = set(reason.split(":", 1)[1].split(","))
                assert not (named & here), f"{record.name}: {reason} while on {here}"
