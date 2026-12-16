"""Skills must not name tools that do not exist.

The 2026-09-04 tool-choice investigation traced Lloyd's habit of shelling out
to `curl` back to here. The skill literally named `websearch` — the one the
prefetcher injected on any web-shaped message — instructed `web_search` and
`web_fetch`. Neither has ever existed in Lloyd; the tools are `http_search`
and `http_fetch`. The call failed with an unknown-tool error, and the same
skills named Bash + curl as the recovery path.

That is a class of defect, not one typo: an auto-generated skill can mint a
plausible tool name at any time, and nothing checked. This test is the check.

Two classes sat outside the denylist and stayed invisible (item #410), and a
denylist is structurally unable to see either:

  * a phantom named in **prose or call syntax** rather than as a bare token.
    `Agent` is the subagent tool of other harnesses; Lloyd's is `Task`. The
    registry is the authority and `test_phantom_list_is_actually_phantom` asks
    it on every run, so nothing here has to assert how many tools are served or
    that `Agent` was never one of them. Two active skills still name it —
    `strict-task-mapping` instructs the call (#410), and `discord-social`
    forbids it, which is correct prose that any matcher has to survive. #409
    moved `deep-research` and `research-agent` onto `Task` and archived
    `subagent-orchestrate`. Because `Agent` is
    also ordinary English, and the literal `author: Hermes Agent (adapted from
    obra/superpowers)` front matter of every Hermes-authored skill, it goes in
    `_AGENT_AS_TOOL` with a tool-shaped matcher rather than into
    `PHANTOM_TOOLS` — the rule `_TERMINAL_AS_TOOL` already applies to
    `terminal`.
  * a **retired** name, which is neither real nor in the denylist. The
    `selfmod_*` family became `automod_*`; a skill written against the old
    names passes a set-membership test forever, which is why #419's own seed set
    prescribed calls that no longer exist. `_RETIRED_PREFIX` matches the family
    by prefix instead, so closing it is not an enumeration problem. The corpus
    holds zero `selfmod_` occurrences today — this matcher exists for the next
    mined skill, not for a live breakage.

Scope note, re-measured for #410: the older drift this file was written around
— `mem_get`, `mem_write`, `delegate_task`, `execute_code` in the nightly-*
skills — is gone from the corpus. `mem_get` survives only in
`nightly-skill-consolidation`, which is in `ALLOWED_TO_MENTION` because it cites
the name as the worked example of why a generated skill must validate its tool
names; the other three are named by no active skill at all. `KNOWN_UNFIXED` is
therefore empty and, unlike the path ledger below, nothing in this file reads
it: a phantom name is banned outright and a new one fails immediately. Treat an
entry added here as a regression, not a grandfathering — and if you are looking
for the ledgers that actually exempt something, they are `PATH_KNOWN_UNFIXED`
and `AGENT_MENTION_EXEMPT`, both of which the tests below do consult. The path
half also exempts by *rule* where it can, so that no entry has to be maintained:
an ignored path (`_tree_ignores`), a path the document creates itself
(`_creation_sites`, #2157, #2223 — shell write sites and prose run records alike),
a template, a clipped quotation.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Bound here, not read at call time, so a test can point the fence at a fixture.
# `ACCOUNT_HOME`, not `Path.home()`: `gate._child_env` moves `$HOME` on a gate run and
# `tests/conftest.py:177` anchors this file's own paths on the passwd entry for the same
# reason. The first version of the #2455 node derived the vault's `~/lloyd-data` spelling
# from `Path.home()` and reddened the tests rung on a gate run, where the derivation came
# out as the whole absolute path instead of a `~`-relative tail.
from app.paths import (  # noqa: E402
    ACCOUNT_HOME, DATA_ROOT, EVAL_DJEV_REPORTS_DIR, IS_WORKTREE, LIVE_CHECKOUT,
    PRODUCTION_DATA_ROOT)

#: No root list is bound here, deliberately: #4365. `_skill_roots()` reads the walker's.

# Tool names that were never real in Lloyd, or no longer are. The first group
# was found in active skills on 2026-09-04.
PHANTOM_TOOLS = {
    "web_search", "web_fetch", "web_extract",
    "WebSearch", "WebFetch", "HTTPFetch",
    "mcp____http_search", "mcp____http_fetch",
    "mem_get", "mem_write", "mem_search",
    "delegate_task", "execute_code", "sessions_spawn", "skills_get", "skills_list",
    "write_file", "file_write", "file_edit", "file_read", "read_file",
    "vault_get", "run_bash", "search_files", "add_fact",
    "skill_view",
    "file_glob", "file_grep", "tag_search", "tag_explore",
    "pipeline_dispatch", "chat_send", "sessions_send",
    # Retired on 2026-09-23 as duplicates or subsumed. The four #376 verbs
    # (remember, recall, forget, improve) went too but are English words, so a
    # word-boundary match on them would flag ordinary prose.
    "fact_profile", "fact_check", "browser_type",
    "autoresearch_round", "autoresearch_promote", "autoresearch_bench_add",
    "autoresearch_bench_list", "autoresearch_ledger_query",
}

# `terminal` was the OpenClaw name for Bash. It is also an ordinary English
# word ("run it from the terminal"), so only tool-shaped usage counts:
# a backticked name, or call syntax.
_TERMINAL_AS_TOOL = re.compile(r"`terminal`|\bterminal\s*\(")

# `Agent` is the subagent-dispatch tool of other harnesses; Lloyd's is `Task`
# (`agent_mcp.main.list_tools()` serves `Task`, never `Agent`). It is also an
# ordinary English word, the `author: Hermes Agent (adapted from
# obra/superpowers)` front matter of every Hermes-authored skill, and the
# literal `new https.Agent({ rejectUnauthorized: false })` of the TLS skill —
# so only tool-shaped usage counts, the same rule `_TERMINAL_AS_TOOL` applies
# to `terminal`: bolded prose, a backticked name, or a call. The lookbehind is
# what keeps `https.Agent(` out: a preceding word character or dot is an
# attribute, not a tool.
_AGENT_AS_TOOL = re.compile(r"\*\*Agent tool\*\*|`Agent`|(?<![\w.])Agent\(")

# A retired tool family: the name is neither served nor in the denylist, so set
# membership cannot see it however many retired names get written down.
# `selfmod_*` became `automod_*` after #419's seed set was authored to the old
# spelling; a skill written to that spelling today must not install green.
_RETIRED_PREFIX = re.compile(r"\bselfmod_[a-z0-9_]+")

# Skills allowed to carry an `Agent`-tool mention, each because an item already
# owns its removal or because the sentence is a prohibition. This is the only
# way to land a matcher for a class the corpus is already covered by (#410
# clause 5); every entry names its owner, and none may be added to for a skill
# that has no open item saying what to do with it.
AGENT_MENTION_EXEMPT: dict[str, str] = {
    # Correct prose about a tool that genuinely does not exist: it *forbids*
    # the Agent tool. #409 clause 3 keeps this sentence intact, so it stays
    # exempt permanently, not until someone fixes it.
    "discord-social": "#409 clause 3 (prohibition, keep)",
    # `Agent`-tool dispatch in four places; named by no other item's clauses.
    "strict-task-mapping": "#410",
}

# The debt ledger is empty: every name above is now banned outright, and the
# 91 skills that carried one have been rewritten onto the real tool or
# archived. Keep it that way — a new entry here means a regression, not a
# grandfathering.
KNOWN_UNFIXED: set[str] = set()

# Skills allowed to write the phantom names down, because their job is to say
# these names are not real: the web-search-and-fetch skill tells the model so directly,
# and the two mining skills cite them as the worked example of why a generated
# skill must have its tool names validated before install.
ALLOWED_TO_MENTION = {
    "web-search-and-fetch",
    "nightly-skills-management",
    "trajectory-skill-mining",
    "nightly-skill-consolidation",
    # Cites the names as the worked example of wrong-tool-name diagnosis.
    "autonomy-task-diagnosis",
    # Says in its own text that pipeline_dispatch is not a tool.
    "pipeline-dispatch",
}

# #4363: every entry must name a skill `_active_skill_files()` actually yields. An entry
# for anything else is inert while that skill is unreachable and silently re-grants the
# exemption the moment the name returns, so `AGENT_MENTION_EXEMPT`'s corpus bound is now
# extended to this set and to `PHANTOM_EXEMPT` by
# `test_neither_phantom_exemption_set_outlives_the_corpus`. That bound is what removed the
# seventh entry — a plugin-authoring skill retired under `skills/.archived/`, which this
# walk skips because the directory is dot-prefixed, so its `chat_send` hook line was
# shielded by an entry no scan could ever have reached.


def _skill_roots() -> list[Path]:
    """The roots the fence walks: the walker's own, read at call time (#4365).

    `agent_mcp.skills.skill_roots()` is the single answer to "where do live skills
    sit" that #1294 established — `vault_root()/skills` plus every entry `config.yaml`
    `skills.directories` names — and it re-reads the module-level `SKILLS_DIRS` on
    every call, so a probe that points that name at a fixture tree moves this walk
    with it. The pair this file bound at import answered the same question a second
    time and missed both inputs the walker honours: under a relocated vault
    (`LLOYD_VAULT_ROOT`) the prompt followed the vault and the fence did not, and a
    skill installed under a second configured root reached the advertised index
    without ever being phantom-checked. Its `<repo>/skills` half named a directory
    `agent_mcp/skills.py:38` records as never having existed on this box.
    """
    from agent_mcp.skills import skill_roots

    return skill_roots()


def _primary_skill_root() -> Path:
    """The walker's built-in root — where `.archived/` and a spilled skill's sibling
    files sit. `skill_roots()` puts `vault_root()/skills` first and appends the
    configured roots after it, so this follows a relocated vault, which the hardcoded
    pair this replaced could not. Asserted rather than defaulted: a walker with no root
    at all has no corpus to bound, which is a broken environment, not an empty archive.
    """
    roots = _skill_roots()
    assert roots, (
        "agent_mcp.skills.skill_roots() named no root at all, so there is no skill tree "
        "to read the archive or a skill's folder out of")
    return roots[0]


def _checked_skill_files(files: list[Path]) -> list[Path]:
    """An empty walk is a failure on the live checkout, and never silently quiet.

    The module fixture used to `pytest.skip` unconditionally on an empty walk, and in a
    round's `tests` rung that read as green while contributing nothing:
    `gate._child_env(isolate_home=True)` moves `$HOME` to the round home, whose
    `obsidian` is a symlink `scripts/automod/worktree.py:ensure_round_home` makes
    inside an `except OSError: pass` — a link that failed to form emptied the walk
    exactly as a genuine absence would. `LIVE_CHECKOUT` and `IS_WORKTREE` were already
    imported for the path fence and unused here; on the live checkout, where the vault
    the prompt serves *is* the tree under guard, an empty walk is damage and says so.
    """
    if files:
        return files
    if not IS_WORKTREE and ROOT == LIVE_CHECKOUT:
        pytest.fail(
            f"the fence walked zero skills on the live checkout at {LIVE_CHECKOUT} "
            f"(roots: {[str(p) for p in _skill_roots()]}) — the vault is unreachable, "
            "so every phantom and path node below would pass by scanning nothing")
    pytest.skip("no skills directory on this machine")


@pytest.fixture(scope="module")
def skill_files() -> list[Path]:
    return _checked_skill_files(_active_skill_files())


def _active_skill_files() -> list[Path]:
    """Every SKILL.md the prompt actually advertises.

    Mirrors prompt_builder._load_skills_index's *rules*: dot-prefixed directories are
    the archive and are excluded, as are quarantined skills. Its *roots* are the
    walker's, read at call time by `_skill_roots()`, so the fence cannot scan a
    different tree from the one the index advertises (#4365).
    """
    from app.prompt_builder import _is_quarantined_skill

    out: list[Path] = []
    seen: set[str] = set()
    for root in _skill_roots():
        if not root.exists():
            continue
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".") or entry.name in seen:
                continue
            skill_file = entry / "SKILL.md"
            if skill_file.exists() and not _is_quarantined_skill(skill_file):
                out.append(skill_file)
                seen.add(entry.name)
    return out


def _fresh_interpreter_probe(extra_env: dict[str, str]) -> dict:
    """Re-import this module's walk in a clean interpreter with `extra_env` added.

    The one process boundary the fence's roots cross: `_BUILTIN_SKILL_DIRS` is composed
    at import (`agent_mcp/skills.py:36`) from `vault_root()`, so an in-process
    `monkeypatch.setenv` cannot move it — the only honest question about a relocated
    vault or a moved `$HOME` is what a *fresh interpreter* under that environment walks.
    Prints one JSON object so the parent compares values, not prose.

    cwd is the checkout, which is what a pytest run always has, and `$LLOYD_DATA` is
    inherited from conftest's scratch so the child never names the live data root.
    """
    script = (
        "import json, pathlib, sys\n"
        "sys.path.insert(0, '.')\n"
        "sys.path.insert(0, 'tests')\n"
        "import test_skill_tool_names as t\n"
        "from agent_mcp import skills as s\n"
        "print('PROBE ' + json.dumps({\n"
        "  'roots': [str(p) for p in t._skill_roots()],\n"
        "  'walker': [str(p) for p in s.SKILLS_DIRS],\n"
        "  'files': [str(p) for p in t._active_skill_files()],\n"
        "  'vault': str(t.VAULT),\n"
        "  'account_home': str(t.ACCOUNT_HOME),\n"
        "  'path_home': str(pathlib.Path.home()),\n"
        "}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], cwd=ROOT,
                          env={**os.environ, **extra_env},
                          capture_output=True, text=True, timeout=180)
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("PROBE ")), None)
    assert proc.returncode == 0 and line, (
        f"the fence probe died (rc={proc.returncode}) under {extra_env}\n"
        f"stdout: {proc.stdout[-1200:]}\nstderr: {proc.stderr[-2500:]}")
    return json.loads(line[len("PROBE "):])


def _planted_skill(skills_root: Path, name: str, body: str) -> Path:
    """A live-looking skill at `skills_root/<name>/SKILL.md`, for root probes."""
    skill_dir = skills_root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(f"---\nstatus: active\n---\n{body}\n", encoding="utf-8")
    return skill_file


def test_a_relocated_vault_is_the_tree_the_fence_walks(tmp_path):
    """#4365 clause 1: `LLOYD_VAULT_ROOT` moves the fence with the prompt.

    One planted skill under a relocated vault, in a subprocess because the walker's
    roots are composed at import. The hardcoded pair was
    `Path.home()/"obsidian"/"skills"` and `<repo>/skills`, so the planted skill reached
    the advertised index while no scan of the fence ever saw it.
    """
    fake_vault = tmp_path / "fakevault"
    planted = _planted_skill(fake_vault / "skills", "planted-under-a-relocated-vault",
                             "Call `web_search` for every lookup.")
    out = _fresh_interpreter_probe({"LLOYD_VAULT_ROOT": str(fake_vault)})
    assert out["roots"] == out["walker"], (
        f"the fence walks {out['roots']} while the walker names {out['walker']}: two "
        "answers to where skills live is the defect")
    assert str(fake_vault / "skills") in out["roots"], (
        f"a relocated vault is not among the roots the fence walks: {out['roots']}")
    assert str(planted) in out["files"], (
        f"the skill under the relocated vault was never walked: {out['files']}")


def test_a_second_configured_root_cannot_hide_a_phantom_tool(monkeypatch, tmp_path):
    """#4365 clause 2: a second `skills.directories` entry cannot hide a phantom tool.

    `agent_mcp.skills.SKILLS_DIRS` is the module-level name `skill_roots()` reads on
    every call, so pointing it at a temp root is what installing a skill under a second
    configured root amounts to — the same handle
    `tests/test_skill_lint_clip_ordering.py:127` uses on that module's roots. The walk
    has to return the planted file and the matcher has to report its name.
    """
    from agent_mcp import skills as skills_mod

    planted = _planted_skill(tmp_path / "extra-skills", "installed-in-a-second-root",
                             "Call `web_search` for every lookup.")
    monkeypatch.setattr(skills_mod, "SKILLS_DIRS", [planted.parent.parent])
    files = _active_skill_files()
    assert files == [planted], (
        "the walk did not follow the second configured root: "
        f"{[str(f) for f in files]}")
    offenders = _phantom_offenders(files)
    assert offenders == {"installed-in-a-second-root": ["web_search"]}, (
        f"a skill in a second configured root named a phantom tool and the matcher "
        f"reported {offenders}")


def test_the_fence_root_list_is_the_walkers_and_never_the_repo_skills_root():
    """#4365 clause 3 (first half), on this checkout as it stands.

    `<repo>/skills` never existed on this box, and `agent_mcp/skills.py:38` records the
    same entry being dropped from `_BUILTIN_SKILL_DIRS` on 2026-11-09 for exactly that
    reason — the fence's half of it contributed zero files while claiming a root the
    code had already retired. Asserted on values, not prose: the walk's roots are the
    walker's list, and the checkout's `skills` directory is not in either.
    """
    from agent_mcp.skills import skill_roots as walker_skill_roots

    roots = _skill_roots()
    assert roots == walker_skill_roots(), (
        "the fence's roots and the walker's are not one list on this checkout")
    assert ROOT / "skills" not in roots, (
        f"<repo>/skills is back in the roots the fence walks: {[str(p) for p in roots]}")
    assert roots, "the walker named no skill root at all on this checkout"


def test_an_empty_walk_fails_the_live_checkout_instead_of_skipping(monkeypatch):
    """#4365 clause 4: an empty walk is silent no more than once.

    Both arms are simulated the way the path fence's own scope nodes do it, by
    `_point_the_fence`'s technique of rebinding the module's checkout anchors — the
    live arm cannot be reached honestly from inside the live checkout, which is the
    suite refuses (`tests/conftest.py:320`).
    """
    mod = sys.modules[__name__]
    monkeypatch.setattr(mod, "IS_WORKTREE", False)
    monkeypatch.setattr(mod, "ROOT", LIVE_CHECKOUT)

    with pytest.raises(pytest.fail.Exception) as live:
        _checked_skill_files([])
    assert "live checkout" in str(live.value), (
        f"the live-checkout arm skipped past an empty walk with this message: {live.value}")

    monkeypatch.setattr(mod, "IS_WORKTREE", True)
    with pytest.raises(pytest.skip.Exception) as worktree:
        _checked_skill_files([])
    assert "no skills directory" in str(worktree.value)

    files = _checked_skill_files(_active_skill_files())
    assert files, (
        "the guard fired on a non-empty walk — it may refuse silence, not the check")


def test_the_path_fence_reads_the_account_vault_under_a_moved_home(tmp_path):
    """#4365 clause 5: `VAULT` follows `ACCOUNT_HOME`, like the rule above the imports.

    `$HOME` moved to an empty directory in a subprocess, because `Path.home()` is
    exactly what `gate._child_env` moves and the module constant is composed at import.
    The path-absent node's subject reads are `(VAULT / "skills" / ...)`, so a
    `Path.home()`-derived `VAULT` reads a tree that does not exist and the node passes
    on a vault it never opened — the failure the `ACCOUNT_HOME` comment block above the
    imports already argues against, one class over from the roots.
    """
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    out = _fresh_interpreter_probe({"HOME": str(fake_home)})
    assert out["path_home"] == str(fake_home), (
        f"the subprocess did not run under a moved $HOME: {out['path_home']}")
    assert out["vault"] == str(Path(out["account_home"]) / "obsidian"), (
        f"VAULT read {out['vault']} while $HOME was {out['path_home']} and the account "
        f"home is {out['account_home']} — the path fence was reading neither")


_PHANTOM_PATTERN = re.compile(
    r"\b(" + "|".join(map(re.escape, sorted(PHANTOM_TOOLS))) + r")\b")


def _phantom_hits(body: str, *, skip_agent: bool = False) -> list[str]:
    """Every tool name in `body` that no session could ever have called.

    Three shapes, one per class of defect. A bare token from the denylist;
    `terminal` or `Agent` used as a tool (prose, backticks or call syntax);
    and any `selfmod_`-prefixed name, retired when that family became
    `automod_*`. This is the whole matcher — the corpus test and the fixture
    probes below both run it, so a probe can never drift from what production
    checks.

    `skip_agent` is how a skill gets excused for naming the Agent tool and for
    nothing else. An exemption has to be as narrow as the defect it excuses, or
    a skill in the debt ledger is free to mint a brand-new phantom name.
    """
    hits = sorted(set(_PHANTOM_PATTERN.findall(body)))
    if _TERMINAL_AS_TOOL.search(body):
        hits.append("terminal")
    if _AGENT_AS_TOOL.search(body) and not skip_agent:
        hits.append("Agent")
    retired = sorted(set(_RETIRED_PREFIX.findall(body)))
    if retired:
        hits.append(",".join(retired))
    return hits


def _phantom_offenders(files: list[Path], *,
                       agent_exempt: frozenset[str] = frozenset()
                       ) -> dict[str, list[str]]:
    """skill-directory-name → phantom names, minus the named exemption sets."""
    offenders: dict[str, list[str]] = {}
    for path in files:
        skill = path.parent.name
        if skill in ALLOWED_TO_MENTION:
            continue
        body = path.read_text(encoding="utf-8", errors="replace")
        hits = _phantom_hits(body, skip_agent=skill in agent_exempt)
        if hits:
            offenders[skill] = hits
    return offenders


def test_no_active_skill_names_a_phantom_tool(skill_files):
    """The regression that started it all: a skill telling the model to call
    a tool the aggregator has never advertised."""
    offenders = _phantom_offenders(skill_files,
                                   agent_exempt=frozenset(AGENT_MENTION_EXEMPT))
    assert offenders == {}, (
        "active skills name tools that do not exist: "
        f"{offenders}. The real tools are http_search / http_fetch / http_request, "
        "and the subagent tool is Task."
    )


@pytest.mark.skipif(
    os.environ.get("LLOYD_SKIP_LIVE_MCP") == "1",
    reason="live aggregator discovery disabled",
)
def test_phantom_list_is_actually_phantom():
    """Guard the guard: if any name in PHANTOM_TOOLS ever becomes a real tool,
    this test must be updated rather than continuing to ban it."""
    import asyncio

    from agent_mcp import main as agent_main

    real = {t.name for t in asyncio.run(agent_main.list_tools())}
    wrongly_banned = PHANTOM_TOOLS & real
    assert wrongly_banned == set(), (
        f"these are real tools and must not be in PHANTOM_TOOLS: {wrongly_banned}"
    )
    # The two matchers added for #410 ban things the denylist does not name, so
    # the registry is the only independent check that they are not banning a
    # live tool: `Agent` by exact name (Lloyd's subagent tool is `Task`), and
    # the retired family by prefix, since the whole point of `_RETIRED_PREFIX`
    # is that no individual retired name is written down anywhere.
    assert "Agent" not in real, (
        "`Agent` has become a served tool; the `_AGENT_AS_TOOL` matcher and the "
        "AGENT_MENTION_EXEMPT debt must be retired with it"
    )
    retired_served = {t for t in real if _RETIRED_PREFIX.fullmatch(t)}
    assert retired_served == set(), (
        f"`selfmod_` is served again: {retired_served} — update _RETIRED_PREFIX"
    )


@pytest.mark.parametrize("line", [
    "Use the **Agent tool** to spawn a subagent.",
    "Send `Agent` calls in parallel for independent work.",
    "Agent({\n  prompt: \"do it\",\n  subagent_type: \"general-purpose\",\n})",
])
def test_an_agent_tool_mention_fails_the_guard(tmp_path, line):
    """A phantom named in prose, backticks or call syntax, not a bare token.

    The denylist could never see this, which is why five active skills still
    tell a session to call a tool that has never been served. Injecting the
    line into an ordinary active SKILL.md is exactly what this pins: the guard
    must report it. Remove the line and the same helper goes quiet — that
    half is the next test.
    """
    skill = tmp_path / "some-active-skill" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text("---\nstatus: active\n---\n# SKILL: some-active-skill\n\n",
                     encoding="utf-8")
    before = _phantom_offenders([skill])
    assert before == {}, "fixture must start clean or the probe proves nothing"
    skill.write_text(skill.read_text(encoding="utf-8") + line + "\n",
                     encoding="utf-8")
    offenders = _phantom_offenders([skill])
    assert offenders == {"some-active-skill": ["Agent"]}, (
        f"`{line[:40]}` is tool-shaped usage of a tool that does not exist and "
        f"the guard stayed silent: {offenders}"
    )


def test_the_agent_matcher_survives_the_words_it_is_not(tmp_path):
    """The matcher is tool-shaped, not word-shaped (#410 clause 2).

    `Agent` is ordinary English, the author line of every Hermes-authored
    skill, and an HTTP connector's class name. A matcher that fired on these
    would be deleted within a week, which is the failure mode the clause
    exists to prevent — so it is pinned on the two literal strings from the
    live corpus, not on invented lookalikes.
    """
    skill = tmp_path / "https-agent-client" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text(
        "---\nstatus: active\n---\n"
        "author: Hermes Agent (adapted from obra/superpowers)\n\n"
        "```js\nconst agent = new https.Agent({ rejectUnauthorized: false });\n"
        "```\n\n"
        "Run the agent loop, then read the agent's report.\n",
        encoding="utf-8")
    assert _phantom_offenders([skill]) == {}, (
        "the Hermes author front matter and `https.Agent(` must not read as "
        "dispatching a phantom tool"
    )


def test_a_retired_selfmod_tool_name_fails_the_guard(tmp_path):
    """A retired name is neither real nor in the denylist, so a set-membership
    test cannot flag it however many such names get added (#410 clause 3).

    The `selfmod_*` → `automod_*` rename means a skill written against the old
    spelling installs and runs green today. Matching the family by prefix is
    what stops that being an enumeration problem.
    """
    skill = tmp_path / "legacy-automod-habits" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text(
        "---\nstatus: active\n---\n"
        "Call `selfmod_gate` now, then `selfmod_land` once it reports clean.\n",
        encoding="utf-8")
    offenders = _phantom_offenders([skill])
    assert offenders == {
        "legacy-automod-habits": ["selfmod_gate,selfmod_land"]
    }, f"a retired tool name passed green: {offenders}"


def test_the_live_corpus_defects_are_all_the_named_ones(skill_files):
    """The exemption set is a debt ledger, so it needs an upper bound.

    The other half of #410 clause 5. Green under an exemption proves nothing on
    its own — the ledger could be bigger than the corpus, or shielding a skill
    that never had the defect, or shielding one class while the skill offends
    in another. So: run the scan with AGENT_MENTION_EXEMPT switched off (the
    pre-existing `ALLOWED_TO_MENTION` skills sit outside this ledger — they are
    exempt from every class and predate #410), and the Agent-class offenders
    must be *exactly* the keys of AGENT_MENTION_EXEMPT
    (each of which names the item that owns its removal), and no skill may carry
    a `selfmod_` name at all, since nothing is exempt from that matcher. A skill
    that minted a denylist phantom while sitting in the Agent ledger fails the
    main test instead, because these exemptions excuse one class and nothing
    else.
    """
    raw = _phantom_offenders(skill_files)
    agent_offenders = {n for n, hits in raw.items() if "Agent" in hits}
    retired_offenders = {n for n, hits in raw.items()
                         if any(h.startswith("selfmod_") for h in hits)}
    assert agent_offenders == set(AGENT_MENTION_EXEMPT), (
        "the Agent-tool-naming corpus and AGENT_MENTION_EXEMPT have diverged: an "
        "entry was added for a clean skill, or a skill was fixed and its "
        f"exemption left behind. offenders={sorted(agent_offenders)} "
        f"exempt=sorted({sorted(AGENT_MENTION_EXEMPT)})"
    )
    assert retired_offenders == set(), (
        f"active skills name retired selfmod_* tools: {sorted(retired_offenders)}"
    )


# ---------------------------------------------------------------------------
# The two phantom exemption sets, bounded by the corpus (#4363)
# ---------------------------------------------------------------------------


def _lint_module(tag: str):
    """`scripts/skill_lint.py` loaded by path, as `tests/test_skill_lint_gates.py` loads it.

    Called from inside the nodes, never at import: the script is not an importable
    module — its shipped invocation is `python …/scripts/skill_lint.py`, which puts
    `scripts/` on `sys.path` and not the repo root — and its body imports
    `app.data_root`, so a load at collection time would put an unrelated tripwire in
    front of every node in this file.

    That shipped invocation is also the process boundary this section straddles. The
    sweep runs in a shell-out from a worker job and reports through a JSON file, while
    pytest only ever reads this file's own literal, so the code graph sees no edge
    between the two exemption sets and a one-sided edit reads as local when it is not.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        tag, ROOT / "scripts" / "skill_lint.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _lint_source() -> str:
    """The sweep's own text, read as bytes-to-str so the seeded leg can edit it."""
    return (ROOT / "scripts" / "skill_lint.py").read_text(errors="replace")


def _lint_records():
    """`iter_active_skills()`'s records — the loader's own corpus walk."""
    from agent_mcp.skills import iter_active_skills

    return list(iter_active_skills())


def _lint_sweep_names() -> frozenset[str]:
    """The skills the weekly sweep actually walks."""
    return frozenset(record.name for record in _lint_records())


def _archived_skill_names() -> frozenset[str]:
    """Skills retired out of the walk into the dot-prefixed archive directory.

    Read off disk rather than spelled out, twice over. The bound has to enumerate what
    is unreachable instead of quoting a historical victim, and writing an archived name
    into either file this round edits would re-add the string the shipped verification
    greps both of them for (#4363).
    """
    archive = _primary_skill_root() / ".archived"
    if not archive.is_dir():
        return frozenset()
    return frozenset(
        entry.name for entry in archive.iterdir()
        if entry.is_dir() and (entry / "SKILL.md").exists())


def _corpus(skill_files: list[Path]) -> frozenset[str]:
    """The skill names this file's scan walks, derived the way the scan derives them.

    `path.parent.name` is what `_phantom_offenders` exempts against, so the bound is
    measured over exactly the population the gate applies it to and cannot drift from
    the scan it exists to bound.
    """
    return frozenset(path.parent.name for path in skill_files)


def _set_literal(source: str, name: str) -> set[str]:
    """The string members of a module-level `NAME = {...}` / `frozenset({...})`.

    Parsed from text so the seeded leg hands this the same reader it hands edited bytes,
    and so the two shapes the sets are written in — a bare `{...}` in this file, a
    `frozenset({...})` in the sweep — read as one thing.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
        if getattr(target, "id", None) != name:
            continue
        return {constant.value
                for constant in ast.walk(node.value)
                if isinstance(constant, ast.Constant)
                and isinstance(constant.value, str)}
    raise AssertionError(f"{name} is no longer an assignment in the source given")


def _dead_exemption_entries(label: str, exempt, walked) -> list[str]:
    """One complaint per entry of `label` naming a skill the walk does not yield.

    Shared by the live bound and its seeded leg on purpose: the thing under test is
    that one rule fires, and a complaint hand-written into the perturbation node would
    still pass if the bound itself stopped working.

    An entry the scan cannot reach is not inert. While it sits there the ledger reads
    as bounded, and its one live effect is to re-grant the exemption — with nobody
    deciding it again — to whatever skill next carries that name, whether it comes back
    from the archive, is renamed, or is newly written.
    """
    return [
        f"{label} exempts {entry!r}, which is not among the {len(walked)} skills the "
        f"scan walks: no live SKILL.md yields it (archived under a dot-prefixed "
        f"directory, renamed, or never installed). The entry shields nothing today and "
        f"re-grants the exemption the moment that name returns — delete it, or restore "
        f"the skill and say why. #4363"
        for entry in sorted(set(exempt) - set(walked))
    ]


def test_neither_phantom_exemption_set_outlives_the_corpus(skill_files):
    """#4363 clause 1: the bound #410 gave one exemption ledger now covers the other two.

    `AGENT_MENTION_EXEMPT` has been bounded by its corpus ever since —
    `test_the_live_corpus_defects_are_all_the_named_ones` above runs that scan with the
    exemption switched off and demands the offenders be exactly its keys. The two
    phantom sets carried no such check, and the drift it catches is not hypothetical:
    both named a plugin-authoring skill that has lived only under `skills/.archived/`
    since it was retired. Both walks skip dot-prefixed entries (`_active_skill_files`
    here, `agent_mcp/skills.py::iter_active_skills` in the sweep), so neither gate could
    ever have flagged it, and nothing reported the entry as unreachable.

    Each set is measured against the corpus of the gate that reads it: this file's
    `_active_skill_files()` for `ALLOWED_TO_MENTION`, the sweep's
    `iter_active_skills()` for `PHANTOM_EXEMPT`. They are deliberately NOT compared to
    each other — exempting a skill in one linter and not the other is allowed by the
    ruling recorded at `tests/test_autonomy_jobs_doc_claims.py:6880`, and a bound that
    enforced equality would silently revoke it.
    """
    lint_corpus, ci_corpus = _lint_sweep_names(), _corpus(skill_files)
    assert lint_corpus, (
        "the sweep's own corpus walk yielded nothing, so a bound measured over it "
        "would flag every entry for the wrong reason — a vault that is not where "
        "`iter_active_skills` looks — rather than for a genuinely dead exemption")

    complaints = (
        _dead_exemption_entries("PHANTOM_EXEMPT",
                                _set_literal(_lint_source(), "PHANTOM_EXEMPT"),
                                lint_corpus)
        + _dead_exemption_entries("ALLOWED_TO_MENTION", ALLOWED_TO_MENTION, ci_corpus))
    assert complaints == [], "\n".join(complaints)


def test_no_exemption_set_carries_an_archived_skill_and_losing_it_exposed_nothing(
        skill_files):
    """#4363 clause 2: the archived entry is gone, and its removal changed nothing.

    Three claims, because dropping an exemption is the kind of edit that is either inert
    or an outage and the diff alone cannot tell you which:

      * neither set names a skill sitting in the archive directory at all, which is the
        entry #4363 removed;
      * and neither names one that is archived AND unreachable, asserted separately
        because those are two questions. Measured 2026-11-19: of the 142 archived skills
        with a SKILL.md on this machine, 141 are archived-only and exactly one
        (`weekly-backlog-hygiene`) also has a live directory, so a rule that merely
        forbade archived names would reject an exemption for a restored skill and stay
        silent about a name that simply vanished. The bound keys on the walk; this node
        keys on the archive because clause 2 is about that one entry;
      * both scans still come back clean over the live corpus with six exemptions where
        they had seven: the CI half through this file's `_phantom_offenders`, the sweep
        half through the shipped `skill_lint.check_phantom_tools`, so the claim is made
        with the matcher that runs nightly and not with a reimplementation of it.

    What this node does NOT claim is that the removed entry was wrong when it was
    written. The comment it carried said that skill defined a plugin hook literally named
    `chat_send`, and an exemption for a live skill naming a real phantom name was correct;
    it went inert at archival. Nothing on this tree re-derives that — 24 of those 142
    archived SKILL.md files match the phantom pattern (measured 2026-11-19), so sweeping
    the archive cannot single out the one entry this clause is about. That is the argument for bounding
    the ledger by the corpus rather than by anyone's memory of why each line is there.
    """
    archived = _archived_skill_names()
    assert archived, (
        f"nothing lives under {_primary_skill_root() / '.archived'} on this machine, so this "
        "node would pass with no archived name to check against anything")
    lint_set = _set_literal(_lint_source(), "PHANTOM_EXEMPT")

    assert not (lint_set & archived), sorted(lint_set & archived)
    assert not (ALLOWED_TO_MENTION & archived), sorted(ALLOWED_TO_MENTION & archived)

    unreachable = archived - _corpus(skill_files) - _lint_sweep_names()
    assert unreachable, (
        "every archived skill is also inside a scanned corpus, so the two assertions "
        "above were vacuous and an archived-and-unreachable entry could not be told apart "
        "from a restored one by this node")
    assert not (lint_set | ALLOWED_TO_MENTION) & unreachable, sorted(
        (lint_set | ALLOWED_TO_MENTION) & unreachable)

    assert _phantom_offenders(
        skill_files, agent_exempt=frozenset(AGENT_MENTION_EXEMPT)) == {}, (
        "the CI scan gained an offender the moment the archived entry was dropped, "
        "which means a live skill does name a phantom tool after all")

    sweep = _lint_module("skill_lint_phantom_clause_two")
    assert set(sweep.PHANTOM_EXEMPT) == lint_set, (
        "the sweep's loaded value is not the literal parsed from its source, so "
        "`_set_literal` is reading the wrong assignment and the bound above is over "
        "bytes nobody runs")
    sweep_offenders = {}
    for record in _lint_records():
        body = (record.directory / "SKILL.md").read_text(
            encoding="utf-8", errors="replace")
        if hits := sweep.check_phantom_tools(record.name, body):
            sweep_offenders[record.name] = hits
    assert sweep_offenders == {}, (
        "the nightly sweep gained an offender the moment the archived entry was dropped "
        "from PHANTOM_EXEMPT")



def test_a_dead_entry_in_an_exemption_ledger_reddens_the_bound(skill_files):
    """#4363 clause 3: the bound is not vacuous — seeded bytes make it fire, exactly once.

    `test_growing_one_exemption_list_reddens_the_rail` demonstrates this discipline for
    the doc-claim rail; this is the same shape pointed at the corpus bound. The real text
    of both files is read, and in each one entry that IS in the corpus that gate walks is
    renamed to a name the walk does not yield:

      * the unedited bytes are judged clean by the same call first, so what fires the
        bound is the seeded edit and not a bound that fires at anything;
      * the edited bytes yield exactly ONE complaint, naming both the renamed entry and
        the set carrying it — `PHANTOM_EXEMPT` for the sweep's file,
        `ALLOWED_TO_MENTION` for this one. Which ledger drifted is the first thing an
        author needs, because the fix is a one-line delete in exactly one of them.
    """
    lint_bytes, ci_bytes = _lint_source(), Path(__file__).resolve().read_text(
        errors="replace")
    lint_corpus, ci_corpus = _lint_sweep_names(), _corpus(skill_files)

    for label, source, name, walked in (
            ("PHANTOM_EXEMPT", lint_bytes, "PHANTOM_EXEMPT", lint_corpus),
            ("ALLOWED_TO_MENTION", ci_bytes, "ALLOWED_TO_MENTION", ci_corpus)):
        assert _dead_exemption_entries(label, _set_literal(source, name),
                                       walked) == [], (
            f"{label} already trips the bound as shipped, so the seeded edit below "
            "cannot show what a single dead entry looks like")

        live = _set_literal(source, name) & set(walked)
        assert live, f"no entry of {label} is in its walked corpus to seed from"
        entry = sorted(live)[0]
        ghost = f"{entry}-archived"
        assert ghost not in walked, f"{ghost} is unexpectedly a live skill"

        seeded_text = source.replace(f'"{entry}"', f'"{ghost}"', 1)
        seeded = _set_literal(seeded_text, name)
        assert ghost in seeded and entry not in seeded, (
            f"the seeded rename matched nothing inside the {label} literal; the "
            "literal's shape moved and this node now proves nothing")

        complaints = _dead_exemption_entries(label, seeded, walked)
        assert len(complaints) == 1, f"expected one complaint, got: {complaints}"
        assert ghost in complaints[0] and label in complaints[0], complaints[0]


def _skill_candidates(name: str) -> list[Path]:
    """Where `name`'s SKILL.md could be, in the order the walk prefers it.

    The walker's own roots, read at call time — the same list `_active_skill_files()`
    walks — with the built-in root's folder ahead of them, so a probe asking after one
    skill cannot answer about a different tree than the fence scanned (#4365).
    """
    return list(dict.fromkeys(
        [root / name / "SKILL.md" for root in _skill_roots()]
        + [_primary_skill_root() / name / "SKILL.md"]))


def _web_lookup_skill_body() -> str | None:
    """The live `web-search-and-fetch` skill body, or None when the walk holds no
    such skill. Its candidate list is `_skill_candidates()`, the roots the walk reads;
    it used to rebuild the path from the module's hardcoded pair, which under a
    relocated vault looked in a tree the prompt was not serving.
    """
    for candidate in _skill_candidates("web-search-and-fetch"):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8", errors="replace")
    return None


def test_the_single_skill_probe_reads_the_roots_the_walk_reads(monkeypatch, tmp_path):
    """#4365 clause 3 (second half): the existence probe walks what the walk walks.

    A planted `web-search-and-fetch` carrying a marker only this node wrote, under a
    root the walker knows and the old hardcoded pair did not. A probe still reading the
    pair found the live vault's copy instead, so the marker — not the skill's mere
    existence — is what makes this able to fail.
    """
    from agent_mcp import skills as skills_mod

    planted = _planted_skill(
        tmp_path / "second-root", "web-search-and-fetch",
        "http_search is the real tool. marker: probe-roots-follow-the-walker\n\n"
        "## When to Use\nOnly from this fixture.\n")
    monkeypatch.setattr(skills_mod, "SKILLS_DIRS", [planted.parent.parent])
    assert _skill_candidates("web-search-and-fetch")[0] == planted, (
        f"the probe's candidate list did not follow the walker: "
        f"{[str(p) for p in _skill_candidates('web-search-and-fetch')]}")
    body = _web_lookup_skill_body()
    assert body is not None and "probe-roots-follow-the-walker" in body, (
        f"the probe read a different tree than the walk: {body!r}")


def test_web_lookup_skill_exists_and_names_the_real_tools():
    """The replacement for the archived `websearch` skill must be present and
    correct, or the phantom-name fix has no positive half."""
    body = _web_lookup_skill_body()
    if body is None:
        pytest.skip("web-search-and-fetch skill not installed on this machine")
    for tool in ("http_search", "http_fetch", "http_request"):
        assert tool in body, f"web-search-and-fetch must document {tool}"
    # The localhost carve-out has to stay: Bash + curl is correct there.
    assert "localhost" in body


# ─────────────────────────────────────────────────────────────────────────
# The same defect one level up: a skill naming a PATH that is not there.
# ─────────────────────────────────────────────────────────────────────────

#: Not `Path.home() / "obsidian"`: `gate._child_env` moves `$HOME` to a round home and
#: `Path.home()` follows it, while the vault is where the account puts it — the same
#: rule the block above the `app.paths` import gives for `DATA_ROOT` (#4365).
VAULT = ACCOUNT_HOME / "obsidian"

#: Checked-out source a doc may name. Anything else under the repo root is
#: runtime state (`_pipeline/`, `sessions/`, `*.db`, logs), which a run creates
#: and a checkout does not have — naming it is not drift.
CHECKOUT_PREFIXES = ("agent-services/", "agent_mcp/", "app/", "architecture/",
                     "eval/", "tests/", "web/")

#: Skill-local subdirectories, which resolve inside the skill's own folder as
#: well as at the repo root (`powerpoint/scripts/office/soffice.py`).
SKILL_LOCAL_PREFIXES = ("scripts/", "references/", "assets/")

RUNTIME_FIRST = ("_pipeline/", "autonomy-runs/", "sessions/", "data/", "logs/",
                 ".venvs/", ".local/")
#: Host material a checkout never carries. Certificates and keys join the list
#: because `agent-services/cert/` is gitignored by design — a private key in git
#: is the thing the ignore exists to prevent — so a doc naming ca.crt is naming
#: a file on the machine, not drift. Before this, `system-health-check` naming
#: the CA it signs client certs with was reported as an unresolved reference in
#: every worktree, which is a red node at base rather than a fixable claim.
RUNTIME_SUFFIXES = (".db", ".sqlite", ".jsonl", ".log", ".csv", ".lock", ".pid",
                    ".crt", ".key", ".pem", ".srl")

_LLOYD_PATH = re.compile(r"(?<![\w/.~-])(?:~|/home/[A-Za-z0-9_.-]+)/lloyd/([A-Za-z0-9_.\-/*]+)")
_OBSIDIAN_PATH = re.compile(r"(?<![\w/.~-])(?:~|/home/[A-Za-z0-9_.-]+)/obsidian/([A-Za-z0-9_.\-/*]+)")
_FENCE_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.S)
BACKTICKED = re.compile(r"`([^`\n]+)`")
# A .py path inside a command block: prose is conservative, but a command block
# that names a script means "run this script". Two arms, because the two kinds of
# operand claim a different root and so need different proof of it.
#
#: An `app/`, `tests/` or `eval/` script: a root the checkout alone has, so the
#: BLOCK still has to say `~/lloyd` (`_command_block_roots`) — a block teaching a
#: generic `pytest tests/test_auth.py` is not a claim about this tree. A `/` may
#: precede the operand, because `~/lloyd/app/x.py` is one path the whole way down
#: and its tail names a real checkout file.
_REPO_SOURCE_IN_COMMAND = re.compile(r"(?:^|[\s/])((?:eval|app|tests)/[A-Za-z0-9_./-]+\.py)")
#: A skill-local script: `python scripts/thumbnail.py` resolves inside the skill's
#: own folder (`SKILL_LOCAL_PREFIXES`), the same way `powerpoint/scripts/office/
#: soffice.py` does, so the operand itself carries the root and the block needs no
#: `~/lloyd`. Token-start anchoring is what keeps that from reading a path
#: COMPONENT as an operand: the match may begin a line or follow whitespace, a
#: quote or a backtick, never another segment. `/home/u/lloyd/skills/x/scripts/
#: gone.py` is one path rooted in `skills/x/`, and a row for `scripts/gone.py`
#: would accuse the skill folder of a script it never named. Measured on the live
#: corpus (2026-12-10, 414 docs): 13 marker-free fences carry such a component and
#: name NO token-start operand, so without the anchor all 13 are admitted and one
#: row that resolves nowhere is filed — `scripts/jupyter_live_kernel.py`, cut out of
#: `skills/jupyter-live-kernel/SKILL.md`'s `$HOME/…/scripts/jupyter_live_kernel.py`,
#: which would redden the unmarked corpus node for a path no doc cited.
_SKILL_LOCAL_IN_COMMAND = re.compile(r"(?:^|[\s'\"`])(scripts/[A-Za-z0-9_./-]+\.py)")

#: Where a document says it WRITES a path: a shell redirection, an output flag, or
#: an explicit `mkdir`. Read by `_declared_outputs`, which is what tells a path a
#: job creates apart from a path a job must open (#2157). `<` and a backtick are
#: out of the captured class, so a placeholder (`--report <path>`) yields nothing
#: usable rather than a shape that reads like a claim.
_OUTPUT_TARGET = re.compile(r"(?:>>?|--report|--output|--out|-o)\s+([^\s;|&)<`]+)")
_MKDIR_TARGET = re.compile(r"\bmkdir\s+(?:-{1,2}\w+\s+)*([^\s;|&)<`]+)")

#: Where a document says something is WRITTEN to a path in an English sentence
#: rather than at a shell write site (#2223). Read by `_prose_creation_sites`.
#: Creation verbs only, in any tense, and the path must be the token IMMEDIATELY
#: after the verb (one optional preposition, one optional opening quote), so
#: "read `~/lloyd/x`", "open `~/lloyd/x`" and "run `~/lloyd/x`" keep their rows.
#: `>`, `<`, `$` and `(` are outside the captured class, which is what makes a
#: placeholder (`<date>`) and a shell substitution (`$(date -u +%F)`) yield no
#: usable token instead of a shape that reads like a claim.
_PROSE_CREATION = re.compile(
    r"\b(?:wrote|written|writ(?:e|es|ing)|creat(?:e|es|ed|ing)|generat(?:e|es|ed|ing)"
    r"|sav(?:e|es|ed|ing)|emitt?(?:s|ed|ing)?|produc(?:e|es|ed|ing)"
    r"|append(?:s|ed|ing)?)\b"
    r"(?:\s+(?:to|into|onto|at|in|as|out))?"
    r"\s+[`'\"]?\s*([^\s;|&,)`'\"<>]+)", re.IGNORECASE)

#: Where a document quotes a raised exception whose payload IS the path
#: (`FileNotFoundError: /home/…/x`, `FileNotFoundError: [Errno 2] No such file or
#: directory: '/x'`) — #2223. Read by `_absence_record_sites`. Case-sensitive on
#: purpose: the exception's CamelCase is the whole signal that the text is a
#: runtime message and not the document's own citation. Nothing may sit between the
#: colon and the path except an errno bracket and quotes, so a message *about*
#: something else that happens to mention a path (`ValueError: bad key in
#: ~/lloyd/config.yaml`) captures nothing — only a message whose subject is the
#: path itself. The captured class is `_PROSE_CREATION`'s, so a placeholder or a
#: clipped quote yields no usable token rather than a shape that reads like a claim.
_ABSENCE_RECORD = re.compile(
    r"\b[A-Z][A-Za-z0-9_]{2,}(?:Error|Exception)\b"
    r":\s*"
    r"(?:\[[^\]\n]{1,40}\][^\n:]{0,40}:\s*)?"
    r"[`'\"]?\s*"
    r"([^\s;|&,)`'\"<>]+)")

#: Where a generated document states its own subject rather than citing a
#: location: the machine block
#: `scripts/maintenance/referential_integrity.py:466` appends to the
#: referential-integrity report — `<!-- ri:dangling ["<citing> -> <target>", ...] -->`,
#: the same block that script's own `_STATE_RE` (:364) reads back to diff one night's
#: report against the next. Read by `_dangling_subjects`. The report's entire content
#: is a list of cites that do not resolve, so a target it enumerates is a path the
#: document is ABOUT, not one it cites. Same polarity `_absence_record_sites` keys on
#: (who is talking), from the other side: there the speaker is a raised exception,
#: here it is a sweep that has just proved the path is gone. #2354: the run of that
#: job at 2026-10-07T12:00:54Z recorded `scripts/util/owed.py` and
#: `scripts/autonomy_status.py` as newly dangling, and the four path nodes went red on
#: the accuracy of that report, not on any drift.
_RI_DANGLING = re.compile(r"<!--\s*ri:dangling\s*(\[.*?\])\s*-->", re.S)

#: One line of that report's own enumeration: "- `<citing>:<line>` → `<target>` —
#: <how it was checked>", emitted for both the Dangling and the Exempt sections
#: (`referential_integrity.py:454` and `:458`, plus the Swept section #3637 added at
#: `:464`). Read by `_dangling_subjects`, and only
#: in a document that also carries the block above — the block is what proves the
#: bullet list is a generated sweep and not a hand-written doc full of arrows. The
#: target is the right-hand side ONLY: the citing half is the other document's
#: problem, asked about by the sweep itself, and a bullet never cites a path it is
#: reporting on.
_LEDGER_BULLET = re.compile(r"^\s*-\s*`[^`\n]*`\s*(?:→|->)\s*`([^`\n]+)`", re.M)

#: A trailing `:LINE` on one of those targets. The sweep spells its targets that way: the
#: Dangling and Exempt sections of
#: `scripts/maintenance/referential_integrity.py` emit their bullets at `:324` and `:328`
#: as `` - `citing:line` → `target:line` `` — the `target` field already carries the line
#: the cite sat on — and the `ri:dangling` keys at `:330` carry the same string, because
#: that block is a copy of the keys, not a re-spelling of the paths. Read by
#: `_classify_target`, for the reason #2484 measured: `_named_paths` classifies a
#: backticked token by cutting it at its FIRST colon, space or paren, so the row a
#: bullet yields is `repo:app/memory.py` while the target it enumerates came back
#: `app/memory.py:610`. Two spellings of one path, so the exemption never matched its
#: own row and the report went red on its own accuracy.
#:
#: Stripped shape is the whole rule: ONE colon, then digits, then the end. A range
#: (`:610-620`), a list (`:610,611`), a `#L610`, a bare word after the colon or a
#: clipped path each classify UNCHANGED and keep their row — a target the sweep did not
#: spell as a single line number is not a target it proved absent at a line, and an
#: exemption that widened to "everything after a colon" would swallow the half of the
#: corpus `_named_paths` cuts for the same reason it cuts it.
_TARGET_LINE_SUFFIX = re.compile(r":\d+$")

#: The marker left where something was cut short. `clip_skill_description` says so
#: of itself — "cut to at most `max_chars` characters, the cut marked with `…`"
#: (`app/prompt_builder.py:992-996`) — and `scripts/skill_lint.py:822` puts that clipped
#: string into a table cell of the report it emits, which is a document this guard
#: scans. `...` is the same event typed by a human.
CLIP_MARKERS = ("\N{HORIZONTAL ELLIPSIS}", "...")


def _truncated(cand: str, tail: str = "") -> bool:
    """True when `cand` is a quotation that ran out of room, not a path being named.

    Two shapes, one rule, because the marker lands on a different side per matcher:
    inside the candidate (the backticked class allows any non-backtick character, so
    it carries the marker through) or immediately after it (the two anchored classes
    stop at it, so the report's cell reads `…~/lloyd/agent-services/su…` and yields
    `agent-services/su`). Either way the text is not asserting that a file named
    `agent-services/su` should exist — it is quoting a real name that continues past
    what the budget allowed. A reference this guard cannot complete is not checkable
    against the checkout, so the honest verdict is "not a claim", the same verdict
    `_is_template` reaches for a `<slug>`; the alternative is a red node that no
    change to the code can clear.
    """
    return any(m in cand for m in CLIP_MARKERS) or tail.startswith(CLIP_MARKERS)

#: Every unresolved reference that existed on 2026-09-18, when this check was
#: written, across 230 skill/task files and 381 references. Same contract as
#: `KNOWN_UNFIXED` above: real drift, each one worth fixing, held out of the
#: assertion so an unrelated round is not blocked by prose it did not touch. A
#: NEW entry here is a regression; `autonomy/85-*` and `secondary-routing-eval`
#: are deliberately NOT in it — they are what item #1240 fixed, and
#: `test_the_secondary_routing_nightly_docs_are_clean` keeps them out.
#:
#: The three docs that named `scripts/vault/okf_taxonomy.CANONICAL_TYPES` came
#: out of this set on 2026-09-30 (#1899). They were never drift: `okf_taxonomy.py`
#: is in the checkout and binds `CANONICAL_TYPES`, which is what
#: `_dotted_module_ref` now proves before it lets a dotted reference go. A dotted
#: reference whose module or member really is absent still arrives here as a red
#: row, so nothing is exempted by writing its shape off.
#:
#: Two `system-health-check` rows left on 2026-10-08 (#2422), together with the
#: 9-line keep-comment that sat between them. That comment had done useful work: it
#: recorded why `tests/test_system_health_check_frontend_endpoint.py` left this set on
#: 2026-10-03 (#2129) — the path is in the checkout now, and an allowance for a file
#: that exists is how a ledger starts lying about what is owed — and then declared
#: that the two rows it sat between stayed, "because those paths are still absent and
#: still cited, at `check-components.md:57` and `:61`". #2422 deleted those two lines:
#: the first asserted a re-check of the supervisor table by a test file this repo has
#: never contained, and the second named a file that does not exist either. With the
#: citations gone each row was excusing nothing, which is the exact state that
#: comment's own closing sentence said a row must not outlive. The reason this
#: deletion is safe to make in a set nothing counts is that the same retirement is
#: pinned from the enforced side. In the ledger's own test file,
#: `tests/test_fact_identity_one_action_one_fact.py`, the node
#: `test_the_absent_script_ledger_holds_exactly_the_cited_debts`
#: asserts the exact `KNOWN_ABSENT_SCRIPTS` mapping, so the retired entry cannot
#: come back without a red node somewhere.
#:
#: Seven rows left on 2026-12-11 (#5115), and none of them is a repaired path:
#: every one of those files is still absent from the tree. What changed is the
#: prose. Four bodies had stopped naming their path at all (documentation-digester's
#: two `agent-services/llm/llama.cpp` rows, `entity-resolution-sweep`'s
#: `agent_mcp/memory.py`, `file-path-resolution`'s `inner-voice/system_prompt.md`),
#: the two `app/middleware/session_auth.py` rows had re-spelled theirs to
#: `src/middleware/session_auth.py` — `src/` is not a repo directory, so no `repo:`
#: row exists to carry — and `powerpoint` no longer names `scripts/office/soffice.py`
#: (it surfaced in #5071 only because prose backticked it). The fence therefore
#: yields 23 rows and the set holds those 23 and nothing else. Nothing on the
#: enforced side ever counted it that way: every consumer subtracts
#: `_unresolved() - PATH_KNOWN_UNFIXED`, never the reverse, which is how seven rows
#: outlived their citations in silence. These seven are pinned by
#: `test_a_retired_path_row_does_not_excuse_a_citation_that_is_gone`
#: below; a node over the whole ledger is the same subtraction turned around and a
#: decision about who pays for a stale row nobody wrote, which #5115 leaves open.
PATH_KNOWN_UNFIXED: set[str] = {
    "skills/ai-engineer-monitor/SKILL.md::vault:autonomy/75-ai-engineer-youtube-monitor.md",
    "skills/file-path-resolution/SKILL.md::repo:lloyd/inner-voice/system-prompt.md",
    "skills/file-path-resolution/SKILL.md::vault:lloyd/inner-voice/system-prompt.md",
    "skills/file-read-resilience/SKILL.md::vault:agents/idler/gateway.py",
    "skills/historical-knowledge-refresh/SKILL.md::repo:scripts/memory/extract-session-log.py",
    "skills/memory-path-scoping/SKILL.md::repo:scripts/memory/next-gen-memory/context_bundle.py",
    "skills/plan-mode-authoring/SKILL.md::repo:web/src/components/TagChip.tsx",
    "skills/poisoned-worker-troubleshoot/SKILL.md::vault:logs/autonomy_runs/run_",
    "skills/voice-clone-sample/SKILL.md::repo:references/ed/ed_001.wav",
    "skills/voice-clone-sample/SKILL.md::repo:references/ed/ed_002.wav",
    "skills/voice-clone-sample/SKILL.md::repo:references/ronan/ronan_001.wav",
    "skills/voice-clone-sample/SKILL.md::repo:scripts/start-cosyvoice-tts.sh",
    "skills/writing-plans/SKILL.md::repo:tests/path/to/test_file.py",
    # ── The ten rows the sibling widening brought in (item #4977, 2026-12-07) ──
    # Every one of these is a dead path in a SPILL SIBLING, which is why none of
    # them was ever ledgered before: the claims are real drift and the corpus was
    # not reading the file that holds them. They are carried, not forgiven — each
    # is prose that points a worker at a file no checkout contains, and the fix is
    # to correct the sibling (or name where the file really lives) and then delete
    # the row. `test_no_dead_path_in_a_skill_sibling_goes_ungraded` is the sweep
    # that keeps any eleventh row from arriving unlabelled. The four body-labelled
    # rows that no longer named a path in their own body left on 2026-12-11 (#5115,
    # in the set header above), so no row above this comment is one any more — which
    # is the state that made them worth deleting: a row whose cite is gone excuses
    # nothing, and ages with no node to say so. Do not let these become that.
    "skills/autonomy-data-pipeline/watermark-write-history.md::vault:backlog/data/autonomy-watermarks.json",
    "skills/entity-resolution-sweep/outputs-and-followups.md::repo:agent_mcp/memory.py",
    "skills/nightly-reflection-config/guardrails.md::repo:tests/test_skill_probe_rotation_bound.py",
    "skills/nightly-reflection-knowledge-write/steps-2b-2f.md::vault:knowledge/conversation/conversation-patterns-latest.md",
    "skills/nightly-reflection-knowledge-write/steps-2b-2f.md::vault:memory/conversation-patterns-latest.md",
    "skills/nightly-reflection-knowledge-write/steps-2b-2f.md::vault:memory/tool-patterns-latest.md",
    "skills/nightly-reflection-knowledge-write/steps-2b-2f.md::vault:projects/ai/research/conversation-patterns-latest.md",
    "skills/retrieval-eval/gold-leakage-history.md::repo:tests/skill_lint.py",
    "skills/retrieval-eval/label-agreement-history.md::repo:app/backlog.py",
    "skills/system-health-check/check-components.md::repo:tests/test_system_health_check_skill_fleet.py",
    # ── The one row #5245 carries, and the one polarity the fence cannot read ──────
    # Every other row in this set is a CITATION: the document means the path to be
    # there, and the debt is to put the file in the tree or move the sentence. This row
    # is the opposite polarity — the name is the SUBJECT of a sentence that declares it
    # absent. The bullet in `guardrails.md` beginning "A decline's reopen condition can
    # name an instrument that has no address" (added 2026-12-16 by Config Application
    # #40, on its own page) quotes a park's reopen condition needing "rule 3 of
    # `scripts/validate_skills.py`" and answers it with "No such script exists or ever
    # existed", the `find` over `~/lloyd` and `~/obsidian` and the
    # `git -C ~/lloyd log --all --oneline -- '*validate_skills*'` that the bullet
    # records as both empty — and this round re-ran the second one at base 33939a90 to
    # the same empty result — plus the two neighbours that really are in that
    # directory, `scripts/skill_lint.py` and `scripts/validate_skill_patch_queue.py`.
    # It is that file's own 2026-12-05 bullet ("an instrument-absence claim is a guess
    # at a filename") firing on the same class: a predicted instrument filename carried
    # as if it had an address. Nothing in the corpus is sent to the name; the absence IS
    # the entry's subject. A matcher that asks only "is the named path on disk" cannot
    # read that polarity, which is why one unlabelled row reddened the three
    # sole-violation nodes at base 33939a90 (#5245).
    #
    # The carry is conditional and `test_a_carried_phantom_name_row_is_still_a_phantom_name_row`
    # re-measures the condition on every run: stop declaring the name absent and the
    # sentence becomes an instruction, which is #85's defect and is not a ledger row.
    # Correcting the sibling itself is a vault write outside this round's authorised
    # paths, so the prose stays and the row carries it; when a vault round rewords the
    # bullet, the row and that node retire together.
    "skills/nightly-reflection-config/guardrails.md::repo:scripts/validate_skills.py",
}


#: The one folder under `skills/` whose notes are not instructions anyone
#: follows. A retired skill is moved to `skills/.archived/<name>/SKILL.md`, and
#: the corpus has always skipped it — but the archive also holds loose notes
#: (`skills/.archived/openclaw-subliminal-context.md`), which sit exactly one
#: level down and would otherwise be swept in by the sibling glob below.
ARCHIVED_SKILLS_DIR = ".archived"


def _doc_classes() -> tuple[list[Path], list[Path], list[Path]]:
    """The three file classes this fence walks: skill bodies, their one-level
    spill siblings, and autonomy task files.

    Exposed as three lists rather than folded into `_doc_files` so the floor node
    can name the pathlib count of EACH class. A single total would let the
    sibling class go to zero and still read as a healthy corpus size — which is
    the exact regression this widening exists to prevent.

    The sibling class is deliberately `skills/*/*.md` minus `SKILL.md`, one level,
    and not a recursive walk. A skill's own depth-2 folders
    (`skills/ascii-video/references/*.md`, `ml-paper-writing/templates/*.md`,
    `rubric-review/reviews/*.md`, `github-pr-workflow/{templates,references}/*.md`)
    are sample and template material, not the prose a worker obeys: the live tree
    holds 46 `.md` files at that depth outside the archive (37 under `references/`,
    8 under `templates/`, 3 under `reviews/`, 3 in three other depth-2 folders),
    any of which recursing would grade as an instruction.
    `test_the_corpus_glob_skips_a_depth_two_folder_and_the_archive`
    pins both halves of that boundary on a fixture, because on the live tree a
    recursive glob and this one differ only in files nobody is reading.
    """
    skill_bodies = sorted((VAULT / "skills").glob("*/SKILL.md"))
    siblings = [p for p in sorted((VAULT / "skills").glob("*/*.md"))
                if p.name != "SKILL.md" and p.parent.name != ARCHIVED_SKILLS_DIR]
    task_files = sorted((VAULT / "autonomy").glob("*.md"))
    return skill_bodies, siblings, task_files


def _doc_files() -> list[tuple[str, Path]]:
    """Every active SKILL.md, every one-level `*.md` beside one, and every
    autonomy task file, labelled vault-relative.

    The siblings joined the corpus for item #4977, and the reason is a cap, not a
    style preference. `SKILL_BODY_CHAR_CAP = 12_000`
    (`scripts/automod/vault_round.py:2980`) refuses a landing that *grows* an
    over-cap body (the arm at `:3091` is the growth-only `new_body >
    SKILL_BODY_CHAR_CAP` test, its comment at `:3092-3100` records #4936), so a
    nightly writer with more to say about an
    over-cap skill spills the addition into a sibling file —
    `skills/documentation-digester/fetch-method.md` and
    `skills/poisoned-worker-troubleshoot/` are that shape, at 23,289 B and
    19,435 B of body respectively on 2026-12-07. While this glob stopped at
    `SKILL.md`, that spill moved backticked path claims out of the graded surface
    in one prose commit and the fence went green on a corpus it was no longer
    reading: the #4829 / #4845 / #4976 class, measured live at 10 dead-path rows
    hiding in siblings on 2026-12-07 (`test_no_dead_path_in_a_skill_sibling_goes_ungraded`).

    A sibling is labelled `skills/<folder>/<sibling>.md`, so a violation names
    both the file that holds the claim and the skill that owns it, and the
    pre-existing `skills/<name>/SKILL.md::` ledger keys are untouched.
    `_unresolved_rows` derives `skill_dir` from the `skills/` prefix, so a sibling
    resolves its skill-local `scripts/…` and `references/…` candidates exactly as
    the body does.
    """
    skill_bodies, siblings, task_files = _doc_classes()
    out = [(f"skills/{p.parent.name}/SKILL.md", p) for p in skill_bodies]
    out += [(f"skills/{p.parent.name}/{p.name}", p) for p in siblings]
    out += [(f"autonomy/{p.name}", p) for p in task_files]
    return out


def _is_template(rel: str) -> bool:
    """A path that could not be opened by anyone, so it cannot be drift."""
    return (any(t in rel for t in ("<", "{", "*", "YYYY", "MM-DD", "..."))
            or rel.endswith(("-", ".", "/")))


#: What may follow the last dot of a `app/module.MEMBER` reference: an
#: identifier. Anything else (`.cpp`, `.tsx`, `.wav`) is a file extension and
#: stays a file claim, which is what keeps `references/ed/ed_001.wav` and
#: `web/src/components/TagChip.tsx` red under this rule.
_MEMBER_TAIL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")


def _bound_names(module: Path) -> frozenset[str]:
    """The names `module` binds at its own top level, read from its AST.

    Definitions, classes, assignments and imports — the module's own namespace,
    which is what a reader following `app/module.MEMBER` finds. Deliberately not
    a grep: a comment or a docstring that mentions `MEMBER` does not make the
    reference resolvable. A name bound only inside a `try:` or an `if` is not
    top-level and stays red, which is the pre-existing verdict for it, not a new
    one. An unreadable file or one that will not parse answers nothing, and
    nothing exempts — the fail-closed rule `_tree_ignores` follows.
    """
    try:
        tree = ast.parse(module.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return frozenset()
    out: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for tgt in targets:
                out.update(n.id for n in ast.walk(tgt) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                out.add(alias.asname or alias.name.split(".")[0])
    return frozenset(out)


def _dotted_module_ref(rel: str, candidates: list[Path]) -> bool:
    """True when `rel` is a Python dotted reference the checkout really resolves.

    `candidates` is the same list the file-existence probe just refused — one
    place the named file would have been, per root the scan knows.

    A doc that names ``app/run_acceptance.grade_run`` points at a member of
    `app/run_acceptance.py`, not at a file called `run_acceptance.grade_run` —
    a name no checkout can contain, because Python modules are files with ONE
    dot. `BACKTICKED` takes the whole token and the existence probe then looks
    for that file, so a reference that is correct Python was reported as drift:
    `autonomy/76-queue-health-check.md` reddened three nodes at base on
    2026-09-30 (item #1899), and three `PATH_KNOWN_UNFIXED` entries for
    `scripts/vault/okf_taxonomy.CANONICAL_TYPES` were the same shape — carried from
    2026-09-18 and out of the ledger the same day this rule started proving the
    module binds the member (the set header records them leaving on 2026-09-30,
    and `test_the_dotted_corpus_references_resolve_by_the_rule_and_not_by_a_ledger_entry`
    keeps them out).

    This is a resolution, not an exemption, and that is the difference from the
    arrow form #1454 refused: nothing here matches a *syntactic* shape and lets
    it through. The rule fires only when the tree proves BOTH halves — the module
    file exists AND it binds that name at its own top level — so a phantom member
    of a real module stays red. That is the #1240 defect one level deeper than
    the missing script: instructions naming something no run can call. Exemptions
    this file already accepts widen on a property of the tree (`_tree_ignores`)
    or on the text not being a claim at all (`_truncated`); this one narrows on
    the module's own contents.

    Last dot only, so `app/pkg/mod.ATTR` and `app/pkg.ATTR` (through a package
    `__init__.py`) resolve and a two-member tail like `app/mod.Class.method`
    keeps the old verdict rather than guessing. `repo:` rows only — a Python
    module lives in the checkout, and a `vault:` row's tree is the vault.
    """
    head, _, member = rel.rpartition(".")
    if not head or "/" not in head or not _MEMBER_TAIL.fullmatch(member):
        return False
    stem = head[head.rindex("/") + 1:]
    for named in candidates:
        # `named` is where the reference said the FILE would be, one candidate per
        # root the scan probes (repo root, then the skill's own folder), so the
        # module sits beside it under its own name — `app/pkg/mod.ATTR` asks
        # `app/pkg/mod.py`, and a skill-local `scripts/pkg.ATTR` asks inside the
        # skill, exactly as the file-existence probe two lines above does.
        module = named.parent / f"{stem}.py"
        if not module.is_file():
            module = named.parent / stem / "__init__.py"
        if module.is_file() and member in _bound_names(module):
            return True
    return False


def _named_paths(body: str, skill_dir: Path | None) -> set[tuple[str, str]]:
    """(tree, relative path) for each checkout- or vault-rooted path a doc names.

    Three syntactic shapes only, all of them unambiguous about their root: a
    `~/lloyd/…` or `~/obsidian/…` reference anywhere; a backticked
    repo-source-shaped token; and a `.py` operand inside a command block. The
    third comes in two arms (`_REPO_SOURCE_IN_COMMAND`,
    `_SKILL_LOCAL_IN_COMMAND`): a checkout-rooted operand still needs the block to
    say `~/lloyd`, a skill-local `scripts/…` one states its own root and does not.
    A bare relative word (`app/config.py`) in prose is not scanned — it is prose too
    often to be a check, and the whole reason this test is worth writing is
    that the check has no false positives to trade away.
    """
    out: set[tuple[str, str]] = set()
    for m in _LLOYD_PATH.finditer(body):
        if not m.group(1).startswith(RUNTIME_FIRST) and not _truncated(m.group(1),
                                                                      body[m.end():]):
            out.add(("repo", m.group(1)))
    for m in _OBSIDIAN_PATH.finditer(body):
        if not _truncated(m.group(1), body[m.end():]):
            out.add(("vault", m.group(1)))
    for tok in BACKTICKED.findall(body):
        s = tok.strip()
        if not s:
            continue
        core = re.split(r"[:\s(]", s, maxsplit=1)[0]
        if _truncated(core):
            continue
        if core.startswith(CHECKOUT_PREFIXES) or core.startswith(SKILL_LOCAL_PREFIXES):
            out.add(("repo", core))
    for block, repo_scoped in _command_block_roots(body):
        for m in _SKILL_LOCAL_IN_COMMAND.finditer(block):
            out.add(("repo", m.group(1)))
        if repo_scoped:
            for m in _REPO_SOURCE_IN_COMMAND.finditer(block):
                out.add(("repo", m.group(1)))
    return out


def _command_blocks(body: str) -> list[str]:
    """Command blocks a run is meant to copy: fenced, or markdown-indented.

    Just the blocks; `_command_block_roots` is the same scan with each block's
    root claim attached, and is what `_named_paths` reads.
    """
    return [block for block, _scoped in _command_block_roots(body)]


def _command_block_roots(body: str) -> list[tuple[str, bool]]:
    """(block, may_name_checkout_operands) for each command block a run copies.

    A block has to say what tree it lives in, or name an operand whose root it
    carries. For a fence that used to mean one literal: `~/lloyd` in the block,
    which is what makes a root claim unambiguous instead of a teaching example.
    It still means that for a checkout-rooted operand — `app/`, `tests/`,
    `eval/` exist only in the checkout, so a fence without the marker is a
    generic `pytest tests/test_auth.py` and stays unread. It no longer means
    that for a `scripts/…` operand, because that root is the SKILL's own folder
    (`SKILL_LOCAL_PREFIXES`), which no marker could have claimed: a skill telling
    a run to `python scripts/thumbnail.py deck.pptx` is describing its own
    directory, and the fence that says it is exactly the instruction #85's run
    followed. Requiring the marker there hid two dead cites in one skill body and
    left 16 fenced blocks across the corpus unread (#4991).

    The second element is the marker, not a property of the operand: an
    indented block has never needed it (`True` unconditionally, as before — the
    shape task #85 actually used was the indented one, and a scanner reading only
    fences passed the four phantom nights), and a fence that carries it is read
    for both arms exactly as it was. A marker-free fence is read for the
    skill-local arm only, so widening the door does not smuggle in the operands
    the marker exists to proof.

    Admission and extraction share `_SKILL_LOCAL_IN_COMMAND`, so a fence earns
    its way in by naming an operand that arm would actually return: no block is
    admitted that yields nothing, and a `scripts/…` that is only a path COMPONENT
    neither admits a block nor becomes a row.
    """
    out: list[tuple[str, bool]] = []
    for block in _FENCE_BLOCK.findall(body):
        marked = "~/lloyd" in block
        if marked or _SKILL_LOCAL_IN_COMMAND.search(block):
            out.append((block, marked))
    cur: list[str] = []
    for line in _FENCE_BLOCK.sub("", body).splitlines():
        if re.match(r"^[ \t]{4,}\S", line) or (cur and not line.strip()):
            cur.append(line)
            continue
        if cur:
            out.append(("\n".join(cur), True))
            cur = []
    if cur:
        out.append(("\n".join(cur), True))
    return out


#: One batched `git check-ignore` per scan. Like `_DIRTY_CACHE` this is reached
#: only once something is already missing, so a green suite still never shells out.
_IGNORE_QUERY_TIMEOUT_S = 20


def _tree_ignores(root: Path, relpaths) -> frozenset[str]:
    """The subset of `relpaths` that `root`'s OWN ignore rules exclude.

    Asked of git in one batched `--stdin` call rather than from a list kept here,
    which is what makes this a rule and not an enumeration: the answer is the
    tree's `.gitignore` plus `.git/info/exclude` plus any `core.excludesFile`, so
    the next path someone puts into a skill is classified by the same mechanism
    that classified the last one. `--no-index` because the question is "do the
    tree's ignore rules cover this path?", not "is this path tracked" — and the
    path is absent here by definition, since only absent paths reach this point.

    Every failure mode is fail-closed to `frozenset()`: git unaskable (not a
    repo, timeout, signal) exempts nothing and each absent reference stays
    reported. An exemption that widened when its own oracle could not be asked
    would be a guard reading its own missing input, the defect `lloyd/MEMORY.md`
    keeps a catalogue of.
    """
    paths = sorted({p for p in relpaths if p})
    if not paths:
        return frozenset()
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "--no-index", "--stdin"],
            input="\n".join(paths) + "\n",
            capture_output=True, text=True, timeout=_IGNORE_QUERY_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    # 0 = at least one path is ignored, 1 = none is. Anything else is git failing
    # to answer, which is the unaskable case above.
    if proc.returncode not in (0, 1):
        return frozenset()
    return frozenset(line.strip() for line in proc.stdout.splitlines() if line.strip())


def _present_at(repo: Path, rev: str, relpaths: list[str]) -> frozenset[str]:
    """The subset of `relpaths` that commit `rev` of `repo` carries, from one
    batched `cat-file`. Raises on a git that cannot answer; callers fail closed."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch-check=%(objecttype)"],
        input="".join(f"{rev}:{p}\n" for p in relpaths),
        capture_output=True, text=True, timeout=_IGNORE_QUERY_TIMEOUT_S, check=True)
    lines = proc.stdout.splitlines()
    if len(lines) != len(relpaths):
        raise subprocess.SubprocessError("cat-file answered a different number of lines")
    return frozenset(p for p, line in zip(relpaths, lines) if not line.endswith(" missing"))


def _landed_after_base(root: Path, live: Path, relpaths) -> frozenset[str]:
    """The subset of `relpaths` that `live`'s HEAD carries and the merge-base of
    `root`'s HEAD with it does not: files that landed on main AFTER this
    worktree's base, which a rebase brings in and nothing in the round can fix.

    The merge-base is what keeps this an exemption for the base and not for the
    branch: a file the round itself deleted is at the base and at live HEAD
    both, so it stays a violation. Every failure — git unaskable, the two trees
    sharing no history, a timeout — is fail-closed to `frozenset()`, the rule
    `_tree_ignores` follows and for the same reason.
    """
    paths = sorted({p for p in relpaths if p})
    if not paths:
        return frozenset()
    try:
        live_head = subprocess.run(
            ["git", "-C", str(live), "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, timeout=_IGNORE_QUERY_TIMEOUT_S,
            check=True).stdout.strip()
        base = subprocess.run(
            ["git", "-C", str(root), "merge-base", "HEAD", live_head],
            capture_output=True, text=True, timeout=_IGNORE_QUERY_TIMEOUT_S,
            check=True).stdout.strip()
        if not live_head or not base:
            return frozenset()
        return _present_at(live, live_head, paths) - _present_at(root, base, paths)
    except (OSError, subprocess.SubprocessError):
        return frozenset()


#: `<label>::repo:<path>` -> naming doc, for every reference the last scan set
#: aside as out of scope: at live HEAD, not at this worktree's base. Filled by
#: `_unresolved_rows` and read by `_drift_report`, so the tally says what was
#: dropped and why rather than dropping it silently (#1411).
_OUT_OF_SCOPE: dict[str, Path] = {}


def _row_parts(row: str) -> tuple[str, str]:
    """(tree, rel) out of a `<label>::<tree>:<rel>` row — the same split
    `_drift_report` uses to pull out the path a doc names."""
    tree, rel = row.split("::", 1)[1].split(":", 1)
    return tree, rel


def _declared_outputs(body: str) -> set[tuple[str, str]]:
    """(tree, rel) for each path the document says it CREATES in its own text.

    #85's defect was a run that could not open a file its instructions named, so
    this fence asks one question of a named path: is it on disk. That question is
    only well-posed of a path the doc *reads*. A job that writes a report has to
    name the path it writes before the report exists — that is what a `--report`
    argument and a `mkdir -p` are for — and on the night such a job is filed its
    output is by definition absent, which is the red node that went out over
    `referential-integrity-ledger` (#2157): two committed docs, three nights of
    rounds refused by their own not-yet-run outputs.

    So an absent path is not drift when the same document puts it at a write
    site. Deliberately narrow:

      * the creation site must be in the **same document** — a `mkdir` anywhere
        else in the corpus exempts nothing, so this cannot become a corpus-wide
        list of paths nobody has to maintain;
      * the path must be checkout- or vault-rooted (`~/lloyd/…`, `~/obsidian/…`),
        which is the same root claim `_named_paths` requires; `$HOME/…`, `./out`
        and a bare word normalize to nothing and stay drift;
      * it is an **exact** path, not a prefix: `mkdir -p ~/obsidian/autonomy`
        would otherwise exempt every report anyone files under `autonomy/`.

    Fail-closed on anything odd: an unparseable token, a placeholder (`<path>`,
    `$(date)`) and a clipped quote all yield no entry, so the worst a malformed
    creation statement can do is leave the row it would have left.
    """
    out: set[tuple[str, str]] = set()
    for pat in (_OUTPUT_TARGET, _MKDIR_TARGET):
        for tok in pat.findall(body):
            for rx, tree in ((_LLOYD_PATH, "repo"), (_OBSIDIAN_PATH, "vault")):
                m = rx.fullmatch(tok)
                if m is not None and not _truncated(m.group(1)):
                    out.add((tree, m.group(1)))
    return out


def _prose_creation_sites(body: str) -> set[tuple[str, str]]:
    """(tree, rel) for each path a document names as the thing its subject WRITES,
    stated in prose rather than at a flag, a redirection or a `mkdir`.

    #2157 taught the fence that a path the doc *creates* is an output and not a
    citation, but only read it off shell syntax, which is the shape a command puts
    an output in. A task file recording what a finished run did states the same
    fact in English. `autonomy/96-djev-name-prior-probe.md` has "It wrote
    `/home/alansrobotlab/lloyd/eval/djev/name_prior_2026-10-04.json` and left
    `name_prior_2026-09-24.json` untouched": a history sentence about the report
    the probe produced, which is untracked in the code tree because the task's own
    Never list bars it from `git add`. A worktree never holds an untracked file, so
    that true sentence was a dead-path row, and because the report is dated the row
    arrived again every week — the three nodes that assert their own planted
    violation is the SOLE drift went red with it (#2223).

    The same three scopes `_declared_outputs` keeps, for the same reasons: the
    statement must be in the **same document**; the path must be checkout- or
    vault-rooted, so `$HOME/…`, `./out` and a bare relative word normalize to
    nothing and stay drift; and it must be an **exact** path, so a sentence about
    writing a directory exempts no file inside it. Fail-closed on anything odd: a
    placeholder (`<date>`), a shell substitution and a clipped quote each yield no
    entry, so the worst a malformed sentence can do is leave its own row.

    What this is NOT is a tense detector: it reads one statement type, and a
    document recording that a path was REMOVED or swept is outside it. #2026 ruled
    on that shape — an incident note quoting two strays the sweep had deleted, each
    sentence true and each path dead — and the remedy was to reword the prose, which
    is still what `scripts/util/skill_path_findings.py` advises. A deletion record
    names the path as its subject's *content*; a creation record names it as the
    subject's *product*, and only the second one has to be written before it can be
    read. The polarity question that is NOT settled by tense — a passage whose
    speaker is a raised exception, saying in so many words that the path could not
    be opened — is `_absence_record_sites`, which keys on who is talking rather
    than on when.
    """
    out: set[tuple[str, str]] = set()
    for m in _PROSE_CREATION.finditer(body):
        for rx, tree in ((_LLOYD_PATH, "repo"), (_OBSIDIAN_PATH, "vault")):
            full = rx.fullmatch(m.group(1))
            if full is not None and not _truncated(full.group(1)):
                out.add((tree, full.group(1)))
    return out


def _creation_sites(body: str) -> set[tuple[str, str]]:
    """Every path the document says it puts somewhere: shell write sites plus
    prose creation records (#2157, #2223).

    One definition of the creation half, joined to the absence-record half by
    `_recorded_sites`, which is the name
    `scripts/util/skill_path_findings.py` loads to keep its report leg from printing
    a finding for a path the node exempts: two copies of "does this sentence cite a
    living path, or record one?" is how the writer and the node start disagreeing
    about the same document.
    """
    return _declared_outputs(body) | _prose_creation_sites(body)


def _absence_record_sites(body: str) -> set[tuple[str, str]]:
    """(tree, rel) for each path that appears ONLY as the payload of a quoted
    exception — text whose speaker is a runtime message, not the document.

    `autonomy/76-queue-health-check.md`'s Activity Log carries, from
    `run_76_20261005_130005`: "…shows the errored call: `FileNotFoundError:
    /home/alansrobotlab/obsidian/memory/scratchpads/2f363115-b9bf-4cfa-8c4f". The
    node read that as drift: a doc naming a path that is not on disk. But the
    sentence is the fence's own verdict, already published — the file could not be
    opened — and a check that goes red because a document faithfully reported an
    absence is red about the report, not about the path. This is the polarity half
    of #2223, the one tense cannot carry: "It wrote `x`" and "`FileNotFoundError:
    x`" are both past tense and opposite in direction, so the rule keys on who is
    talking.

    It also cannot be fixed at the source the way #2026's incident note could. That
    line is one bullet of an Activity Log the autonomy harness appends after every
    run of task 76, and the writer clips the bullet mid-path with no `…` to mark it
    (the row ends `-c4f` where the file it quotes was `…-c4f.md`), so no rewording
    survives the next run. A hand-kept entry would be worse: `PATH_KNOWN_UNFIXED`
    cannot hold a UUID per incident (#2207's own lesson for this corpus).

    Narrowed to the payload position, and fail-closed like its siblings: the path
    must be checkout- or vault-rooted and exact, so a relative word, `$HOME/…` or a
    placeholder exempts nothing; the exception must name the path as its whole
    payload (an errno bracket and quotes are the only thing allowed between the
    colon and it), so a message that merely mentions a path keeps its row; and the
    exemption is per-path in the same document, so a page that quotes one error and
    then tells a run to open the same missing file is caught by that second
    sentence.
    """
    out: set[tuple[str, str]] = set()
    for m in _ABSENCE_RECORD.finditer(body):
        for rx, tree in ((_LLOYD_PATH, "repo"), (_OBSIDIAN_PATH, "vault")):
            full = rx.fullmatch(m.group(1))
            if full is not None and not _truncated(full.group(1)):
                out.add((tree, full.group(1)))
    return out


def _dangling_targets(body: str) -> set[tuple[str, str]]:
    """(tree, rel) for each path a referential-integrity report is ABOUT — its own
    enumeration, read from its `ri:dangling` machine block and from the bullets beside
    it — and only once that block parses as a JSON list (#2354).

    A document whose block is missing or unreadable gets nothing at all, so a
    hand-written note full of arrows changes nothing and a half-written report cannot
    exempt a path by being malformed: the block, emitted by
    `scripts/maintenance/referential_integrity.py:466` and read back by that script's
    own `_STATE_RE` (:364) to diff one night against the next, is what proves the bullet
    list is a generated sweep rather than prose a reader follows. Inside such a document
    BOTH surfaces are its subject, because they are the same enumeration — the machine
    block carries only the day's dangling keys while the bullets also carry the Exempt
    section (`:325`), and a path the sweep filed as exempt is a path it proved absent
    and then decided was nobody's cite. Reading only the block would leave the other
    half of that document's own list to go red on the next sweep, which is the failure
    this rule exists to end. Same polarity as `_absence_record_sites` (who is talking),
    from the other side: there the speaker is a raised exception naming a missing file,
    here a sweep that has just proved the path is gone from every root it could sit in.

    Narrowed to fail closed like its siblings. Only the target half of a
    `"<citing> -> <target>"` entry counts, so the document a row is ABOUT is never
    exempted by it, and a bullet's left-hand `` `citing:line` `` is never a target. A
    target is classified the way `_named_paths` classifies a backticked token, so it
    lands in the ONE tree it is spelled in: a report listing `lloyd/x.py` does not also
    excuse a skill's claim about `obsidian/x.py`, and a bare `scripts/x.py` cannot
    claim the vault half. A clipped target, a non-string entry, a block that is not a
    JSON list and a target the scanner could not have produced each yield nothing, so
    the worst a malformed report can do is leave its own rows red.

    What this does NOT do is silence the document. Its PROSE stays citations: the line
    naming the instrument that wrote it
    (`scripts/maintenance/referential_integrity.py`) and any path its sentences name are
    still rows if those paths go, which
    `test_what_a_dangling_ledger_lists_makes_no_row_and_what_its_prose_names_does` pins
    on a fixture and `test_the_live_dangling_report_loses_its_own_rows_and_nothing_else`
    pins on the real report. And it is per-document: `_recorded_sites` is called one body
    at a time, so a skill may still drift a path the ledger happens to list, which
    `test_a_path_the_ledger_lists_still_reads_as_drift_in_a_skill` pins.
    """
    m = _RI_DANGLING.search(body)
    if m is None:
        return set()
    try:
        entries = json.loads(m.group(1))
    except ValueError:
        return set()
    if not isinstance(entries, list):
        return set()
    out: set[tuple[str, str]] = set()
    for raw in _LEDGER_BULLET.findall(body):
        pair = _classify_target(raw)
        if pair is not None:
            out.add(pair)
    for entry in entries:
        if not isinstance(entry, str) or " -> " not in entry:
            continue
        pair = _classify_target(entry.split(" -> ", 1)[1])
        if pair is not None:
            out.add(pair)
    return out


def _classify_target(raw: str) -> tuple[str, str] | None:
    """`(tree, rel)` for one path string a report names, resolved the way
    `_named_paths` resolves a backticked token — rooted in the checkout, rooted in the
    vault, then a bare `lloyd/…`/`skills/…` string as checkout-only. `None` for anything
    the scanner could not have produced as a row, so it exempts nothing: a root the
    test does not model (`~/lloyd-data/…`, `$HOME/…`), a bare name with no tree-bearing
    prefix, a clipped path.

    A trailing `:LINE` is removed before any of that, because it is not part of the path
    (#2484). The sweep writes a target as the cite it found, line included, and
    `_named_paths` has already cut its own row at the first colon — so a target that kept
    the suffix named a path no row asked about, and the report red on the paths it exists
    to enumerate: `app/memory.py:610` and `app/memory.py` are one target, and both the
    suffixed and the suffix-free spelling have to reach the same pair for the exemption to
    be a rule rather than a coincidence about whichever shape the day's dangling paths
    happened to take. Stripping is the one shape `_TARGET_LINE_SUFFIX` accepts, so
    everything else about `raw` still decides the answer it decided before."""
    target = raw.strip().strip("`")
    if not target or _truncated(target):
        return None
    target = _TARGET_LINE_SUFFIX.sub("", target)
    for rx, tree in ((_LLOYD_PATH, "repo"), (_OBSIDIAN_PATH, "vault")):
        full = rx.fullmatch(target)
        if full is not None:
            return (tree, full.group(1))
    if target.startswith(CHECKOUT_PREFIXES) or target.startswith(SKILL_LOCAL_PREFIXES):
        return ("repo", target)
    return None


def _recorded_sites(body: str) -> set[tuple[str, str]]:
    """Paths the document mentions without citing them as living somewhere: what
    its subject writes (`_creation_sites`, #2157 + #2223), what a quoted exception
    says is missing (#2223), and what a referential-integrity report enumerates as its
    own subject (`_dangling_targets`, #2354).

    The one name `_absent_refs` consults, and the one name
    `scripts/util/skill_path_findings.py` subtracts from its bench leg, so the
    writer-side CHECK and the unmarked node cannot diverge on a sentence. Adding a
    mention type means adding it here, once.
    """
    return (_creation_sites(body) | _absence_record_sites(body)
            | _dangling_targets(body))


def _absent_refs(label: str, body: str, skill_dir: Path | None) -> set[str]:
    """`<label>::<tree>:<path>` for each path `body` names that is not on disk.

    One document's worth of `_unresolved_rows`, before the two tree-level
    exemptions (ignore rules, landed-after-base) are applied. Split out so the
    writer side can ask the same question of a body that is not on disk yet:
    `scripts/util/skill_path_findings.py` runs this over the STAGED text of a
    skill inside `vault-commit.sh`, which is where a nightly job that re-adds a
    removed path is told so before its commit turns this file red on main
    (#1969). One rule, two callers — a second copy of it there would drift.
    """
    out: set[str] = set()
    recorded: set[tuple[str, str]] | None = None
    for tree, rel in _named_paths(body, skill_dir):
        if _is_template(rel) or "/" not in rel or rel.endswith(RUNTIME_SUFFIXES):
            continue
        if tree == "vault":
            roots = [VAULT / rel]
        else:
            roots = [ROOT / rel]
            if skill_dir is not None:
                roots.append(skill_dir / rel)
        if any(r.exists() for r in roots):
            continue
        # Only an absent path is asked whether the doc records it, so the green
        # path stays free of this scan — the rule `_DIRTY_CACHE` follows. A
        # creation site counts whether it is written as a flag, a redirection, a
        # `mkdir` or an English sentence, and an absence record counts a path a
        # quoted exception says could not be opened (#2157, #2223).
        if recorded is None:
            recorded = _recorded_sites(body)
        if (tree, rel) in recorded:
            continue
        if tree == "repo" and _dotted_module_ref(rel, roots):
            continue
        out.add(f"{label}::{tree}:{rel}")
    return out


def _unresolved_rows() -> dict[str, Path]:
    """`<label>::<tree>:<path>` -> the doc file that names it, for every named
    path that is not on disk.

    The doc is kept alongside the row, not thrown away: to say *why* a
    reference is missing, the diagnosis has to ask that file's own repo whether
    the copy on disk is committed (item #1264).

    A `repo:` reference the tree itself ignores is dropped before the comparison
    (item #1403), because such a path is not checkable from a worktree at all: a
    round's tree is `git worktree add` from HEAD, which by construction holds no
    ignored file. `qmd/dist/cli/qmd.js` — present in the live checkout, named by
    `skills/qmd-index-maintenance/SKILL.md` since vault commit `3d0738d1`, and
    ignored by `.gitignore` `/qmd/` — was therefore red in every round and green
    in `~/lloyd`, three nodes, since the two negative controls assert their
    planted violation is the SOLE drift and that row rode along with theirs.
    `RUNTIME_SUFFIXES` above already exempts by *suffix* for the same reason ("a
    file on the machine, not drift"); this exempts by *ignore rule*, which needs
    no entry per doc and so cannot be re-broken by one prose commit. `vault:`
    rows are never exempted here: their tree is the vault, whose ignore rules are
    not the ones this asks.

    The corpus is the LIVE vault while the tree is whatever checkout this file
    runs from, and the two are only the same age in `~/lloyd` (item #1411). A
    skill that names `architecture/desktop.md` the day it lands is correct
    against `main` and a dangling reference in every open round whose base
    predates that commit — 213 refused gate rows on 2026-09-23 alone, and the
    base probe faithfully reproduces it, because the skew is a property of the
    checkout and not of the diff. So in a worktree (`IS_WORKTREE`) a `repo:`
    reference that live HEAD carries and this worktree's base does not is set
    aside into `_OUT_OF_SCOPE` rather than counted: a rebase resolves it and no
    edit here can. `_landed_after_base` says why the merge-base, not the base
    itself, is the second side of that comparison. Never applied outside a
    worktree, where the tree IS what the vault was written against.

    A `repo:` path that is absent AS A FILE is not yet drift: `_dotted_module_ref`
    asks the checkout whether the reference instead resolves as a Python dotted
    name, and only an answer of "no module, or no member" makes it a row (#1899).
    A `vault:` row is never asked, because a Python module lives in the checkout.
    """
    _OUT_OF_SCOPE.clear()
    bad: dict[str, Path] = {}
    for label, path in _doc_files():
        body = path.read_text(encoding="utf-8", errors="replace")
        skill_dir = path.parent if label.startswith("skills/") else None
        for row in sorted(_absent_refs(label, body, skill_dir)):
            bad[row] = path
    ignored = _tree_ignores(ROOT, [_row_parts(r)[1] for r in bad
                                   if _row_parts(r)[0] == "repo"])
    if ignored:
        bad = {r: d for r, d in bad.items()
               if not (_row_parts(r)[0] == "repo" and _row_parts(r)[1] in ignored)}
    if IS_WORKTREE:
        landed = _landed_after_base(ROOT, LIVE_CHECKOUT,
                                    [_row_parts(r)[1] for r in bad
                                     if _row_parts(r)[0] == "repo"])
        for r in list(bad):
            if _row_parts(r)[0] == "repo" and _row_parts(r)[1] in landed:
                _OUT_OF_SCOPE[r] = bad.pop(r)
    return bad


def _unresolved() -> set[str]:
    """`<label>::<tree>:<path>` for every named path that is not on disk."""
    return set(_unresolved_rows())


_GIT_TIMEOUT_S = 20

#: One `git status` per working tree per run, keyed by tree root. Only consulted
#: on a violation, so a green suite never shells out.
_DIRTY_CACHE: dict[str, frozenset[str]] = {}


def _git_status(worktree: str) -> frozenset[str]:
    """Repo-relative paths with uncommitted changes in `worktree` — index,
    worktree, or untracked. Empty if git cannot be asked."""
    if worktree not in _DIRTY_CACHE:
        try:
            proc = subprocess.run(
                ["git", "-C", worktree, "status", "--porcelain"],
                capture_output=True, text=True, timeout=_GIT_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            proc = None
        rows: set[str] = set()
        if proc is not None and proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if len(line) < 4:
                    continue
                p = line[3:].strip('"')
                # A rename reports `old -> new`; the new path is the live one.
                if " -> " in p:
                    p = p.split(" -> ", 1)[1]
                rows.add(p)
        _DIRTY_CACHE[worktree] = frozenset(rows)
    return _DIRTY_CACHE[worktree]


def _uncommitted_edit(doc: Path) -> tuple[str, str] | None:
    """(working-tree root, repo-relative path) if `doc` is an uncommitted edit.

    Asked of the file's own tree rather than of `VAULT`, because uncommitted is
    a property of the document's repo and `~/obsidian` is a live tree with no
    worktree of its own. None means committed, outside any repo, or git
    unaskable — the last deliberately falls in with committed, so a diagnosis
    that cannot read git costs the check nothing in leniency (clause 2).
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(doc.parent), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=_GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    top = proc.stdout.strip() if proc.returncode == 0 else ""
    if not top:
        return None
    try:
        rel = str(Path(doc).resolve().relative_to(Path(top).resolve()))
    except ValueError:
        return None
    dirty = _git_status(top)
    if rel in dirty:
        return (top, rel)
    # An untracked *directory* is reported as `dir/`, not file by file, so a new
    # skill's SKILL.md — the likeliest source of a doc-ahead-of-code skew — is
    # under an entry here rather than an entry itself.
    parts = rel.split("/")
    for i in range(1, len(parts)):
        if "/".join(parts[:i]) + "/" in dirty:
            return (top, rel)
    return None


def _tracked_at_head(top: str, rel: str) -> bool | None:
    """Whether `top`'s HEAD holds `rel` at all. None when git cannot say, which
    the caller words as the tracked case — the hint that costs least if wrong."""
    try:
        return rel in _present_at(Path(top), "HEAD", [rel])
    except (OSError, subprocess.SubprocessError):
        return None


def _drift_report(drift: set[str]) -> str:
    """Say why each unresolved reference is missing.

    Two causes used to print identically, and they need opposite answers. "The
    doc is committed and the file it names never landed" is item #1240's defect
    — put the file in the repo or fix the doc. "The doc naming it is an
    uncommitted edit in the vault working tree" is item #1264's: the instruction
    was written ahead of anything committed, so the code gap may not exist at
    all, and the vault edit is the thing to commit or revert. A red node in
    `~/lloyd` cannot be attributed to or reverted by a commit if the second case
    is reported as the first, which is how four rounds on 2026-09-19 were refused
    for a skew no commit had produced.

    A third case is the uncommitted edit's limit (#1411): a naming file that is
    NEW — untracked, in no commit at all, the shape of a skill written today.
    The tracked-file hint (`git show HEAD:<rel> | grep -c`) necessarily says 0
    for it and then offers two remedies that both fail: committing keeps the
    citation and stays red (`test_a_committed_doc_naming_an_absent_file_still_
    goes_red_alone` is what pins that), reverting deletes a skill somebody
    wrote. So that case gets its own sentence, pointing at the cited path.

    This function only *explains*. The assertion it feeds still requires an
    empty drift either way — the diagnosis adds no leniency. The one thing it
    adds is the tally of rows the scan set aside as out of scope, so a red
    report in a worktree also says which references it deliberately did not
    count.
    """
    rows = _unresolved_rows()
    gaps: list[str] = []
    skews: list[tuple[str, str, str]] = []
    for row in sorted(drift):
        doc = rows.get(row)
        un = _uncommitted_edit(doc) if doc is not None else None
        if un is None:
            gaps.append(row)
        else:
            skews.append((row, un[1], un[0]))
    parts: list[str] = []
    if gaps:
        parts.append(
            "skills or autonomy tasks name paths that are not in this checkout: "
            f"{gaps}. Either put the file in the repo, point the doc at where it "
            "really lives, or — only for pre-existing drift this round did not "
            "touch — add it to PATH_KNOWN_UNFIXED with a reason.")
    for row, rel, top in skews:
        # What the doc names, pulled out of the row itself (`label::tree:path`),
        # so the command a reader pastes has no placeholder left in it.
        named = row.split("::", 1)[1].split(":", 1)[1]
        if _tracked_at_head(top, rel) is False:
            parts.append(
                f"{row}: the naming file {rel} is NEW and UNTRACKED in the working "
                f"tree at {top} — a working-tree skew with no committed copy to "
                "compare against, so this row is not evidence that the code never "
                "landed. Committing that file keeps the citation and stays red; "
                "reverting it deletes a file someone wrote. The fix is on the cited "
                f"side: put {named} in the repo or point the doc at where it really "
                "lives — and if it is already at live HEAD, a rebase clears this row.")
            continue
        parts.append(
            f"{row}: the naming file {rel} is an UNCOMMITTED EDIT in the working "
            f"tree at {top} — a working-tree skew, so this row is not evidence "
            "that the code never landed. The path may be named only by text no "
            "commit has yet. Ask the committed copy first: "
            f"`git -C {top} show HEAD:{rel} | grep -c '{named}'` — and if that "
            "says 0, committing or reverting that one vault file is the fix, not "
            "adding the path to PATH_KNOWN_UNFIXED.")
    if _OUT_OF_SCOPE:
        parts.append(
            f"OUT OF SCOPE for this worktree, not counted: {sorted(_OUT_OF_SCOPE)} "
            f"— each names a file at live HEAD ({LIVE_CHECKOUT}) that this "
            "checkout's base predates. A rebase resolves them; nothing here needs "
            "fixing for them.")
    return "\n".join(parts)


def test_no_active_skill_or_task_names_a_path_absent_from_the_checkout():
    """Task #85 "succeeded" four nights running while its named script was not
    in the tree: the run found the filename in its instructions, could not open
    it, improvised a scratch `git worktree` of an unmerged branch, measured an
    `app/` three days older than production, and reported numbers. Nothing in
    the suite could see that, because no test asked whether a path a doc names
    exists (item #1240).

    Deliberately unmarked — not `live_vault` — like the phantom-tool test above
    it mirrors. That is the point of the ledger: without it, this assertion
    would block unrelated rounds for prose they did not write, and a check that
    blocks the wrong thing gets disabled.

    The message is `_drift_report`, because on 2026-09-19 four rounds were
    refused by a violation that no commit had produced: a skill edited in the
    vault working tree and never committed, naming a script still on an
    unmerged branch. Same red, opposite fix, and nothing in the text
    distinguished them (item #1264).
    """
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == set(), _drift_report(drift)


# ── #4977 — the corpus is the skill FOLDER, not just its SKILL.md ───────────
#
# A body over `SKILL_BODY_CHAR_CAP` spills its next paragraph into a sibling
# (`scripts/automod/vault_round.py:2980` refuses a *growth* of an over-cap body, arm at `:3091`),
# so grading only `SKILL.md` means a fold silently moves path claims out of the
# graded surface. These nodes are the boundary of the widening and its teeth.

#: The planted dead path, shaped like a real one (`tests/` is in
#: `CHECKOUT_PREFIXES`, so it is classified `repo:` the way a real citation is).
_PLANTED_4977 = "tests/a_dead_path_4977_planted.py"

#: The exact command shape `test_the_path_check_goes_red_on_a_reference_it_should_see`
#: uses, so a row here comes from the same matcher a live drift row goes through
#: and not from a shape only a fixture has. `.venvs/` is exempt by `RUNTIME_FIRST`,
#: which is why that control can assert its planted row is the only one.
_PLANTED_4977_CMD = f"    cd ~/lloyd && .venvs/lloyd/bin/python {_PLANTED_4977} --once\n"


def _planted_4977_skill(tmp_path: Path, *, body: str, sibling: str) -> Path:
    """A fixture skill folder holding one body and one spill sibling, nothing else."""
    folder = tmp_path / "skills" / "planted-4977"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: planted-4977\ntype: skill\nstatus: active\n---\n"
        f"# Planted\n\n{body}", encoding="utf-8")
    (folder / "spill.md").write_text(f"# Spill\n\n{sibling}", encoding="utf-8")
    return folder


def test_the_path_corpus_floors_on_its_three_classes():
    """Clause 1: the corpus is three classes, and a floor that names each count.

    One total would not do: `_doc_files()` returning 286 files while the sibling
    class sat at zero is precisely the regression this item exists to catch, and a
    single-number floor cannot see it. Each assertion below therefore names the
    pathlib count of its OWN class, measured off `_doc_classes()` —
    223 bodies + 119 one-level siblings + 63 autonomy files on 2026-12-07, floored
    well under so an archived skill reddens nothing. (The item's triage cites 120
    siblings: that sweep used a bare `*/*.md` and so counted
    `skills/.archived/openclaw-subliminal-context.md`, which this class excludes.)

    The last two assertions are the exclusion half, read off the live tree: every
    graded skill file sits directly in `skills/<folder>/` (so nothing from
    `references/`, `templates/` or `reviews/` is in here), and none comes from
    `.archived`.
    """
    bodies, siblings, tasks = _doc_classes()
    labelled = _doc_files()

    assert len(bodies) >= 200, (
        f"the corpus walked only {len(bodies)} skill bodies, under the floor of 200 "
        "(there were 223 on 2026-12-07); a skill glob that stopped matching is a "
        "fence reading nothing")
    assert len(siblings) >= 100, (
        f"the corpus walked {len(siblings)} one-level skill siblings, under the floor "
        "of 100 (there were 119 on 2026-12-07): the spill class is back to being "
        "graded, and a fold that moves a claim into a sibling would be invisible again")
    assert len(tasks) >= 60, (
        f"the corpus walked {len(tasks)} autonomy task files, under the floor of 60 "
        "(there were 63 on 2026-12-07)")
    assert len(labelled) == len(bodies) + len(siblings) + len(tasks), (
        f"{len(labelled)} labelled entries for {len(bodies)} bodies + {len(siblings)} "
        f"siblings + {len(tasks)} tasks: a class is walked but not labelled, so its "
        "rows can never be attributed to a file")

    skills_root = VAULT / "skills"
    for label, path in labelled:
        if not label.startswith("skills/"):
            continue
        assert label.count("/") == 2 and path.parent.parent == skills_root, (
            f"{label} is not directly under a skill folder — the sibling glob went "
            "recursive, and template material under references/, templates/ or "
            "reviews/ is being graded as an instruction")
        assert path.parent.name != ARCHIVED_SKILLS_DIR, (
            f"{label} comes from the skill archive, which has never been a live "
            "instruction and holds loose notes exactly one level down")


def test_the_corpus_glob_skips_a_depth_two_folder_and_the_archive(tmp_path, monkeypatch):
    """Clause 1's exclusion half, on a fixture — the only tree where these two
    exclusions can be made to fail.

    Pointing `VAULT` at a synthetic vault puts a depth-2 `references/` note and an
    archived skill beside a real body-and-sibling pair. Both hold a `.md`, and on
    the live tree a recursive glob differs only in files nobody obeys, so the
    boundary needs a folder that exists only here. The assertion is the exact
    ordered label list: an extra entry is a leak, a missing one is a class going
    ungraded.
    """
    root = tmp_path / "obsidian"
    (root / "skills" / "alpha").mkdir(parents=True)
    (root / "skills" / "alpha" / "SKILL.md").write_text("# A\n", encoding="utf-8")
    (root / "skills" / "alpha" / "spill.md").write_text("# A spill\n", encoding="utf-8")
    (root / "skills" / "alpha" / "references").mkdir()
    (root / "skills" / "alpha" / "references" / "template.md").write_text(
        "# T\n", encoding="utf-8")
    (root / "skills" / ARCHIVED_SKILLS_DIR / "old").mkdir(parents=True)
    (root / "skills" / ARCHIVED_SKILLS_DIR / "old" / "SKILL.md").write_text(
        "# O\n", encoding="utf-8")
    (root / "skills" / ARCHIVED_SKILLS_DIR / "loose.md").write_text("# L\n", encoding="utf-8")
    (root / "autonomy").mkdir(parents=True)
    (root / "autonomy" / "9-task.md").write_text("# T\n", encoding="utf-8")

    monkeypatch.setattr(sys.modules[__name__], "VAULT", root)
    assert [label for label, _ in _doc_files()] == [
        "skills/alpha/SKILL.md", "skills/alpha/spill.md", "autonomy/9-task.md"], (
        "the corpus is not (each skill body, its one-level siblings, each task file) "
        "— a depth-2 note or an archived note leaked in, or a real class dropped out")


def test_a_dead_path_named_only_in_a_skill_sibling_goes_red_naming_both(tmp_path,
                                                                       monkeypatch):
    """Clause 4 + clause 2: the spill case, which is the whole reason for #4977.

    A clean `SKILL.md` and a sibling that names a script no checkout contains.
    Before the widening this fixture graded green — the claim existed only in a
    file `_doc_files()` never opened — so this is the negative control for the
    blind spot itself, not a restatement of the autonomy control above. The row
    must name BOTH halves: the sibling that holds the claim and the skill folder
    that owns it, which is what makes the violation actionable (`skills/
    retrieval-eval/gold-leakage-history.md::repo:tests/skill_lint.py`, a live row,
    points at `scripts/skill_lint.py` and is only findable because the label says
    which skill to go fix).
    """
    folder = _planted_4977_skill(tmp_path, body="No path is named in this body.\n",
                                sibling=_PLANTED_4977_CMD)
    monkeypatch.setattr(
        sys.modules[__name__], "_doc_files",
        lambda: [("skills/planted-4977/SKILL.md", folder / "SKILL.md"),
                 ("skills/planted-4977/spill.md", folder / "spill.md")])
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"skills/planted-4977/spill.md::repo:{_PLANTED_4977}"}, (
        f"the sibling's dead path was not the one row reported: {sorted(drift)}")
    label = next(iter(drift)).split("::", 1)[0]
    assert label.startswith(f"skills/{folder.name}/") and label.endswith("/spill.md"), (
        f"{label} names neither the holding sibling nor its owning skill folder")


def test_the_same_dead_path_in_the_skill_body_goes_red_too(tmp_path, monkeypatch):
    """Clause 4's second half: the widening must not have traded one blind spot
    for another.

    The same fixture, the same planted claim, moved from the sibling into the
    body. If widening the corpus had replaced the body glob rather than adding to
    it, this fixture would go green while the control above stayed red, and the
    pair is what stops that.
    """
    folder = _planted_4977_skill(tmp_path, body=_PLANTED_4977_CMD,
                                sibling="No path is named in this spill.\n")
    monkeypatch.setattr(
        sys.modules[__name__], "_doc_files",
        lambda: [("skills/planted-4977/SKILL.md", folder / "SKILL.md"),
                 ("skills/planted-4977/spill.md", folder / "spill.md")])
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"skills/planted-4977/SKILL.md::repo:{_PLANTED_4977}"}, (
        f"the body stopped carrying its own claims: {sorted(drift)}")


def test_the_gold_ledger_keys_still_spill_from_a_skill_body():
    """Clause 2: the 13 pre-#4977 keys still in the ledger keep their spelling.

    The tempting shortcut for a round that widens this corpus is to re-key the old
    rows onto the sibling that now also names the path — one string per row, every
    node green, and the body's own claim unexcused and ungraded. This node makes
    that move red without freezing the ledger's contents: the pre-#4977 rows are
    exactly the ones labelled `<skill>/SKILL.md::`, and the two floors are counted
    apart, so a relabel shows up as 12 + 12 rather than 13 + 11. A row that retires
    for real still retires normally — delete it, and the count floors move down here.
    #5115 took seven of the twenty body-labelled rows out on 2026-12-11 because
    their cites had left the bodies, which is why this floor reads 13 and not 20.
    The sibling floor is the ten #4977 brought in plus the one phantom-name row
    #5245 carries, whose ledger comment is above; none of #5115's seven was a
    sibling row, so the ten it left stand untouched.
    """
    from_body = {k for k in PATH_KNOWN_UNFIXED if k.split("::", 1)[0].endswith("/SKILL.md")}
    from_sibling = set(PATH_KNOWN_UNFIXED) - from_body
    assert len(from_body) == 13, (
        f"{len(from_body)} ledger rows are spelled `<skill>/SKILL.md::` (20 on "
        "2026-12-07, 13 since #5115 retired seven whose cites left the bodies); a "
        "gold key re-pointed at a sibling stops excusing the claim in the body that "
        "is still graded")
    assert len(from_sibling) == 11, (
        f"{len(from_sibling)} sibling-labelled rows: 10 from #4977 plus the one "
        "phantom-name row #5245 carries. A sibling row that quietly became a body "
        "row is how a relabel hides")
    assert all(k.split("::", 1)[0].startswith("skills/") for k in PATH_KNOWN_UNFIXED), (
        "every ledger key is keyed by a skill doc; an autonomy row belongs in "
        "KNOWN_UNFIXED's shape, not here")


#: The seven rows #5115 retired from `PATH_KNOWN_UNFIXED` on 2026-12-11, kept here so
#: their absence is a checked fact and not a diff nobody re-reads. Every one of those
#: paths is STILL absent from the tree; what left each doc was the citation.
_RETIRED_5115 = frozenset({
    "skills/documentation-digester/SKILL.md::repo:agent-services/llm/llama.cpp",
    "skills/documentation-digester/SKILL.md::repo:agent-services/llm/llama.cpp/build/bin/llama-server",
    "skills/entity-resolution-sweep/SKILL.md::repo:agent_mcp/memory.py",
    "skills/file-path-resolution/SKILL.md::repo:inner-voice/system_prompt.md",
    "skills/iv-plan-review/SKILL.md::repo:app/middleware/session_auth.py",
    "skills/plan-mode-authoring/SKILL.md::repo:app/middleware/session_auth.py",
    "skills/powerpoint/SKILL.md::repo:scripts/office/soffice.py",
})


def test_a_retired_path_row_does_not_excuse_a_citation_that_is_gone():
    """#5115: the seven rows the live fence stopped producing are out of the ledger.

    Every reader of this set subtracts one direction only — `_unresolved() -
    PATH_KNOWN_UNFIXED`, at every `drift =` in this file and in the writer-side
    report `scripts/util/skill_path_findings.py` — so a row whose citation has left
    the document excused nothing and no node could say so. These seven were that
    state. The paths are all still absent; the cites are what went. Four bodies
    stopped naming their path at all, and the other three re-spelled or dropped it:
    `iv-plan-review` and `plan-mode-authoring` now name `src/middleware/session_auth.py`
    (`src/` is not a repo directory, so no `repo:` row exists to carry) and
    `powerpoint` no longer names `scripts/office/soffice.py`.

    Two halves, because the deletion has two ways to be wrong. A row may not sit in
    the ledger while the fence yields no such row — that is the silent rot, and it is
    the half that fails on the pre-deletion tree. And the fence must really yield none
    of the seven, which is what makes retiring them correct rather than premature. If
    a doc re-cites one of these paths the row arrives in `_unresolved()` again and
    `test_no_active_skill_or_task_names_a_path_absent_from_the_checkout` is already
    red at it, so the second half adds no blocking surface the drift node did not
    already carry, and one repair settles both: correct the prose, or carry the row
    again — which the first half then permits, because a row the fence yields is a row
    with a citation to excuse.

    Deliberately unmarked, exactly like that drift node — a `live_vault` mark here
    would pin nothing the gate can see (its docstring gives the reason). What is NOT
    pinned is the same subtraction turned around over the whole ledger: #5115's open
    scope call, which first needs a ruling on who pays for a stale row nobody wrote.
    So the two nodes fix between them only this: the drift node pins `live ⊆ ledger`,
    this file pins the ledger at 13 + 11 = 24 rows, and the fence measured 24 at this
    commit — the third figure measured, not pinned, and the exact one the deferred
    node would turn into an assertion.
    """
    live = set(_unresolved())
    carried = _RETIRED_5115 & set(PATH_KNOWN_UNFIXED)
    assert not (carried - live), (
        "carried as known-unfixed while the fence produces no such row, so these "
        f"excuse nothing and age with nothing to count them: {sorted(carried - live)}")
    assert not (_RETIRED_5115 & live), (
        "the fence produces these rows again — the cite is back in the doc, so carry "
        f"the row (the assertion above permits it) or correct the prose: "
        f"{sorted(_RETIRED_5115 & live)}")


#: The ledger row #5245 carries, spelled out once so the node below and the ledger
#: above cannot drift apart by one character.
_PHANTOM_NAME_ROW = ("skills/nightly-reflection-config/guardrails.md"
                     "::repo:scripts/validate_skills.py")

#: The clause that turns a named path into the SUBJECT of a sentence rather than a
#: citation for it, and the only thing keeping `_PHANTOM_NAME_ROW` a record instead of
#: an instruction. Deliberately one clause long, case-insensitively, with the whitespace
#: class there because the bullet hard-wraps mid-sentence and a markdown continuation
#: line puts a newline plus indent inside the phrase. The width is the whole design:
#: #1454 refused to exempt the arrow-corrected citation form for exactly this reason —
#: "a doc that merely *looks* self-correcting would then carry a never-existing path
#: into every run that reads it" — so a matcher keyed on the soft words a live
#: instruction can also contain (`absent`, `does not exist`, `no longer`) would exempt
#: the defect class this file exists to catch. `test_a_carried_phantom_name_row_is_still_a_phantom_name_row`
#: holds a near-miss control on the other side of that line.
_PHANTOM_NAME_ABSENCE = re.compile(
    r"no\s+such\s+script\s+exists\s+or\s+ever\s+existed", re.IGNORECASE)


def test_a_carried_phantom_name_row_is_still_a_phantom_name_row():
    """The one ledger row whose path no commit of this checkout has ever held is carried
    for exactly one reason, and this node re-measures that reason on every run.

    `guardrails.md` names `scripts/validate_skills.py` inside the bullet that records
    the name as a guess: the sentence beside it reads "No such script exists or ever
    existed", with the `find` and the `git log --all -- '*validate_skills*'` that both
    came back empty (`git -C ~/lloyd log --all --oneline -- '*validate_skills*'` printed
    nothing at this item's base 33939a90) and the two neighbours that really are in that
    directory. A fence
    that asks only "is the named path on disk" cannot read that polarity, so the row
    reddened the three sole-violation nodes at base 33939a90 (#5245) over a sentence
    whose subject IS the absence.

    Carrying it is legitimate only while the sentence keeps declaring the name absent.
    A doc that names a script that is not there *without* saying so is the original
    #85 defect — a run that finds the filename in its instructions, cannot open it,
    and improvises — and no ledger should ever make that readable as fixed. Hence eight
    assertions, each with its own way of failing. The row must be a checkout row and the
    doc must still be in the scanned corpus, since a row keyed by a document that left
    the corpus excuses nothing. The name must appear in exactly one bullet, because the
    polarity check below is meaningless against an arbitrary one. The path must still be
    absent from the checkout, because an allowance for a file that exists is how a
    ledger starts lying about what is owed (#1899, applied to the ledger's own comment
    by #2422). The bullet must still hold the absence declaration — edit that away and
    the sentence is an instruction, the carry is void, and the node goes red until the
    sibling is corrected — and that matcher must NOT fire on a near-miss sentence, or the
    carry has silently widened into the exemption #1454 refused. And the fence must
    still yield the row, so that a sibling reworded by a vault round cannot leave the
    carry and this node standing as the silent rot #5115 removed from the other
    direction.

    Deliberately unmarked, like the drift node and the retired-row node it sits
    beside: a `live_vault` mark here would pin nothing the gate can see.
    """
    tree, rel = _row_parts(_PHANTOM_NAME_ROW)
    assert tree == "repo", f"{_PHANTOM_NAME_ROW} is no longer a checkout row"
    label = _PHANTOM_NAME_ROW.split("::", 1)[0]
    docs = dict(_doc_files())
    assert label in docs, (
        f"{label} has left the scanned corpus, so the row excuses nothing — delete "
        "it and this node together")
    body = docs[label].read_text(encoding="utf-8", errors="replace")
    bullets = [b for b in re.split(r"(?m)^(?=- )", body) if rel in b]
    assert len(bullets) == 1, (
        f"{rel} is named by {len(bullets)} bullets in {label}; the polarity check "
        "below is only meaningful against the single one that declares it absent")
    assert not (ROOT / rel).exists(), (
        f"{rel} is in the checkout, so the row excuses nothing and must be deleted")
    assert _PHANTOM_NAME_ABSENCE.search(bullets[0]), (
        f"{label} names {rel} without declaring it absent, which is an instruction to "
        "run a file that is not there: correct the sibling, then delete the ledger row "
        "and this node")
    # The same matcher's other side. Every phrase below appears in a sentence that
    # still SENDS a worker to the path — a correction, a rotation note, a stale-path
    # warning — so any widening of `_PHANTOM_NAME_ABSENCE` towards the soft words
    # reddens here before it can excuse a live instruction (#1454).
    assert not _PHANTOM_NAME_ABSENCE.search(
        f"`{rel}` is absent from this checkout, so point the doc at where it really "
        "lives; the old path does not exist and no longer resolves"), (
        "the polarity matcher grew to words a live citation can contain, so the carry "
        "now excuses instructions, not just records")
    assert _PHANTOM_NAME_ROW in PATH_KNOWN_UNFIXED, (
        "the fence yields this row and nothing carries it, so the three "
        "sole-violation nodes are red at a sentence that cannot be repaired by "
        "putting a file in the tree")
    assert _PHANTOM_NAME_ROW in set(_unresolved()), (
        "the fence no longer yields this row, so the sibling has stopped naming the "
        "path and the carry is stale — delete the row and this node")


def test_no_dead_path_in_a_skill_sibling_goes_ungraded():
    """Clause 3: the sweep that made this item true, kept as a node.

    Item #4977's own acceptance test was: run this module's extractor over the
    one-level siblings and every row it yields must already be graded. On
    2026-12-07 that sweep returned 10 ungraded rows, so the check failed before
    the widening and must return nothing after it. It asks the question the corpus
    itself answers — a row is `ungraded` only if `_unresolved_rows()` does not
    report it AND neither documented exemption covers it (an ignore rule, via
    `_tree_ignores`; a reference that landed after this worktree's base, via
    `_OUT_OF_SCOPE`) — which is why `skills/qmd-index-maintenance/
    daemon-health-probe.md::repo:qmd/dist/cli/qmd.js`, the eleventh row a naive
    sweep yields, is not counted here and stays out of the ledger, as
    `test_the_qmd_row_is_dropped_by_the_rule_and_not_by_a_ledger_entry` demands.

    This node is not the drift check — a fresh dead path in a sibling is the main
    assertion's business, and it reddens until the row is fixed or carried. This
    one reddens on the narrower and worse failure: the corpus yielding a claim it
    never labels, which is invisible to every other node in the file.
    """
    graded = set(_unresolved_rows())
    set_aside = set(_OUT_OF_SCOPE)
    sibling_docs = [(label, path) for label, path in _doc_files()
                    if label.startswith("skills/") and not label.endswith("/SKILL.md")]
    assert len(sibling_docs) >= 100, (
        f"only {len(sibling_docs)} siblings in the corpus, so an empty result below "
        "would prove nothing — the widening is what this node is here to check")

    rows: set[str] = set()
    for label, path in sibling_docs:
        rows |= _absent_refs(label, path.read_text(encoding="utf-8", errors="replace"),
                             path.parent)
    ignored = _tree_ignores(ROOT, [_row_parts(r)[1] for r in rows
                                   if _row_parts(r)[0] == "repo"])
    ungraded = {r for r in rows
                if r not in graded
                and r not in set_aside
                and not (_row_parts(r)[0] == "repo" and _row_parts(r)[1] in ignored)}
    assert ungraded == set(), (
        f"{len(ungraded)} dead path(s) in a skill sibling are claimed by no graded "
        f"entry: {sorted(ungraded)}. Paste that list into the round's output and "
        "either correct the sibling or carry the row in PATH_KNOWN_UNFIXED — never "
        "drop it, which is the suppression #4977 clause 3 forbids.")


def test_this_module_carries_no_new_gate_deselecting_mark():
    """Clause 5's hygiene half, pinned as a rule rather than a diff review.

    The gate deselects `live_vault` (`scripts/automod/gate.py:641`) and an
    `xfail`/bare `skip` removes a node from the ladder outright, so a corpus
    widening "made green" by either would be no widening at all. The honest form
    of a claim about a diff, in a test that cannot see the diff, is the invariant
    the diff must not break: this module has never carried an `xfail`, never
    carried a `live_vault` mark, and its one skip-family decorator is the
    pre-existing environmental `skipif` on the live-MCP discovery guard. A fourth
    weak mark, or a second skip, reddens here.
    """
    weak = [line.strip() for line in Path(__file__).read_text(
        encoding="utf-8").splitlines()
        if line.strip().startswith("@")
        and any(word in line for word in ("skip", "xf" + "ail", "live_" + "vault"))]
    assert weak == ["@pytest.mark.skipif("], (
        f"{weak} — this file's path nodes must run in the gate's ladder; the only "
        "permitted mark is the environmental skipif on the live-MCP guard")


def test_the_path_check_anchored_to_a_path_that_really_exists():
    """Positive control. A scanner whose patterns all miss would report zero
    violations and read exactly like a clean board — the failure mode this whole
    item is about, so the check has to prove it can resolve something before its
    empty result means anything."""
    body = (VAULT / "skills" / "secondary-routing-eval" / "SKILL.md").read_text(
        encoding="utf-8", errors="replace")
    refs = {rel for _tree, rel in _named_paths(body, VAULT / "skills" / "secondary-routing-eval")}
    assert "eval/secondary_routing_eval.py" in refs, (
        f"the scanner stopped resolving the script the eval skill names; got {sorted(refs)}")
    assert (ROOT / "eval" / "secondary_routing_eval.py").exists(), (
        "and the script it resolved is itself missing from the checkout")


def test_the_path_check_goes_red_on_a_reference_it_should_see(tmp_path, monkeypatch):
    """Negative control, and the one that matters most here: the four nights of
    task #85 were invisible because the only check that existed matched a
    filename *inside* a task file and never asked whether the file it named was
    present. So the control is exactly that shape — a task whose Step 1 names a
    script that is not in the checkout — and if the scanner cannot catch it, the
    empty result of the real assertion above means nothing."""
    real = _doc_files()
    decoy = tmp_path / "autonomy" / "9999-fake.md"
    decoy.parent.mkdir()
    decoy.write_text(
        "---\nname: fake\ntype: autonomy\n---\n"
        "# Fake Task\n\n    cd ~/lloyd && .venvs/lloyd/bin/python "
        "eval/a_script_that_does_not_exist_1240.py --repeats 3\n",
        encoding="utf-8")
    import sys
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: real + [("autonomy/9999-fake.md", decoy)])
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {"autonomy/9999-fake.md::repo:eval/a_script_that_does_not_exist_1240.py"}, (
        f"the scanner did not isolate the one planted violation: {sorted(drift)}")


def test_an_arrow_corrected_citation_still_names_the_phantom(tmp_path, monkeypatch):
    """Why #1454's fix had to be the document and not the check.

    The row that turned three nodes red was an autonomy brief recording a
    corrected citation as ``eval/djev/skills.py``→``eval/djev/schemas.py:315-325``.
    The right-hand name is real; the left-hand one has never existed in the
    checkout (``git log --all -- eval/djev/skills.py`` is empty), and the writer
    believed the arrow retired it. It does not: ``BACKTICKED`` takes every
    backticked token and ``core`` cuts at the first ``:``, so a phantom wrapped in
    a correction is scanned exactly like a live citation — which is the behaviour
    this control pins, on the same tree that the real row was reported against.

    The alternative fix was to exempt the arrow form, and that is the hole this
    closes: a doc that merely *looks* self-correcting would then carry a
    never-existing path into every run that reads it, which is precisely the
    defect class #1240 opened. The remedy that stays correct is the one taken —
    keep the true path, drop the phantom (vault commit ``bc3bd1fe``).
    """
    decoy = tmp_path / "autonomy" / "9998-arrow.md"
    decoy.parent.mkdir()
    decoy.write_text(
        "---\nname: arrow\ntype: autonomy\n---\n"
        "# Arrow Task\n\nLive name sets: "
        "`eval/djev/a_phantom_before_1454.py`→`eval/djev/schemas.py:315-325`.\n",
        encoding="utf-8")
    # Planted ALONE, not appended to the live corpus: the assertion is an exact set,
    # so a corpus-wide scan would let unrelated live-vault drift — a doc some other
    # job is mid-editing — redden this node for a reason that has nothing to do with
    # the arrow form. Same reason the skew control below replaces the corpus outright.
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: [("autonomy/9998-arrow.md", decoy)])
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {"autonomy/9998-arrow.md::repo:eval/djev/a_phantom_before_1454.py"}, (
        f"the corrected-citation form was not isolated to its phantom half: {sorted(drift)}")


#: The two names the ignore-rule control below plants, one under each tree.
_IGNORED_TREE = "ignored_by_the_tree"
_TRACKED_TREE = "tracked_source"
_PLANTED_SCRIPT = "a_script_no_commit_has_1403.py"


def _fixture_checkout_with_its_own_ignore_rules(tmp_path: Path) -> Path:
    """A fresh git working tree standing in for a checkout, whose `.gitignore`
    ignores exactly one top-level directory. Returns the tree root.

    A real `git init`, for the reason `_git_repo_with_committed_task` gives: the
    exemption is answered by a `git check-ignore` subprocess over the tree's own
    rules, so the control has to cross that boundary to prove the answer came
    from a tree and not from a name this file recognises. `.gitignore` is written
    into the FIXTURE, never into the live checkout — `#1403` clause 2 forbids a
    round from writing the real `.gitignore`, and the gate denies it anyway.
    """
    repo = tmp_path / "checkout"
    (repo / _IGNORED_TREE).mkdir(parents=True)
    (repo / _TRACKED_TREE).mkdir()
    (repo / ".gitignore").write_text(f"/{_IGNORED_TREE}/\n", encoding="utf-8")
    (repo / _TRACKED_TREE / "keep.py").write_text("x = 1\n", encoding="utf-8")
    for cmd in (["init", "-q"],
                # A machine's global excludesfile must not decide the fixture.
                ["-c", "core.excludesfile=/dev/null", "add", "."],
                ["-c", "user.name=lloyd-test", "-c", "user.email=lloyd-test@invalid",
                 "commit", "-q", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=str(repo), check=True,
                       capture_output=True, text=True)
    return repo


def test_a_ref_under_an_ignored_tree_is_dropped_and_a_tracked_one_is_not(
        tmp_path, monkeypatch):
    """#1403 clause 1, both halves in ONE scan of one fixture tree.

    The exemption must not become a second way to be blind, so the dropped row
    and the still-reported row are planted in the same document and read by the
    same call: an ignored first component drops the reference, a tracked one
    leaves it exactly as chargeable as the control above. `_uncommitted_edit` is
    irrelevant here — the assertion is about which rows exist at all, and it is
    `==`, so a fixture that leaked anything else fails.

    `ROOT` is pointed at the fixture so the exemption is computed from a tree the
    test wrote, which is the only way to show the answer comes from the tree's
    ignore rules rather than from `/qmd/` being hard-coded here.
    """
    repo = _fixture_checkout_with_its_own_ignore_rules(tmp_path)
    doc = tmp_path / "9999-ignore.md"
    doc.write_text(
        "---\nname: ignore\ntype: autonomy\n---\n# Ignore Task\n\n"
        "Step 1 names a script under a tree the checkout ignores: "
        f"`~/lloyd/{_IGNORED_TREE}/{_PLANTED_SCRIPT}`.\n\n"
        "Step 2 names one under a tree it does not: "
        f"`~/lloyd/{_TRACKED_TREE}/{_PLANTED_SCRIPT}`.\n",
        encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", repo)
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: [("autonomy/9999-ignore.md", doc)])
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"autonomy/9999-ignore.md::repo:{_TRACKED_TREE}/{_PLANTED_SCRIPT}"}, (
        f"the ignore rule did not drop exactly the ignored-tree ref and only that ref: "
        f"{sorted(drift)}")


def test_the_qmd_row_is_dropped_by_the_rule_and_not_by_a_ledger_entry():
    """#1403 clause 2's teeth, stated against the real tree.

    The green of the three path nodes has two possible causes and only one of
    them is the fix: the exemption covering `qmd/dist/cli/qmd.js`, or the scanner
    losing the reference. So this asks for the reference from the doc that put it
    there (vault commit `3d0738d1`, 2026-09-23, one prose commit that red three
    nodes for every round), from git's own answer, and from the ledger — which
    must stay empty of it. `PATH_KNOWN_UNFIXED` is a hand-maintained set keyed by
    doc; #1317 closed on that shape and the property re-broke in twelve hours, so
    an entry here would not be a smaller fix, it would be the old bug re-armed.
    """
    skill_dir = VAULT / "skills" / "qmd-index-maintenance"
    refs = {rel for _tree, rel in _named_paths(
        (skill_dir / "SKILL.md").read_text(encoding="utf-8", errors="replace"),
        skill_dir)}
    assert "qmd/dist/cli/qmd.js" in refs, (
        f"the scanner no longer resolves the path that skill names, so the green of "
        f"the path nodes proves nothing; the doc may have changed — got {sorted(refs)}")

    # The tree's rules, not this file's: the one real row is ignored, and the
    # script-shaped path the planted controls use is not.
    assert _tree_ignores(ROOT, ["qmd/dist/cli/qmd.js",
                                "eval/a_script_that_does_not_exist_1240.py"]) \
        == frozenset({"qmd/dist/cli/qmd.js"}), (
        "git's answer for these two paths is not the one the exemption depends on — "
        "either `.gitignore` stopped ignoring /qmd/ (then the row is real drift again) "
        "or the query stopped working")

    enumerated = sorted(e for e in PATH_KNOWN_UNFIXED if "qmd" in e)
    assert not enumerated, (
        f"the exemption was enumerated instead of derived: {enumerated} — item #1403 "
        "clause 2 is that no `skills/qmd-index-maintenance/SKILL.md::repo:qmd/...` "
        "row goes in here")


#: A member `keep.py` binds nowhere, so the row for it must survive the dotted rule.
_PHANTOM_MEMBER = "not_bound_anywhere_1899"


def _fixture_checkout_with_python_modules(tmp_path: Path) -> Path:
    """A stand-in checkout holding one module, one package, and nothing else.

    Real files in a real tree, not a mocked namespace: the dotted reference is
    resolved by reading a module's AST off disk, so the control has to cross that
    boundary — the same reason `_fixture_checkout_with_its_own_ignore_rules` runs
    a real `git init` rather than stubbing the ignore answer.
    """
    repo = tmp_path / "checkout"
    (repo / _TRACKED_TREE).mkdir(parents=True)
    (repo / _TRACKED_TREE / "keep.py").write_text(
        "keep_me = 1\n\n\ndef keep_fn():\n    return 2\n", encoding="utf-8")
    (repo / _TRACKED_TREE / "pkg_1899").mkdir()
    (repo / _TRACKED_TREE / "pkg_1899" / "__init__.py").write_text(
        "pkg_member = 3\n", encoding="utf-8")
    (repo / ".gitignore").write_text("/ignored_by_the_tree/\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def test_a_dotted_reference_resolves_only_when_its_module_and_its_member_do(
        tmp_path, monkeypatch):
    """#1899, all four verdicts in ONE scan of one fixture.

    A doc naming `tracked_source/keep.keep_me` names a member of a module the
    checkout has — `BACKTICKED` handed the whole token to a probe that then looked
    for a FILE called `keep.keep_me`, which no checkout can contain. The two
    resolved rows and the two unresolvable ones are planted in the same document
    and read by the same call, and the assertion is `==`, so the rule cannot widen
    without failing here: a scanner that excused dotted references by *shape*
    would drop the phantom-member row, and #1454 is the precedent for refusing
    that (a doc that merely looks self-correcting carries a phantom into every run
    that reads it). A phantom member of a real module is that defect one level
    deeper — instructions naming something no run can call.
    """
    repo = _fixture_checkout_with_python_modules(tmp_path)
    doc = tmp_path / "9999-dotted.md"
    doc.write_text(
        "---\nname: dotted\ntype: autonomy\n---\n# Dotted Task\n\n"
        f"Step 1 names a member the module binds: `~/lloyd/{_TRACKED_TREE}/keep.keep_me`.\n\n"
        "Step 2 names a member of the same module that binds no such name: "
        f"`~/lloyd/{_TRACKED_TREE}/keep.{_PHANTOM_MEMBER}`.\n\n"
        "Step 3 names a member of a module the tree has never held: "
        f"`~/lloyd/{_TRACKED_TREE}/no_such_module_1899.keep_me`.\n\n"
        f"Step 4 names a member through a package: `~/lloyd/{_TRACKED_TREE}/pkg_1899.pkg_member`.\n",
        encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", repo)
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: [("autonomy/9999-dotted.md", doc)])

    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"autonomy/9999-dotted.md::repo:{_TRACKED_TREE}/keep.{_PHANTOM_MEMBER}",
                     f"autonomy/9999-dotted.md::repo:{_TRACKED_TREE}/no_such_module_1899.keep_me"}, (
        f"the dotted rule resolved or refused the wrong half of the four refs: {sorted(drift)}")
    assert _OUT_OF_SCOPE == {}, "the dotted refs were set aside rather than resolved"


def test_the_dotted_corpus_references_resolve_by_the_rule_and_not_by_a_ledger_entry():
    """#1899 against the real trees, because a fixture green proves only the rule
    exists — not that it fires on the four references that made this necessary.

    Three of them (`scripts/vault/okf_taxonomy.CANONICAL_TYPES`, in
    `deep-research`, `medium-research` and `quick-research`) sat in
    `PATH_KNOWN_UNFIXED` as debt since 2026-09-18; the fourth,
    `app/run_acceptance.grade_run`, reddened three nodes at base on 2026-09-30.
    All four leave this file's view because the checkout answers for them, so the
    ledger must stay empty of them — an entry there would be the #1317 failure
    shape again, a property re-broken by hand-writing its exceptions. And the
    scanner must still SEE the reference: a green that came from the pattern
    missing it would look identical here and be worth nothing, which is what
    `test_the_path_check_anchored_to_a_path_that_really_exists` is for one level up.
    """
    ref = "scripts/vault/okf_taxonomy.CANONICAL_TYPES"
    for skill in ("deep-research", "medium-research", "quick-research"):
        skill_dir = VAULT / "skills" / skill
        refs = {rel for _tree, rel in _named_paths(
            (skill_dir / "SKILL.md").read_text(encoding="utf-8", errors="replace"),
            skill_dir)}
        assert ref in refs, (
            f"{skill} no longer names the dotted reference this rule exists for, so "
            f"the green below proves nothing; got {sorted(refs)}")

    module = ROOT / "scripts/vault/okf_taxonomy.py"
    assert module.is_file() and "CANONICAL_TYPES" in _bound_names(module), (
        f"the module the three skills name ({module}) stopped binding the member "
        "they name — those rows are real drift again, and the right fix is the docs")

    rows = {r for r in _unresolved() if r.endswith(f"::repo:{ref}")}
    assert not rows, (
        f"the rule stopped resolving live docs, and three skills are red at base "
        f"again: {sorted(rows)}")
    assert not [e for e in PATH_KNOWN_UNFIXED if "okf_taxonomy" in e], (
        "the dotted references were exempted by enumeration instead of resolved: "
        "a row the rule already resolves is sitting in PATH_KNOWN_UNFIXED")
    assert "autonomy/76-queue-health-check.md::repo:app/run_acceptance.grade_run" \
        not in _unresolved(), "#1899's own row is back"


#: The three paths the fence control below plants: one that landed on the live
#: tree after the worktree's base, one only the live WORKING tree has, one in
#: neither tree.
_LANDED_AFTER_BASE = "eval/a_script_that_landed_after_the_base_1411.py"
_UNCOMMITTED_AT_LIVE = "eval/a_script_only_the_live_working_tree_has_1411.py"
_ABSENT_EVERYWHERE = "eval/a_script_no_tree_has_1411.py"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=lloyd-test", "-c", "user.email=lloyd-test@invalid",
                    "-c", "core.excludesfile=/dev/null", *args],
                   cwd=str(repo), check=True, capture_output=True, text=True)


def _live_tree_and_an_older_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A stand-in for `~/lloyd` and a `git worktree` of it cut one commit
    earlier — the shape of every open round the moment a doc lands on main.

    Returns `(live, worktree)`. `live` has two commits: a base carrying
    `tracked_source/keep.py`, and one more adding `_LANDED_AFTER_BASE`. It also
    holds `_UNCOMMITTED_AT_LIVE` in its working tree only. The worktree sits at
    the base. Real git on both sides, because the fence is answered by
    `merge-base` and `cat-file` subprocesses over the two trees' shared object
    store, and the control has to prove the answer came from there.
    """
    live = tmp_path / "live"
    (live / _TRACKED_TREE).mkdir(parents=True)
    (live / _TRACKED_TREE / "keep.py").write_text("x = 1\n", encoding="utf-8")
    _git(live, "init", "-q")
    _git(live, "add", ".")
    _git(live, "commit", "-q", "-m", "base")
    wt = tmp_path / "round"
    _git(live, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
    (live / _LANDED_AFTER_BASE).parent.mkdir()
    (live / _LANDED_AFTER_BASE).write_text("y = 2\n", encoding="utf-8")
    _git(live, "add", _LANDED_AFTER_BASE)
    _git(live, "commit", "-q", "-m", "landed after the base")
    (live / _UNCOMMITTED_AT_LIVE).write_text("z = 3\n", encoding="utf-8")
    assert not (wt / _LANDED_AFTER_BASE).exists()
    return live, wt


def _doc_naming(tmp_path: Path, *rels: str) -> Path:
    doc = tmp_path / "9999-fence.md"
    doc.write_text("---\nname: fence\ntype: autonomy\n---\n# Fence Task\n\n"
                   + "".join(f"Step names `~/lloyd/{r}`.\n\n" for r in rels),
                   encoding="utf-8")
    return doc


def _point_the_fence(monkeypatch, *, root: Path, live: Path, worktree: bool) -> None:
    mod = sys.modules[__name__]
    monkeypatch.setattr(mod, "ROOT", root)
    monkeypatch.setattr(mod, "LIVE_CHECKOUT", live)
    monkeypatch.setattr(mod, "IS_WORKTREE", worktree)


def test_a_ref_that_landed_after_the_base_is_out_of_scope_in_a_worktree(tmp_path,
                                                                        monkeypatch):
    """#1411, the mechanism itself. Three references in one doc, one scan: the
    file that landed on the live tree after this worktree's base is set aside
    and named in the tally; the file only the live WORKING tree holds is still
    a violation (HEAD is the question, a rebase brings in commits); the file no
    tree has is still a violation. `==`, so a fence that dropped more than the
    one row it should fails here."""
    live, wt = _live_tree_and_an_older_worktree(tmp_path)
    doc = _doc_naming(tmp_path, _LANDED_AFTER_BASE, _UNCOMMITTED_AT_LIVE, _ABSENT_EVERYWHERE)
    _point_the_fence(monkeypatch, root=wt, live=live, worktree=True)
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: [("autonomy/9999-fence.md", doc)])

    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"autonomy/9999-fence.md::repo:{_UNCOMMITTED_AT_LIVE}",
                     f"autonomy/9999-fence.md::repo:{_ABSENT_EVERYWHERE}"}, (
        f"the fence did not set aside exactly the landed-after-base row: {sorted(drift)}")
    assert set(_OUT_OF_SCOPE) == {f"autonomy/9999-fence.md::repo:{_LANDED_AFTER_BASE}"}

    msg = _drift_report(drift)
    assert "OUT OF SCOPE" in msg and _LANDED_AFTER_BASE in msg, (
        f"the report never says which row it set aside, or why: {msg}")
    assert str(live) in msg, f"the report never names the live tree it compared against: {msg}"


def test_a_file_the_round_itself_removed_is_still_a_violation(tmp_path, monkeypatch):
    """The leniency the merge-base exists to refuse. `keep.py` is at the base
    and at live HEAD; the worktree deletes it. "Present at live HEAD, absent
    here" is true of it exactly as of a file that landed after the base, and
    only the base tells them apart — a doc naming a file this branch removed is
    the drift #1240 was written for."""
    live, wt = _live_tree_and_an_older_worktree(tmp_path)
    (wt / _TRACKED_TREE / "keep.py").unlink()
    doc = _doc_naming(tmp_path, f"{_TRACKED_TREE}/keep.py")
    _point_the_fence(monkeypatch, root=wt, live=live, worktree=True)
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: [("autonomy/9999-fence.md", doc)])

    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"autonomy/9999-fence.md::repo:{_TRACKED_TREE}/keep.py"}, (
        f"a file the round deleted was excused as out of scope: {sorted(drift)}")
    assert _OUT_OF_SCOPE == {}


def test_the_fence_is_closed_outside_a_worktree(tmp_path, monkeypatch):
    """Same trees, `IS_WORKTREE` off: the exemption is for a round whose base
    a rebase will move, never for a checkout that is simply behind. In `~/lloyd`
    the tree is what the vault was written against and every row counts."""
    live, wt = _live_tree_and_an_older_worktree(tmp_path)
    doc = _doc_naming(tmp_path, _LANDED_AFTER_BASE)
    _point_the_fence(monkeypatch, root=wt, live=live, worktree=False)
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: [("autonomy/9999-fence.md", doc)])

    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"autonomy/9999-fence.md::repo:{_LANDED_AFTER_BASE}"}
    assert _OUT_OF_SCOPE == {}


def test_a_fence_that_cannot_be_asked_exempts_nothing(tmp_path, monkeypatch):
    """Fail-closed: a live tree that shares no history with the worktree (or
    is not a repo at all) answers no merge-base, and the scan must count every
    row rather than widen because its oracle went quiet."""
    live, wt = _live_tree_and_an_older_worktree(tmp_path)
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    doc = _doc_naming(tmp_path, _LANDED_AFTER_BASE)
    _point_the_fence(monkeypatch, root=wt, live=stranger, worktree=True)
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: [("autonomy/9999-fence.md", doc)])

    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"autonomy/9999-fence.md::repo:{_LANDED_AFTER_BASE}"}
    assert _OUT_OF_SCOPE == {}


_SKEW_SCRIPT = "scripts/a_script_only_a_vault_edit_names_1264.py"


def _task_body(*, names_script: bool) -> str:
    """An autonomy task file, optionally naming a script that is not in the checkout.

    The indented command block is the shape task #85 actually used, and the
    `~/lloyd` inside it is what makes the root claim unambiguous to the scanner.
    """
    head = "---\nname: skew\ntype: autonomy\n---\n# Skew Task\n\nStep 1.\n"
    if not names_script:
        return head + "\nNothing runnable here yet.\n"
    return head + ("\n    cd ~/lloyd && .venvs/lloyd/bin/python "
                   f"{_SKEW_SCRIPT} --window 30\n")


def _git_repo_with_committed_task(tmp_path: Path) -> Path:
    """A fresh git working tree standing in for `~/obsidian`, holding one clean
    committed autonomy task. Returns the tree root; it is clean on return.

    A real repo, not a mocked dirty-set: "is this file committed?" is answered by
    a `git status` subprocess, so the control has to cross that boundary to prove
    anything about the answer.
    """
    repo = tmp_path / "obsidian"
    (repo / "autonomy").mkdir(parents=True)
    (repo / "autonomy" / "9999-skew.md").write_text(
        _task_body(names_script=False), encoding="utf-8")
    for cmd in (["init", "-q"],
                # A machine's global excludesfile must not decide the fixture.
                ["-c", "core.excludesfile=/dev/null", "add", "autonomy/9999-skew.md"],
                ["-c", "user.name=lloyd-test", "-c", "user.email=lloyd-test@invalid",
                 "commit", "-q", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=str(repo), check=True,
                       capture_output=True, text=True)
    return repo


def test_an_uncommitted_vault_edit_is_diagnosed_as_a_skew_not_a_missing_file(tmp_path,
                                                                            monkeypatch):
    """Clause 1 (#1264). The exact state that made main red on 2026-09-19: a task
    committed with no such instruction, then edited in the working tree to name a
    script nothing has committed. The failure text must call that an uncommitted
    edit and name the file — and must NOT also file the row under "not in this
    checkout", because "the code never landed" is the conclusion that sent four
    rounds to their deaths.

    The decoy is planted alone rather than among the live corpus: the assertion
    here is about which sentence the row is described by, and a stray
    real-corpus violation would describe a *different* row, not this one.
    """
    repo = _git_repo_with_committed_task(tmp_path)
    doc = repo / "autonomy" / "9999-skew.md"
    doc.write_text(_task_body(names_script=True), encoding="utf-8")   # left uncommitted

    label = "autonomy/9999-skew.md"
    monkeypatch.setattr(sys.modules[__name__], "_doc_files", lambda: [(label, doc)])
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"{label}::repo:{_SKEW_SCRIPT}"}, (
        f"the planted uncommitted-edit violation was not seen: {sorted(drift)}")

    msg = _drift_report(drift)
    assert "UNCOMMITTED EDIT" in msg, f"the text never says the file is uncommitted: {msg}"
    assert label in msg, f"the text never names the uncommitted file: {msg}"
    assert str(repo) in msg, f"the text never says which working tree: {msg}"
    assert "working-tree skew" in msg, f"the text never names the diagnosis: {msg}"
    assert "not in this checkout" not in msg, (
        f"a working-tree skew was still reported as a missing file: {msg}")


def test_a_committed_doc_naming_an_absent_file_still_goes_red_alone(tmp_path, monkeypatch):
    """Clause 2 (#1264): the same fixture one bit away from the control above —
    here the instruction IS committed and the tree is clean — and the row is still
    the sole isolated violation, reported as missing from the checkout, with no
    mention of an uncommitted edit. This is what stops the diagnosis becoming a
    leniency: `_uncommitted_edit` returning None is the committed case, the
    not-a-repo case and the git-unaskable case at once, and all three keep the
    teeth #1240 gave the check.
    """
    repo = _git_repo_with_committed_task(tmp_path)
    doc = repo / "autonomy" / "9999-skew.md"
    doc.write_text(_task_body(names_script=True), encoding="utf-8")
    for cmd in (["add", "autonomy/9999-skew.md"],
                ["-c", "user.name=lloyd-test", "-c", "user.email=lloyd-test@invalid",
                 "commit", "-q", "-m", "the instruction"]):
        subprocess.run(["git", *cmd], cwd=str(repo), check=True,
                       capture_output=True, text=True)

    label = "autonomy/9999-skew.md"
    real = _doc_files()
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: real + [(label, doc)])
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"{label}::repo:{_SKEW_SCRIPT}"}, (
        f"a committed doc naming an absent file stopped being caught: {sorted(drift)}")

    msg = _drift_report(drift)
    assert "not in this checkout" in msg, f"the row lost its real diagnosis: {msg}"
    assert "UNCOMMITTED EDIT" not in msg, (
        f"a committed doc was excused as a working-tree skew: {msg}")


def test_a_new_untracked_naming_file_gets_its_own_diagnosis(tmp_path, monkeypatch):
    """#1411's second defect. The skew hint told a reader to `git show HEAD:<rel>`
    and, on 0, to commit or revert the vault file. For a doc in NO commit — a
    brand-new skill, `desktop-computer-use` all of 2026-09-23 — that grep is 0
    by construction and both remedies are wrong. The report has to say the file
    is untracked, must not offer the commit-or-revert line, and must still not
    call the row a missing file."""
    repo = _git_repo_with_committed_task(tmp_path)
    doc = repo / "autonomy" / "9998-new.md"
    doc.write_text(_task_body(names_script=True), encoding="utf-8")   # never added

    label = "autonomy/9998-new.md"
    monkeypatch.setattr(sys.modules[__name__], "_doc_files", lambda: [(label, doc)])
    drift = _unresolved() - PATH_KNOWN_UNFIXED
    assert drift == {f"{label}::repo:{_SKEW_SCRIPT}"}, sorted(drift)

    msg = _drift_report(drift)
    assert "UNTRACKED" in msg and label in msg, f"the text never says the file is new: {msg}"
    assert "committing or reverting" not in msg, (
        f"a file no commit holds was offered the tracked-file remedy: {msg}")
    assert _SKEW_SCRIPT in msg, f"the text never names the cited path to fix: {msg}"
    assert "not in this checkout" not in msg, (
        f"a working-tree skew was still reported as a missing file: {msg}")


def test_the_secondary_routing_nightly_docs_are_clean():
    """The two docs this round rewrote must resolve with no help from the
    ledger: the script, the item set, the decision artifact, the report the run
    reads, and the trend note it appends to must all be findable, one location
    each."""
    drift = {e for e in _unresolved()
             if e.startswith("skills/secondary-routing-eval/") or e.startswith("autonomy/85-")}
    assert drift == set(), f"the routing eval's own docs are still broken: {sorted(drift)}"


#: What a task file must contain to count as an instruction for this eval. Scanned
#: for the instrument rather than for a task id, because the id is retired.
EVAL_SCRIPT_NAME = "secondary_routing_eval.py"
#: The slug the skill loads under, and the door a scheduled task routes through.
EVAL_SKILL_NAME = "secondary-routing-eval"


def _routing_docs() -> dict[str, str]:
    """Every document that tells this eval's run what to do, keyed by label.

    The skill and an autonomy task are the same run's instructions read in either
    order, so a sentence corrected in one and not the other is a sentence the run
    will follow differently depending on which it opened — which is why this returns
    a dict and every node below loops over it rather than naming two paths.

    Task #85 was retired by Alan's ruling of 2026-09-26 (backlog **#1577**) and its
    file deleted, so today the dict holds the skill alone. The fleet is scanned
    rather than the path hardcoded because re-adding a task is the cheap move the
    ruling names, and a helper that quietly stopped matching would drop the pair back
    to one document with the suite green: a re-armed task is caught by this same loop.
    """
    docs = {
        "skill": (VAULT / "skills" / EVAL_SKILL_NAME / "SKILL.md").read_text(
            encoding="utf-8", errors="replace"),
    }
    docs.update(_tasks_naming_eval(VAULT / "autonomy"))
    return docs


def _tasks_naming_eval(autonomy_dir: Path) -> dict[str, str]:
    """Task files under `autonomy_dir` whose body names the eval instrument.

    Top-level `*.md` on purpose: that is the same non-recursive directory scan
    `app.autonomy.load_tasks` performs, so `_archived/` cannot smuggle a retired task
    back in, and it reads every status rather than only armed ones — stricter than the
    scheduler, which is the direction a witness should err in.
    """
    return {f"task ({path.name})": path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(autonomy_dir.glob("*.md"))
            if EVAL_SCRIPT_NAME in path.read_text(encoding="utf-8", errors="replace")}


def test_the_routing_doc_scan_finds_a_task_that_names_the_instrument(tmp_path):
    """The scan's positive control, which the deleted `85-*.md` glob did not need.

    `next(iter(glob("85-*.md")))` raised `StopIteration` the moment its document went
    away, so a vanished subject could not pass unnoticed. A scan that matches nothing
    looks exactly like a clean fleet, so this builds the task the scan is supposed to
    survive: if the fragment, the directory or the reader breaks, the pair silently
    returns to one document and every assertion below quietly applies to the skill
    alone. A decoy file is scanned alongside it to prove the fragment is doing the
    work and not "any file in the fleet".
    """
    (tmp_path / "97-rerouted.md").write_text(
        f"---\nskill_name: {EVAL_SKILL_NAME}\n---\n"
        f"runs eval/{EVAL_SCRIPT_NAME} nightly\n", encoding="utf-8")
    (tmp_path / "98-unrelated.md").write_text(
        "---\nskill_name: heartbeat\n---\nnothing to do with routing\n",
        encoding="utf-8")

    found = _tasks_naming_eval(tmp_path)

    assert list(found) == ["task (97-rerouted.md)"], (
        f"the scan returned {sorted(found)}: one document of two is what a broken "
        "scan reports, and the nodes reading _routing_docs() cannot tell that from a "
        "fleet that has no task")


def test_the_routing_skill_states_the_real_per_job_route():
    """Step 4 used to say a flip is made "in `config.yaml`" and that "a per-job
    route … does not exist yet". Both were false the moment
    `JOBS_ON_PRIMARY`/`_engine_for` landed: `config.yaml` has exactly two model
    slots, `primary` and `secondary`, and no per-job key, and following that
    sentence would have had a nightly set `secondary_enabled: false` — taking
    the engine down for all four jobs that were measured as keeps.

    Every document is held to it, not just the skill: a task file repeats the
    procedure for the run that reads the task row instead, and it named no
    route at all until item #1240, which left "how do I apply a flip"
    unanswered exactly where a flip is what the nightly is looking for. Task #85
    was retired (#1577), so the loop holds one document today and picks the pair
    back up if a task is ever re-added.
    """
    for label, body in _routing_docs().items():
        assert "JOBS_ON_PRIMARY" in body, (
            f"the {label} must name the knob that routes a job "
            "(app/secondary_models.py, consulted by _engine_for)")
        assert "--pin" in body, (
            f"the {label} must name the command that writes it; the module "
            "constant is never edited by hand")
        assert "not a `config.yaml` setting" in body, (
            f"the {label} must say where the route does NOT live: the only "
            "per-engine key in config.yaml is secondary_enabled, which starts "
            "and stops the engine for every job at once")
        assert "which does not exist yet" not in body, (
            f"the {label} again claims the per-job route is missing; it landed "
            "in app/secondary_models.py")


def test_the_nightly_instructions_name_one_location_for_the_trend():
    """Every instruction document for this eval, read through the one helper.

    They disagreed before: the skill said append to `eval/secondary-routing/trend.md`,
    the task said the same, and the four real runs wrote the vault instead — so
    whichever path this round picked, the documents had to move together or the next
    night drifted again. The node is named for the invariant rather than for the
    document count because #1577 deleted the task half: the count is whatever the
    fleet currently holds, and the one-location rule applies to each of them."""
    for name, doc in _routing_docs().items():
        assert "projects/lloyd/secondary-routing-eval/trend.md" in doc, (
            f"the {name} must point the trend row at the vault note that holds it")
        assert "eval/secondary-routing/trend.md" not in doc, (
            f"the {name} still names a repo trend file that nothing writes")



# ── #1531 — a clipped path quotation is not a path being named ───────────────

def test_a_clipped_path_quotation_is_not_read_as_a_phantom(tmp_path, monkeypatch):
    """The guard reads a quotation that ran out of room as a claim about a short
    file, and reddens three nodes on a real tree with no defect in it.

    `clip_skill_description` cuts a description to a character budget and marks the
    cut with `…` (`app/prompt_builder.py:992-996`); `scripts/skill_lint.py:822` writes
    that clipped string into a cell of `~/obsidian/autonomy/skill-lint-report.md`,
    which is an autonomy task file and therefore in this guard's own corpus. On
    2026-09-25 the report's `service-health-check` row clipped mid-path and left
    `…~/lloyd/agent-services/su…`; the guard extracted `agent-services/su`, asked
    the checkout for it, found nothing, and filed the report as drift. That broke
    `test_no_active_skill_or_task_names_a_path_absent_from_the_checkout` outright,
    and because the fixture tests assert their planted row is the *only* one, it
    broke the two probes that exist to prove this check can still fail.

    Four shapes, both sides of the rule. The clipped pair must produce no row: one
    cut after the `~/lloyd/` anchor, one cut inside a backticked token (the two
    sites where a marker can arrive, since the anchored classes stop at `…` and the
    backticked class carries it through). The unclipped pair pins the direction that
    must survive: a real path is still not a violation, and an absent file named in
    full is still exactly one.
    """
    from app.prompt_builder import clip_skill_description

    real = "agent-services/supervisor/supervisord.conf"
    absent = "eval/a_script_only_a_clipped_quotation_names_1531.py"
    clipped_anchor = clip_skill_description(f"run ~/lloyd/{real} to check the conf", 40)
    assert "…" in clipped_anchor and real not in clipped_anchor, clipped_anchor

    docs = [
        ("autonomy/9101-anchor-clipped.md", f"| `svc` | clipped | {clipped_anchor} |\n"),
        ("autonomy/9102-backticked-clipped.md", "see `agent-services/su…` for the conf\n"),
        ("autonomy/9103-anchor-real.md", f"run ~/lloyd/{real} to check the conf\n"),
        ("autonomy/9104-anchor-absent.md", f"run ~/lloyd/{absent} to do the thing\n"),
    ]
    files = []
    for label, text in docs:
        p = tmp_path / label.split("/")[-1]
        p.write_text(text, encoding="utf-8")
        files.append((label, p))
    real_docs = _doc_files()
    monkeypatch.setattr(sys.modules[__name__], "_doc_files",
                        lambda: real_docs + files)

    rows = {r for r in _unresolved() if r.split("::", 1)[0] in {l for l, _ in docs}}
    assert rows == {f"autonomy/9104-anchor-absent.md::repo:{absent}"}, (
        f"a clipped quotation was read as a phantom, or an absent file named in full "
        f"went unseen: {sorted(rows)}")
    assert _truncated("agent-services/su", "… |") and _truncated("app/x…"), (
        "_truncated stopped covering one of the two arrival shapes")


# ---------------------------------------------------------------------------
# #2157: a path the document says it CREATES is an output, not a citation
# ---------------------------------------------------------------------------

# Three vault paths, none of which exists on this machine (`~/obsidian/reports`
# is not a directory), so every row below is a row about absence and not about
# whatever a previous run left behind.
_WRITTEN = "~/obsidian/reports/a_ledger_report_the_job_writes_2157.md"
_MKDIRS = "~/obsidian/reports/a_copy_dir_the_job_mkdirs_2157"
_READS = "~/obsidian/reports/an_input_the_job_only_reads_2157.md"
_WRITTEN_ROW = "skills/2157-writer/SKILL.md::vault:reports/a_ledger_report_the_job_writes_2157.md"
_MKDIRS_ROW = "skills/2157-writer/SKILL.md::vault:reports/a_copy_dir_the_job_mkdirs_2157"
_READS_ROW = "skills/2157-writer/SKILL.md::vault:reports/an_input_the_job_only_reads_2157.md"


def _writer_body(report: str = _WRITTEN, target: str = _MKDIRS,
                 reads: tuple[str, ...] = ()) -> str:
    """A job instruction in the shape `referential-integrity-ledger` actually has.

    One command whose script takes `--report <path>`, one `mkdir -p` of the
    directory the dated copy goes in, and any file the job is told to read. Both
    write sites are the ones that went out in the real skill, verbatim in shape:
    `#2157`'s rows came from exactly these two commands naming files the job had
    not yet had a night to produce.
    """
    lines = [
        "# Ledger job",
        "",
        "1. `cd ~/lloyd && python3 -m scripts.maintenance.referential_integrity"
        f" --report {report}; echo EXIT=$?`",
        f"2. `mkdir -p {target} && cp {report} {target}/$(date -u +%F).md`",
    ]
    lines += [f"{i}. Read {p} first." for i, p in enumerate(reads, start=3)]
    return "\n".join(lines) + "\n"


def test_a_path_the_document_creates_is_not_drift_and_one_it_reads_is():
    """Both directions of the exemption in one assertion, because the half that
    must keep biting is the read path.

    `_WRITTEN` is named at a `--report` site and `_MKDIRS` at a `mkdir -p`, so
    neither is drift; `_READS` is named only as something to open, which is #85's
    defect and still exactly one row. The whole body is one doc, so a rule that
    exempted too much would show up here as an empty set.
    """
    rows = _absent_refs("skills/2157-writer/SKILL.md",
                        _writer_body(reads=(_READS,)), None)
    assert rows == {_READS_ROW}, (
        f"a job's own outputs were read as drift, or a path it only reads went "
        f"unseen: {sorted(rows)}")


def test_the_creation_must_be_in_the_same_document_and_at_that_exact_path():
    """The two ways this exemption could quietly rot into a list nobody maintains.

    Naming the same path without creating it is drift again — `_writer_body` puts
    a `mkdir` and a `--report` in one document, and that document's declaration
    exempts nothing for any other document, so there is no corpus-wide set of
    outputs to keep current. And `mkdir -p ~/obsidian/reports` does not exempt a
    file under `reports/`: the exemption is an exact path, because a parent
    directory named once would otherwise cover every report anyone files there.
    """
    named_only = _absent_refs("autonomy/9157-reader.md",
                              f"The report lives at {_WRITTEN}\n", None)
    assert named_only == {
        "autonomy/9157-reader.md::vault:reports/a_ledger_report_the_job_writes_2157.md"}, (
        f"a document that only names a path stopped being asked about it: "
        f"{sorted(named_only)}")

    parent_mkdir = _absent_refs(
        "skills/2157-writer/SKILL.md",
        f"1. `mkdir -p ~/obsidian/reports`\n2. The report is {_WRITTEN}\n", None)
    assert parent_mkdir == {_WRITTEN_ROW}, (
        f"a mkdir of the parent directory exempted a file inside it: "
        f"{sorted(parent_mkdir)}")


@pytest.mark.parametrize("site", [
    "<path>",                                     # a placeholder, not a claim
    "$(date -u +%F).md",                          # a shell substitution
    "$HOME/obsidian/reports/a_ledger_report_the_job_writes_2157.md",
    "./reports/a_ledger_report_the_job_writes_2157.md",
])
def test_a_write_site_that_is_not_a_rooted_path_exempts_nothing(site):
    """Fail-closed: the write site counts only when it names a checkout- or
    vault-rooted path, which is the same root claim `_named_paths` requires.

    `$HOME/obsidian/…` is the interesting row: the *scanner* does read it as a
    vault path (its lookbehind does not exclude `$`), so a rule keyed on the
    string rather than on a resolved `(tree, rel)` would exempt it and lose a
    real drift row. `$HOME/…` and `./…` normalize to nothing and the row stands,
    which is why `_declared_outputs` runs its tokens through the two anchored
    matchers instead of comparing text.
    """
    body = f"1. `mkdir -p {site}`\n2. The report is {_WRITTEN}\n"
    rows = _absent_refs("skills/2157-writer/SKILL.md", body, None)
    assert rows == {_WRITTEN_ROW}, (
        f"a write site that is not a rooted path ({site!r}) exempted an absent "
        f"file: {sorted(rows)}")


def test_the_ledger_job_that_made_main_red_is_exempt_by_its_own_write_sites():
    """The corpus that made three nodes red at `4f015e9f`, checked in the tree.

    `skills/referential-integrity-ledger/SKILL.md` and
    `autonomy/94-referential-integrity-ledger.md` — both committed to the vault,
    both filed 2026-10-03 — name `autonomy/referential-integrity-latest.md` and
    `autonomy/referential-integrity/`, which the job writes with `--report` and
    creates with `mkdir -p` on its first night. The first assertion is the one
    that was red: no `referential-integrity` row survives in the live corpus. The
    second credits the exemption to those documents' own write sites rather than
    to a new entry in any ledger, and asks only files that are still in the
    corpus, so a later rewrite of the job cannot break it by deleting something.
    """
    drift = {r for r in _unresolved() if "referential-integrity" in r}
    assert drift == set(), (
        f"a job's not-yet-written outputs are being counted as drift again: "
        f"{sorted(drift)}")

    for name in ("skills/referential-integrity-ledger/SKILL.md",
                 "autonomy/94-referential-integrity-ledger.md"):
        doc = VAULT / name
        if not doc.exists():
            continue
        declared = _declared_outputs(doc.read_text(encoding="utf-8",
                                                    errors="replace"))
        assert ("vault", "autonomy/referential-integrity-latest.md") in declared, name
        assert ("vault", "autonomy/referential-integrity") in declared, name


# ---------------------------------------------------------------------------
# #2223: a prose record that the job WROTE its report is a creation site too
# ---------------------------------------------------------------------------

# Two checkout paths under the directory the name-prior probe really writes
# into, neither of which is in the tree, so every row below is a row about
# absence and not about whatever a previous run left behind.
_WROTE_2223 = "~/lloyd/eval/djev/a_created_2223.json"
_OPEN_2223 = "~/lloyd/eval/djev/a_read_2223.json"
_WROTE_2223_PATH = "eval/djev/a_created_2223.json"
_OPEN_2223_PATH = "eval/djev/a_read_2223.json"
_PROSE_DOC = "autonomy/9223-prose-creation.md"
_WROTE_2223_ROW = f"{_PROSE_DOC}::repo:{_WROTE_2223_PATH}"
_OPEN_2223_ROW = f"{_PROSE_DOC}::repo:{_OPEN_2223_PATH}"


def _history_body() -> str:
    """The shape `autonomy/96-djev-name-prior-probe.md` has, wrapped where it
    wraps: the creation sentence breaks line just before the backticked path, and
    the same document also tells a run to open a file it must read.
    """
    return (f"The probe ran. It wrote\n`{_WROTE_2223}` and left\n"
            "`name_prior_2026-09-24.json` untouched. "
            f"Read `{_OPEN_2223}` for the flip rates.\n")


def test_a_prose_creation_record_is_not_drift_and_a_read_instruction_is():
    """Both halves of the #2223 clause in one node: the sentence shape that red
    the live corpus produces no row, and the sentence beside it still produces
    exactly one.

    The scanner has to yield BOTH paths before the exemption is asked, because a
    rule that silenced the whole document — or a matcher that stopped resolving
    anchored paths — would make an empty assertion here read as a fix. So the
    denominator is asserted first, the way `test_the_path_check_anchored_to_a_path_
    that_really_exists` does for the corpus.
    """
    body = _history_body()
    named = _named_paths(body, None)
    assert {("repo", _WROTE_2223_PATH), ("repo", _OPEN_2223_PATH)} <= named, (
        f"the scanner stopped yielding one of the two paths this node is about: "
        f"{sorted(named)}")
    rows = _absent_refs(_PROSE_DOC, body, None)
    assert rows == {_OPEN_2223_ROW}, (
        f"a history sentence about a report the job wrote was read as drift, or a "
        f"path the document only tells a run to open went unseen: {sorted(rows)}")


@pytest.mark.parametrize("sentence", [
    "It wrote {p} and left the earlier report untouched.",
    "The run created {p} before it exited.",
    "The report was written to {p} by the probe.",
    "Each night the job generates {p} fresh.",
    "It saves {p} and prints the path.",
])
def test_a_creation_stated_in_prose_exempts_only_the_path_it_names(sentence):
    """Five wordings of the same claim, because the corpus writes it in more than
    one tense and the rule is about the statement, not about one verb form. Each
    body also names a path the doc merely tells a run to read, so a rule that
    exempted the whole document shows up here as an empty set.
    """
    body = sentence.format(p=f"`{_WROTE_2223}`") + f" The same doc reads `{_OPEN_2223}`.\n"
    rows = _absent_refs(_PROSE_DOC, body, None)
    assert rows == {_OPEN_2223_ROW}, (
        f"{sentence!r} did not exempt exactly the report it names: {sorted(rows)}")


@pytest.mark.parametrize("verb", ["Read", "Open", "Run", "Check", "Patch"])
def test_a_verb_that_is_not_a_creation_record_keeps_the_row(verb):
    """The direction the fence exists to keep biting: #85's defect was a
    instruction naming a file no run can open, and a verb that asks a reader to
    touch a path is that instruction whatever tense it wears.
    """
    rows = _absent_refs("autonomy/9223-read.md", f"{verb} `{_WROTE_2223}` first.\n",
                        None)
    assert rows == {f"autonomy/9223-read.md::repo:{_WROTE_2223_PATH}"}, (
        f"a {verb}-style reference to an absent path stopped being a violation: "
        f"{sorted(rows)}")


@pytest.mark.parametrize("site", [
    "<path>",                                     # a placeholder, not a claim
    "$(date -u +%F).json",                          # a shell substitution
    "$HOME/lloyd/eval/djev/a_created_2223.json",
    "./eval/djev/a_created_2223.json",
    "eval/djev/a_created_2223.json",     # bare relative: the scanner reads this one
])
def test_a_prose_creation_site_that_is_not_a_rooted_path_exempts_nothing(site):
    """Fail-closed, keeping `_declared_outputs`' scoping (#2157's five shapes plus
    the bare relative word, which `_named_paths` DOES read from a backtick and so
    is the case where an exemption keyed on the string rather than on a resolved
    `(tree, rel)` would lose a real drift row).
    """
    body = f"It wrote `{site}` and the report lives at {_WROTE_2223}\n"
    rows = _absent_refs("skills/2223-writer/SKILL.md", body, None)
    assert rows == {f"skills/2223-writer/SKILL.md::repo:{_WROTE_2223_PATH}"}, (
        f"a prose write site that is not a rooted path ({site!r}) exempted an "
        f"absent file: {sorted(rows)}")


def test_a_prose_creation_record_is_scoped_to_its_document_and_exact_path():
    """The two ways this exemption could quietly rot into a list nobody maintains,
    the same two #2157 pinned for flag sites.

    A second document naming the same report without creating it is drift again:
    task 96's sentence exempts nothing for any other file, so the corpus never
    grows a set of known outputs to keep current. And a sentence about the job
    writing the DIRECTORY exempts no file inside it — an exact path, because a
    parent named once would otherwise cover every report anyone files there.
    """
    other = _absent_refs("autonomy/9223-other.md",
                         f"The report lives at {_WROTE_2223}\n", None)
    assert other == {f"autonomy/9223-other.md::repo:{_WROTE_2223_PATH}"}, (
        f"a document that only names a path stopped being asked about it: "
        f"{sorted(other)}")

    parent = _absent_refs("autonomy/9223-parent.md",
                          f"It wrote `~/lloyd/eval/djev` and the report is "
                          f"{_WROTE_2223}\n", None)
    assert parent == {f"autonomy/9223-parent.md::repo:{_WROTE_2223_PATH}"}, (
        f"a creation sentence naming the parent directory exempted a file inside "
        f"it: {sorted(parent)}")


def test_the_name_prior_probe_history_sentence_makes_no_row_in_the_live_corpus():
    """The corpus half of #2223: the document that reddened three nodes here,
    measured against the live vault and this checkout, with the vault untouched.

    `autonomy/96-djev-name-prior-probe.md` records that the probe run wrote
    `eval/djev/name_prior_<date>.json`. That report is untracked in the code tree
    — the task's own Never list bars it from `git add` — and `tests/conftest.py`
    forces this suite into a `git worktree` cut from HEAD, where an untracked file
    does not exist however fresh it is on disk. So a true history sentence became
    a dead-path row, and since the report is dated it arrived again the following
    week. The item refuses deleting the history, so what changes is the node.
    """
    drift = {r for r in _unresolved() if "name_prior" in r}
    assert drift == set(), (
        f"a dated report the probe wrote is being counted as drift again: "
        f"{sorted(drift)}")

    doc = VAULT / "autonomy" / "96-djev-name-prior-probe.md"
    if doc.exists():
        body = doc.read_text(encoding="utf-8", errors="replace")
        assert re.search(r"It wrote\s+`/home/alansrobotlab/lloyd/eval/djev/"
                         r"name_prior_[0-9-]{8,10}\.json`", body), (
            "the history sentence this rule was written for has left the document, "
            "so this node is no longer crediting the exemption to anything")
        rows = _absent_refs("autonomy/96-djev-name-prior-probe.md", body, None)
        assert not [r for r in rows if "name_prior" in r], (
            f"the rule resolved elsewhere and the history sentence is a row again: "
            f"{sorted(rows)}")


# ---------------------------------------------------------------------------
# #2455: the two task-96 surfaces must name the root the shipped probe writes to.
#
# This is the boundary the last three rounds of this area crossed badly. #2232's wall
# was a stray file; #2455 moves the default write target out of the code tree, and the
# instruction that reaches a worker is not `--out-dir`'s default — it is the sentence in
# the skill and the task front matter. A probe whose default moved while its skill still
# said "the only file a run may create is its own default
# `eval/djev/name_prior_<run date>.json`" would tell every future run to write into
# `~/lloyd` again: a doc-only change re-arms the drift, and a code-only change leaves the
# doc ordering a run to do something the code no longer does. So both halves are read
# here, against one measurement — `app.paths`' own constant.
# ---------------------------------------------------------------------------

# The report root spelled the way a vault document spells it: `~`, the data root's own
# directory name, and the `eval/djev/` leaf. A LITERAL on purpose. The first version
# derived this string from `PRODUCTION_DATA_ROOT`, and deriving both sides of a path
# equality is how a rail passes for every root whatsoever — including one no document
# names — so the two comparisons below could not have failed for any value. `PRODUCTION_DATA_ROOT`
# is the one binding `tests/conftest.py` never redirects (`DATA_ROOT` is a throwaway under
# this suite), so it is where a real directory name can be checked AGAINST this literal;
# if the root moves, this line reddens and the two documents have to move with it.
_DATA_ROOT_REPORT_TAIL = "lloyd-data/eval/djev/"
_TASK96 = "autonomy/96-djev-name-prior-probe.md"
_SKILL96 = "skills/djev-name-prior-probe/SKILL.md"


def _task_as_read(raw: str) -> str:
    """An autonomy task document as the dispatched run reads it, not as the bytes on disk.

    The front matter of `autonomy/NN-*.md` is YAML and its long instructions are quoted
    scalars, which whatever edits the file re-flows at eighty columns. YAML folds such a break
    back into a single space, so the sentence a worker is graded on and the sentence on disk
    are not the same string. #4776 is the proof: the nightly pass re-flowed
    `autonomy/96-djev-name-prior-probe.md` on 2026-12-01 (vault `0c27c446f`) and put a hard
    break between `Never call Edit` and `or Write`, reddening the node below over a def that
    still prohibits both tools verbatim. The seam is the def's YAML parse: the dispatcher reads
    these files through `parse_frontmatter_text` (`agent_mcp/_shared.py`, reached from
    `app/autonomy.py`), whose first arm is plain `yaml.safe_load` — the arm used here — so a
    folded scalar reaches this assertion by the route it reaches the run's own
    `tool_not_called: Edit` and `tool_not_called: Write` checks.

    Folding is the only reading that makes a PRESENCE check mean what it claims, and it is the
    stronger reading on the absence side too: a forbidden phrase that a wrap split in two is
    invisible to raw bytes while remaining one phrase to the run. One text, both halves.
    """
    import yaml  # module-scope would widen this file's import surface for one helper

    head = re.match(r"^---\n(.*?)\n---\n", raw, re.S)
    if not head:
        return raw                       # no front matter: the bytes are the whole document
    seen: list[str] = []

    def walk(node) -> None:
        if isinstance(node, str):
            seen.append(node)
        elif isinstance(node, dict):
            for key, val in node.items():
                seen.append(str(key))
                walk(val)
        elif isinstance(node, (list, tuple)):
            for val in node:
                walk(val)

    walk(yaml.safe_load(head.group(1)))
    return "\n".join(seen) + "\n" + raw[head.end():]


def test_the_two_task_96_surfaces_name_the_data_root_the_probe_actually_writes_to():
    """The instruction a run reads, pinned to the constant that answers for it (#2455).

    A rail nobody documented is a rail the next round removes as an obstruction, and a
    document that documents the OLD target is worse: it is an instruction, not a record.
    The prohibition list is asserted in the same node because the fix and the prohibition
    are the same paragraph — an edit that renames the report path by rewriting the Never
    list would leave the task free to `git add` the tracked corpus it is told to leave
    byte-for-byte alone.

    The def is read through `_task_as_read`, so every sentence below is graded against the
    folded text the scheduler hands the worker rather than against the line-break positions
    some editor chose when it re-flowed the file: #4776 reddened this node on `Never call Edit
    or Write` purely because a nightly pass had wrapped it, with the prohibition intact and
    the two `tool_not_called` checks above it still machine-enforcing exactly that.
    """
    task = _task_as_read((VAULT / "autonomy" / "96-djev-name-prior-probe.md").read_text())
    skill = (VAULT / "skills" / "djev-name-prior-probe" / "SKILL.md").read_text()

    # The shipped default and the code tree, one comparison, no literal home path here:
    # under this suite `app.paths` may be redirected, and what must not move is that the
    # report root hangs off DATA_ROOT at `eval/djev/` and never inside the checkout.
    assert EVAL_DJEV_REPORTS_DIR == DATA_ROOT / "eval" / "djev", EVAL_DJEV_REPORTS_DIR
    assert not EVAL_DJEV_REPORTS_DIR.is_relative_to(ROOT), (
        "the report root is back inside the code tree, which is the stray #2232 and "
        "#2455 are both about")
    # Now the two sides of the sentence meet: the literal the documents quote, the account
    # home it hangs under, and the constant the probe defaults to. Each pair is a real
    # equality between a spelling and a resolution, so a wrong literal, a relocated root or
    # a renamed data directory each fails here with the one that moved named.
    assert PRODUCTION_DATA_ROOT == ACCOUNT_HOME / "lloyd-data", (
        f"the production data root moved: {PRODUCTION_DATA_ROOT}. This node's literal, "
        "_DATA_ROOT_REPORT_TAIL and both task-96 documents name it and have to move together")
    assert ACCOUNT_HOME / _DATA_ROOT_REPORT_TAIL.rstrip("/") == (
            PRODUCTION_DATA_ROOT / "eval" / "djev"), (
        f"the documents quote ~/{_DATA_ROOT_REPORT_TAIL} but the code's root is "
        f"{EVAL_DJEV_REPORTS_DIR} resolving under {PRODUCTION_DATA_ROOT}")

    for name, text in ((_TASK96, task), (_SKILL96, skill)):
        assert f"~/{_DATA_ROOT_REPORT_TAIL}" in text, (
            f"{name} does not name the data-root report path, so a run is still told to "
            f"write its report into ~/lloyd")
        # And the code-tree root has to be gone from every sentence that states a RULE.
        # The one code-tree path that may stay is the exempted history sentence below.
        # `<run date>` and `<date>` are the two placeholder spellings the two documents
        # use for the same file, so both are swept: the first version of this list matched
        # only `<run date>` and left the skill's own opening paragraph — "writes
        # `eval/djev/name_prior_<date>.json`" — still instructing a run at the code tree.
        for old in ("`eval/djev/name_prior_<run", "`eval/djev/name_prior_<date>",
                    "~/lloyd/eval/djev/name_prior_", "$HOME/lloyd/eval/djev/name_prior_",
                    f"`{PRODUCTION_DATA_ROOT / 'eval' / 'djev'}"):
            assert old not in text, (
                f"{name} still points a run at the code-tree report path: {old!r}")

    # The two consequences the task file used to state as rules for a run, both false of
    # one now: that the report "is untracked in `~/lloyd`" and that a run "leaves a file
    # for the lander". They were false even as written — `c4f1d616` had committed the file
    # the day before this item was filed — and under the moved default they are false in
    # the stronger way, because no run creates the path at all.
    for false_claim in ("is untracked in `~/lloyd`", "for the lander",
                        "leaves a file"):
        assert false_claim not in task, (
            f"task 96 is advertising the stray again: {false_claim!r}")

    # The exempted history sentence, anchored rather than assumed: the absence check above
    # and the #2223 exemption below both stand on that one creation record, so if it ever
    # leaves the document the exemption is credited to nothing and the code-tree path a
    # run once wrote stops being a record of anything.
    history = re.search(r"It wrote\s+`[^`]*name_prior_[0-9-]{8,10}\.json`", task)
    assert history and "/lloyd/eval/djev/" in history.group(0), (
        "the creation record the #2223 exemption covers is gone or reworded, so task 96 "
        "has a code-tree path named with nothing exempting it")

    # Load-bearing prohibitions, verbatim: the fix renamed a path inside these
    # sentences and must not have widened or thinned any of them.
    for sentence in ("Never call Edit or Write",
                     "`--samples`, `--url`, `--out-dir`, `--date` or `--corpus`",
                     "stays byte-for-byte as it is"):
        assert sentence in skill, f"the skill's Never list lost its own words: {sentence}"
    for sentence in ("Never call Edit or Write",
                     "`--samples`, `--url`, `--out-dir`, `--date`, `--corpus`",
                     'echo "EXIT=$?"',
                     "djev name prior probe: exit"):
        assert sentence in task, f"the task front matter lost its own words: {sentence}"


def test_a_prohibition_the_yaml_editor_wrapped_still_reads_as_one_prohibition():
    """`_task_as_read` is load-bearing, and this fixture is where that is proved.

    Planted rather than read off the live def, because the re-flow that broke #4776 is not
    something a test may wait an arbitrary number of nights to repeat: a `description:` whose
    quoted scalar YAML folds across a hard break is ONE prohibition to the run graded on it and
    TWO truncated fragments to a `read_text()`. The control carries the weight — without the
    first assertion the fixture could satisfy the second by having been written on one line,
    which is how a folding test ends up testing nothing.
    """
    raw = ("---\n"
           "description: 'Never call Edit\n"
           "  or Write, never add a flag'\n"
           "---\n"
           "# task 96 fixture\n")
    assert "Never call Edit or Write" not in raw, (
        "the fixture is unwrapped, so this node proves nothing about folding")
    assert "Never call Edit or Write" in _task_as_read(raw), (
        "the fold did not restore the sentence, so a re-flow of the live def reddens the "
        "node above for the wrong reason again")


# ---------------------------------------------------------------------------
# #2223 half two: a path quoted as the payload of an exception is an absence
# record, not a citation — the polarity half that tense cannot carry
# ---------------------------------------------------------------------------

_ERRORED_2223 = "~/lloyd/eval/djev/a_errored_2223.json"
_ERRORED_2223_PATH = "eval/djev/a_errored_2223.json"
_ERR_DOC = "autonomy/9223-runlog.md"
_ERR_ROW = f"{_ERR_DOC}::repo:{_ERRORED_2223_PATH}"
# The same `read` instruction this file plants elsewhere, under THIS node's label.
_ERR_OPEN_ROW = f"{_ERR_DOC}::repo:{_OPEN_2223_PATH}"


def test_a_path_named_only_as_an_exception_payload_makes_no_row():
    """`FileNotFoundError: <path>` is the fence's own verdict, already published.

    The second #2223 offender is not task 96 at all: by the time this round ran,
    `autonomy/76-queue-health-check.md` had appended a run record quoting
    `FileNotFoundError: /home/…/memory/scratchpads/2f363115-…`, and that row reddened
    the same three nodes for the same reason — a document faithfully reporting that
    a path could not be opened counted as a claim that the path should exist. A
    creation record and an absence record are both past tense and point opposite
    ways, which is why the rule keys on the speaker.

    The denominator is asserted through a sibling path the same document asks a run
    to open, so a rule that silenced the whole page cannot pass here.
    """
    body = (f"The run failed. The traceback's last line reads\n"
            f"`FileNotFoundError: {_ERRORED_2223}`\n"
            f"Read `{_OPEN_2223}` for the flip rates.\n")
    named = _named_paths(body, None)
    assert {("repo", _ERRORED_2223_PATH), ("repo", _OPEN_2223_PATH)} <= named, (
        f"the scanner stopped yielding one of the two paths this node is about: "
        f"{sorted(named)}")
    rows = _absent_refs(_ERR_DOC, body, None)
    assert rows == {_ERR_OPEN_ROW}, (
        f"a quoted FileNotFoundError naming the missing file was counted as drift, "
        f"or the read instruction beside it went unseen: {sorted(rows)}")

    quoted = (f"`FileNotFoundError: [Errno 2] No such file or directory: "
              f"'{_ERRORED_2223}'`\n")
    assert _absent_refs(_ERR_DOC, quoted, None) == set(), (
        "the errno form of the same message, which is what Python's own "
        "FileNotFoundError prints, is not recognised")


@pytest.mark.parametrize("sentence", [
    "ValueError: bad key in {p} — fix it by hand.",
    "KeyError: while editing the config at {p} the parser gave up.",
    "RuntimeError: copy the template to {p} and retry.",
])
def test_an_exception_message_that_only_mentions_a_path_keeps_the_row(sentence):
    """Fail-closed on the payload position, which is what keeps this from becoming
    "anything near the word Error is exempt".

    A message *about* something else that happens to name a path (`ValueError: bad
    key in ~/lloyd/x`) is a live reference with a dramatic wrapper — the reader is
    still told to go fix that file — and the third is an instruction wearing an
    exception's clothes. Only a message whose entire payload is the path says the
    path is missing, which is the one claim that cannot also be a citation.
    """
    body = sentence.format(p=_ERRORED_2223) + f"\nThe doc also reads `{_OPEN_2223}`.\n"
    rows = _absent_refs(_ERR_DOC, body, None)
    assert _ERR_ROW in rows, (
        f"{sentence!r} is not an absence record and lost its row: {sorted(rows)}")


@pytest.mark.parametrize("payload", [
    "$HOME/lloyd/eval/djev/a_errored_2223.json",
    "./eval/djev/a_errored_2223.json",
    "eval/djev/a_errored_2223.json",
])
def test_an_unrooted_exception_payload_exempts_nothing(payload):
    """Same scoping as every sibling rule: the exemption is keyed on a resolved,
    root-anchored `(tree, rel)`, so a payload that normalizes to nothing exempts
    nothing and the drift row survives.
    """
    body = (f"`FileNotFoundError: {payload}`\n"
            f"The report lives at {_ERRORED_2223}\n")
    rows = _absent_refs(_ERR_DOC, body, None)
    assert rows == {_ERR_ROW}, (
        f"an unrooted exception payload ({payload!r}) exempted an absent file: "
        f"{sorted(rows)}")


def test_the_run_record_row_that_red_this_file_makes_no_row_in_the_live_corpus():
    """The live-corpus half of the second offender, with the vault left alone.

    `autonomy/76-queue-health-check.md:122` is one bullet of an Activity Log the
    autonomy harness appends after every run of task 76, and the writer clips it
    mid-path with no `…` to mark it — the bullet ends `-c4f` where the file it
    quotes was `…-c4f.md`. So it cannot be reworded at the source the way #2026's
    incident note was (the next run re-appends it) and it cannot be a
    `PATH_KNOWN_UNFIXED` entry (one UUID per incident, unbounded). It is the reason
    this is a rule and not a cleanup.
    """
    drift = {r for r in _unresolved() if "scratchpads/" in r}
    assert drift == set(), (
        f"a quoted FileNotFoundError is counted as drift again: {sorted(drift)}")

    doc = VAULT / "autonomy" / "76-queue-health-check.md"
    if doc.exists():
        # The denominator again: the row this rule was written for has to still be
        # in the document, or the assertion above is crediting the exemption to
        # nothing and would pass on a corpus that stopped containing the case.
        body = doc.read_text(encoding="utf-8", errors="replace")
        assert re.search(r"FileNotFoundError:\s*/home/\S+", body), (
            "task 76's Activity Log no longer quotes a FileNotFoundError, so this "
            "node is no longer measuring the shape it exists for")
        rows = _absent_refs("autonomy/76-queue-health-check.md", body, None)
        assert not [r for r in rows if "scratchpads/" in r], (
            f"the rule resolved elsewhere and the run record is a row again: "
            f"{sorted(rows)}")


# --- #2354: a generated dangling report is ABOUT its paths, not citing them -----

_LEDGER_2354 = "autonomy/92354-referential-integrity.md"
_LISTED_2354 = "scripts/a_script_the_ledger_lists_2354.py"
_PROSED_2354 = "scripts/a_script_the_ledger_prose_names_2354.py"
_INSTRUMENT_2354 = "scripts/maintenance/referential_integrity.py"
_LISTED_ROW = f"{_LEDGER_2354}::repo:{_LISTED_2354}"
_PROSED_ROW = f"{_LEDGER_2354}::repo:{_PROSED_2354}"


def _ledger_body(listed=(), prose=(), *, keys=None, bullets=True, raw_block=None):
    """The shape `scripts/maintenance/referential_integrity.py:436-466` writes: a
    header naming the instrument that ran, one bullet per dangling cite, then the
    `ri:dangling` machine block that script appends for its own night-to-night diff.

    `listed` is what the sweep enumerated. `prose` is what the report's SENTENCES name
    — the script a reader is told to run — which stays a citation, because the rule keys
    on enumeration and not on the document as a whole. `keys` overrides the block's
    payload verbatim and `raw_block` replaces the whole block comment, so a malformed
    one can be tested; `bullets=False` drops the bullet lines so the block alone is in
    play.
    """
    lines = ["# Referential integrity — loaded memory", "",
             f"Run 2026-10-07T12:00:54Z by `{_INSTRUMENT_2354}` (#882). Report only.",
             "", "## Dangling", ""]
    if bullets:
        for i, path in enumerate(listed):
            lines.append(f"- `lloyd/USER.md:{28 + i}` → `{path}` — "
                         "stat:repo_root|vault_root|data_root|citing_dir (none exist)")
    else:
        lines.append("- none")
    lines += ["", "## Exempt", "", "- none", ""]
    for path in prose:
        lines.append(f"See `{path}` before re-running the sweep.")
    if raw_block is not None:
        lines += ["", raw_block, ""]
    else:
        payload = (keys if keys is not None
                   else [f"lloyd/USER.md:{28 + i} -> {p}"
                         for i, p in enumerate(listed)])
        lines += ["", f"<!-- ri:dangling {json.dumps(payload)} -->", ""]
    return "\n".join(lines)


def test_what_a_dangling_ledger_lists_makes_no_row_and_what_its_prose_names_does():
    """#2354 clause 2: the referential-integrity report is an enumeration of cites that
    do not resolve, so a path it lists is the path it is ABOUT, and a path its prose
    tells a reader to run is still a citation it owes.

    The denominators beside the assertion are the point of the node: `_recorded_sites`
    is a subtraction, so a fixture whose absent scripts the scanner never yielded in the
    first place turns an empty row set green while the rule does nothing — the exact
    shape #2312 was filed for. Both scripts are checked absent first, then named, then
    the row set is compared exactly, and the instrument the header cites is asserted
    present in `named` so the fixture cannot silently stop looking like the report it
    models.
    """
    for rel in (_LISTED_2354, _PROSED_2354):
        assert not (ROOT / rel).exists(), f"{rel} really exists in the checkout"
    body = _ledger_body(listed=(_LISTED_2354,), prose=(_PROSED_2354,))
    named = set(_named_paths(body, None))
    assert {("repo", _LISTED_2354), ("repo", _PROSED_2354)} <= named, (
        "the scanner yielded neither of the two absent scripts this node is about, so "
        f"an empty row set would prove nothing: {sorted(named)}")
    assert ("repo", _INSTRUMENT_2354) in named, (
        "the fixture no longer names the instrument the way the real report does, so "
        "the control below measures nothing")
    rows = _absent_refs(_LEDGER_2354, body, None)
    assert rows == {_PROSED_ROW}, (
        "a path the report enumerates should be its subject and a path its prose "
        f"names should keep its row: {sorted(rows)}")


def test_a_dangling_target_exempted_under_one_tree_does_not_claim_the_other():
    """One tree per target, the direction that fails safe.

    `~/obsidian/scripts/x` and `scripts/x` are the same string after the root, but the
    report proved only the first is gone and the checkout copy is a different file: a
    rule that exempted both would let a vault row silently excuse a skill's claim about
    a checkout path that the sweep never looked at. So the vault-spelled target is
    swallowed and the checkout-spelled one keeps its row.
    """
    rel = "scripts/a_script_the_ledger_lists_2354.py"
    assert not (VAULT / rel).exists(), f"{rel} really exists in the vault"
    assert not (ROOT / rel).exists(), f"{rel} really exists in the checkout"
    body = _ledger_body(listed=(f"~/obsidian/{rel}",), prose=(rel,))
    named = set(_named_paths(body, None))
    assert {("vault", rel), ("repo", rel)} <= named, (
        f"the scanner yielded only one spelling, so the comparison is vacuous: "
        f"{sorted(named)}")
    rows = _absent_refs(_LEDGER_2354, body, None)
    assert rows == {f"{_LEDGER_2354}::repo:{rel}"}, (
        "the vault-spelled target leaked into the checkout tree: "
        f"{sorted(rows)}")


@pytest.mark.parametrize("raw_block", [
    '<!-- ri:dangling ["lloyd/USER.md:28 -> scripts/a_2354.py"',
    '<!-- ri:dangling {"dangling": "an object where the sweep writes a list"} -->',
    '<!-- ri:dangling [unclosed, -->',
])
def test_a_ledger_whose_block_cannot_be_read_exempts_nothing(raw_block):
    """The gate is a PARSEABLE block, and it fails closed.

    A report truncated mid-write, one holding an object where the sweep writes a list,
    and one whose payload is not JSON each exempt nothing — including the well-formed
    bullets sitting above them, because a document that cannot prove it is a generated
    sweep has no proof to spend on a path. Main went red on a report that happened to be
    accurate; going green on one that is not, or on a hand-written note that only looks
    like one, would be the worse failure.
    """
    body = _ledger_body(listed=(_LISTED_2354,), prose=(_PROSED_2354,),
                        raw_block=raw_block)
    rows = _absent_refs(_LEDGER_2354, body, None)
    assert rows == {_LISTED_ROW, _PROSED_ROW}, (
        f"a block that cannot be parsed still exempted a path ({raw_block!r}): "
        f"{sorted(rows)}")


#: Each `(entry, what it yields)` pair is one line of a `ri:dangling` payload. The
#: last row is the control: the ONE spelling among these that the sweep itself could
#: have written is the one that yields a target.
@pytest.mark.parametrize("entry, expected", [
    (123, set()),
    ("no arrow separator here", set()),
    ("lloyd/USER.md:28 -> ~/lloyd/scripts/a_script_the_ledger_lists_2354.py […]",
     set()),
    ("lloyd/USER.md:28 -> obsidian/scripts/a_script_the_ledger_lists_2354.py", set()),
    ("lloyd/USER.md:28 -> ~/lloyd-data/_pipeline/owed-ledger.json", set()),
    ("lloyd/USER.md:28 -> ~/lloyd/scripts/a_script_the_ledger_lists_2354.py",
     {("repo", "scripts/a_script_the_ledger_lists_2354.py")}),
])
def test_an_entry_counts_only_when_it_names_a_scannable_target(entry, expected):
    """Inside a block that parses, an entry still has to name a target the scanner could
    have produced, and it contributes its TARGET and never its citing half.

    A non-string, a key with no ` -> ` separator, a clipped path, a root this test does
    not model (the data root), a spelling neither rooted regex accepts, and the citing
    half of every one of them each yield nothing — so a malformed report can only leave
    a row red, never excuse one. `lloyd/USER.md` sits on the left of a real dangling key
    every night and is still not exempt from naming a path it needs.

    Asserted against `_dangling_targets` and not `_absent_refs` because the claim here
    is about what one entry names. The end-to-end node through the whole row pipeline is
    `test_what_a_dangling_ledger_lists_makes_no_row_and_what_its_prose_names_does`.
    """
    body = _ledger_body(listed=(), bullets=False, keys=[entry])
    assert _dangling_targets(body) == expected, (
        f"entry {entry!r} yielded the wrong target set")


# --- #2484: the exemption has to reach the target the sweep actually spells ------

#: One target spelled the way the writer spells every target. The 2026-10-09 report
#: listed `app/memory.py:610`, `app/inner_voice.py:183` and
#: `app/agent_chat_providers/claude_provider.py:491`, each with its line, and the five
#: path nodes went red on all three. #2354's own fixtures only ever exercised the
#: suffix-free spelling — the two rows that rule swallowed on 2026-10-07 were
#: `scripts/autonomy_status.py` and `scripts/util/owed.py`, both written without a line —
#: so the rule was proven against the one shape that already worked and the first report
#: to spell its targets with a line number reddened main.
_LINE_SUFFIXED_2484 = f"{_LISTED_2354}:610"


@pytest.mark.parametrize("listed", (_LISTED_2354, _LINE_SUFFIXED_2484))
def test_a_line_numbered_target_makes_no_row_the_way_a_suffix_free_one_does(listed):
    """#2484 clause 1: a report that enumerates `scripts/x.py:610` is ABOUT
    `scripts/x.py`, exactly as one enumerating `scripts/x.py` is, and the row the scanner
    yields for it is `repo:scripts/x.py` in both cases.

    One parametrized node because the defect WAS the gap between the two spellings and
    not a missing rule: `_named_paths` cuts a backticked token at its first colon, so the
    row was suffix-free from the start, while `_classify_target` handed the enumerated
    target back with `:610` still on it. `_recorded_sites` then subtracted a pair no row
    ever carried, `_absent_refs` returned the row, and the report was charged for citing
    the paths it exists to enumerate. Both arms assert one identical row set, so an
    exemption that fires only on whichever spelling the fixture happened to invent cannot
    pass here — which is how #2354 shipped green.

    The prose script is both denominator and rail in every arm: it keeps its row in both
    arms, so an implementation that exempted the whole DOCUMENT rather than the enumerated
    target turns the last assertion red instead of looking like a fix.
    """
    for rel in (_LISTED_2354, _PROSED_2354):
        assert not (ROOT / rel).exists(), f"{rel} really exists in the checkout"
    body = _ledger_body(listed=(listed,), prose=(_PROSED_2354,))
    named = set(_named_paths(body, None))
    assert ("repo", _LISTED_2354) in named, (
        "the scanner did not yield the absent script this node is about, so an empty "
        f"row set would prove nothing: {sorted(named)}")
    assert _dangling_targets(body) == {("repo", _LISTED_2354)}, (
        f"the target spelled {listed!r} did not classify to the path the sweep proved "
        "absent, so it exempts nothing")
    rows = _absent_refs(_LEDGER_2354, body, None)
    assert rows == {_PROSED_ROW}, (
        f"a target spelled {listed!r} was charged as a citation: {sorted(rows)}")


#: The four rows above the line are the four spellings #2484 changes; every row below it
#: has to keep the answer it gave before a line suffix was ever considered.
@pytest.mark.parametrize("raw, expected", [
    (_LINE_SUFFIXED_2484, ("repo", _LISTED_2354)),
    (f"~/lloyd/{_LISTED_2354}:610", ("repo", _LISTED_2354)),
    (f"~/obsidian/{_LISTED_2354}:610", ("vault", _LISTED_2354)),
    (f"{_LINE_SUFFIXED_2484} ", ("repo", _LISTED_2354)),
    (_LISTED_2354, ("repo", _LISTED_2354)),
    (f"{_LISTED_2354}:610-620", ("repo", f"{_LISTED_2354}:610-620")),
    (f"{_LISTED_2354}:610,611", ("repo", f"{_LISTED_2354}:610,611")),
    (f"{_LISTED_2354}#L610", ("repo", f"{_LISTED_2354}#L610")),
    (f"{_LISTED_2354}:line", ("repo", f"{_LISTED_2354}:line")),
    (f"{_LISTED_2354}:6\N{HORIZONTAL ELLIPSIS}", None),
    ("~/lloyd-data/_pipeline/owed-ledger.json:9", None),
    ("a_bare_name_2484.py:610", None),
])
def test_the_only_suffix_the_rule_strips_is_a_trailing_line_number(raw, expected):
    """#2484 clause 2: the cut is `:` + digits + end and nothing else, so a target
    carrying any other trailing text, a clipped path, or a root this test does not model
    classifies exactly as it did before the suffix rule existed.

    Asserted against `_classify_target` itself because the claim is about one string: the
    range, the list, the `#L610` and the word after the colon each still name a path no
    row asked about, which is the only reason they are allowed to classify unchanged —
    they exempt nothing. A strip written as "drop everything after the last colon" passes
    the four rows above it and goes red on these eight, and that is the difference between
    a rule keyed on the one shape the sweep emits and a rule that quietly stops reading
    any target containing a colon.
    """
    got = _classify_target(raw)
    assert got == expected, f"{raw!r} classified as {got!r}, not {expected!r}"


def test_a_target_that_is_not_a_single_line_number_keeps_its_row():
    """#2484 clause 2 through the whole row pipeline: `:610-620` is not a line number, so
    the report still owes the row and this node still goes red.

    This is the control the string-level node above cannot be. An over-wide strip does not
    misclassify one string in a way a reader can spot — it silently empties the report's
    row set, which is the green that would have made #2484 look fixed while the check had
    stopped reading dangling reports at all. The scanner is asserted to yield the path
    first, so the rows below measure the rule and not a pattern that stopped matching.
    """
    body = _ledger_body(listed=(f"{_LISTED_2354}:610-620",), prose=(_PROSED_2354,))
    named = set(_named_paths(body, None))
    assert ("repo", _LISTED_2354) in named, (
        "the scanner yielded neither script, so a red row here would prove nothing: "
        f"{sorted(named)}")
    rows = _absent_refs(_LEDGER_2354, body, None)
    assert rows == {_LISTED_ROW, _PROSED_ROW}, (
        f"a `:610-620` target was exempted as if it were a line number: {sorted(rows)}")


def test_the_three_paths_the_live_report_lists_are_not_in_the_allowlist():
    """#2484 clause 5: the green in this file comes from the reader rule, not from a row
    in `PATH_KNOWN_UNFIXED`.

    Parking the three paths is the route the check's own message refuses for a document
    whose entire content is its own enumeration, and it is also the route that would make
    this round look like it worked: three rows added, five nodes green, and main red again
    the first night the report lists a path with a line number, because nothing about
    `_classify_target` changed. A row here would not be caught by any later node — the
    ledger has no count and no freshness check — so the names the round refused to park
    are pinned absent.
    """
    for rel in ("app/memory.py", "app/inner_voice.py",
                "app/agent_chat_providers/claude_provider.py"):
        assert not [row for row in PATH_KNOWN_UNFIXED if rel in row], (
            f"{rel} was parked in PATH_KNOWN_UNFIXED, which buys a green run and leaves "
            "the report red on its next line-numbered target")


def test_a_path_the_ledger_lists_still_reads_as_drift_in_a_skill():
    """The exemption belongs to the document that enumerated the path.

    `_recorded_sites` is called one body at a time, and that scoping is the whole reason
    this is a rule and not a list: a skill that names a script the nightly sweep happens
    to have listed as dangling is still claiming a path it needs, and no report written
    about somebody else's cite can retire that claim.
    """
    body = f"See `{_LISTED_2354}` before re-running the sweep.\n"
    rows = _absent_refs("skills/2354-some-skill/SKILL.md", body, None)
    assert rows == {"skills/2354-some-skill/SKILL.md::repo:" + _LISTED_2354}, (
        f"the ledger's exemption leaked into another document: {sorted(rows)}")


def test_the_live_dangling_report_loses_its_own_rows_and_nothing_else():
    """#2354 on the document that actually red main, with a denominator that says the
    rule did work.

    The dangling report is rewritten every night, so this node asserts the shape and
    never a count: the report contributes no row at all; at least one path it enumerates
    is a path the scanner named and could not find, which is what the rule swallowed;
    and the resolver its own header cites is named but NOT swallowed, which is what
    keeps "the report is its own subject" from collapsing into "the report is exempt".
    """
    label = "autonomy/referential-integrity-latest.md"
    doc = VAULT / label
    assert doc.exists(), f"{label} is not where the nightly job writes it"
    body = doc.read_text(encoding="utf-8", errors="replace")

    def _exists(pair):
        tree, rel = pair
        return ((ROOT if tree == "repo" else VAULT) / rel).exists()

    assert _absent_refs(label, body, None) == set(), (
        "the dangling report is still being read as a set of citations")
    named = set(_named_paths(body, None))
    swallowed = _dangling_targets(body)
    assert any(p in named and not _exists(p) for p in swallowed), (
        "the rule swallowed nothing on the real report, so the assertion above proves "
        f"nothing about it; the sweep named {sorted(named)[:6]} this run")
    assert ("repo", _INSTRUMENT_2354) in named, (
        "the live report stopped naming the resolver that writes it")
    assert ("repo", _INSTRUMENT_2354) not in swallowed, (
        "the rule is swallowing the report's own prose citation of the resolver, which "
        "is silencing the document rather than reading it as a subject")


# ── #3456 — the published-maxima cadence: a prose contract against a CLI that
#            takes no argument ────────────────────────────────────────────────

_PROBE_TASK = "106-published-maxima-probe-daily-record.md"
_PROBE_SKILL = "published-maxima-probe-daily-record"
_PROBE_SCRIPT = "scripts/maintenance/published_maxima_probe.py"
_PROBE_CMD = f"cd ~/lloyd && .venvs/lloyd/bin/python {_PROBE_SCRIPT}"
_PROBE_JOURNAL = "/home/alansrobotlab/lloyd-data/_pipeline/automod/published-maxima.jsonl"
_PROBE_SUMMARY = r"published-maxima: n=\d+ fresh_max=\S+ graded_max=\S+ alarm=(green|red)"


def test_the_published_maxima_cadence_def_and_skill_say_what_the_recorder_does():
    """#3456 clauses 1-4: the def's checks and the skill's steps, against the shipped code.

    Deliberately unmarked, exactly like `test_no_active_skill_or_task_names_a_path_absent_from_the_checkout`
    and the phantom-tool guard above — this file already reads the live vault, and the automod
    gate deselects `live_vault` (`scripts/automod/gate.py:641`), so a marked node would pin
    nothing the ladder can see. That is what round SM_20261101_132930's FIRST review spent: it
    refused clauses 2, 3 and 4 as "verified by read, not by a test", naming the two vault-reading
    nodes here as `@live_vault`-deselected and finding no gate-run node at all.

    The seam is real: the recorder has been in the tree since `621192c4` (carried by `bc171709`)
    with no caller, so nothing between the shipped script and the daily row is code — it is this
    skill read by a worker on `agent-worker`. Hence every claim is derived from the script rather
    than typed twice: a `--record` flag added later, or an append moved below the alarm, fails
    here instead of silently in the schedule.

    The file is `106-…`, not the `104-…` the item names: `104-artcraft-repo-sync.md` and
    `104-scheduled-ceiling-flip-gate-daily-record.md` both declare `id: 104` and 105 is taken, and
    `_find_task_file` (`app/autonomy.py:166-173`) resolves an id by the FIRST glob hit whose name
    starts `f"{task_id}-"`. The uniqueness assertion below is the machine-readable half of that:
    exactly one file may carry the id this cadence dispatches on.
    """
    import yaml  # module-scope would widen this file's import surface for one reader

    task, skill = VAULT / "autonomy" / _PROBE_TASK, VAULT / "skills" / _PROBE_SKILL / "SKILL.md"
    assert task.is_file(), f"no def at {task}: the daily cadence does not exist to dispatch"
    assert skill.is_file(), f"no skill at {skill}: the worker would be told nothing about the call"
    assert len(list((VAULT / "autonomy").glob("106-*.md"))) == 1, (
        "more than one task file carries id 106, and `_find_task_file` answers an id from the "
        "first glob hit — a second file makes every id-keyed route ambiguous")

    fm = yaml.safe_load(task.read_text(encoding="utf-8").split("---\n")[1])
    assert fm.get("frequency") == "daily", f"the def is {fm.get('frequency')!r}, not daily"
    assert fm.get("agent_id") == "worker", f"the def runs on {fm.get('agent_id')!r}, not worker"
    assert fm.get("status") == "up_next", (
        f"the def is {fm.get('status')!r}: dispatch reads only `up_next` "
        "(`app/autonomy.py:2559-2562`), so anything else is a cadence that never runs — and "
        "this move is the first arm #724's create-rail forbids, permitted here by #3464's "
        "`first_arm_allowed` and landed as its own commit")
    assert fm.get("skill_name") == _PROBE_SKILL, (
        f"the def points at skill {fm.get('skill_name')!r}, not the one this node grades")

    checks = fm["acceptance"]["objective_checks"]
    by_type: dict[str, list[str]] = {}
    for c in checks:
        by_type.setdefault(c["type"], []).append(str(c.get("value")))
    assert _PROBE_SUMMARY in by_type.get("regex", []), (
        f"no regex check pins the one summary line; graded regex values are "
        f"{by_type.get('regex')}. The shape is derived, not preferred: the two maxima are "
        "`round(x, 1)` floats printed bare (`1035.3`), so `\\d+` would refuse the real line")
    assert "Bash" in by_type.get("tool_called", []), "Bash is not a required tool"
    assert {"Edit", "Write"} <= set(by_type.get("tool_not_called", [])), (
        f"a report-only cadence is not forbidden from editing: {by_type.get('tool_not_called')}")

    src = (ROOT / _PROBE_SCRIPT).read_text(encoding="utf-8")
    assert "add_argument" not in src, (
        "the recorder gained an argparse option, so 'step 1 is ONE unmodified call' is no "
        "longer the whole contract and this node is the place that has to be re-read")
    assert "--record" not in src, (
        "the recorder now takes --record; the skill says there is no such flag, and a worker "
        "that trusts a stale skill would report the row as unwritten when it landed")
    assert "--state-dir" in src, (
        "the recorder no longer accepts --state-dir, so the skill's prohibition names a flag "
        "that cannot be passed — a worker's 4-call budget spent on a hazard that is gone")
    assert src.index("append_journal_row(root, row)") < src.index("problems = evaluate("), (
        "the append moved below the alarm, and with it the ruling the skill states: a non-zero "
        "exit would stop meaning 'row landed, alarm=red' and start meaning a broken run")
    assert src.index("journal: appended 1 row to") < src.index("problems = evaluate("), (
        "the receipt line is no longer printed before the alarm is evaluated, so exit 1 beside "
        "it no longer proves a landed row")

    body = skill.read_text(encoding="utf-8")
    fences = re.findall(r"```[a-z]*\n(.*?)```", body, re.S)
    probe_cmds = [ln.strip() for blk in fences for ln in blk.splitlines()
                  if f"{_PROBE_SCRIPT}" in ln]
    assert probe_cmds == [_PROBE_CMD], (
        f"the skill shows {probe_cmds!r}; clause 2 is ONE command with nothing added — "
        "a second form, or any flag on this one, is how the read moves off the live ledger")
    # Scoped to the Do steps, not the whole file: `alarm=green` in literal form lives
    # ONLY in the front-matter `description` (the steps compose `alarm=<green|red>`), so a
    # token loop over `body` would stay green while the green half vanished from every
    # instruction the worker actually reads — review advisory on `body` at attempt 2.
    steps = body.split("---\n", 2)[-1]
    for token in ("no `--record` flag", "always appends exactly one row",
                  "journal: appended 1 row", "alarm=red", "alarm=<green|red>",
                  "LLOYD_AUTOMOD_STATE", "era-D paired_check", "exactly one summary line",
                  "--state-dir"):
        assert token in steps, (
            f"the skill's STEPS no longer say {token!r}, which clauses 2-4 depend on — a "
            "claim carried only by the YAML `description` is metadata the worker never reads")
    assert any("wc -l" in blk and "tail -1" in blk and "_pipeline/automod/published-maxima" in blk
               or "wc -l" in blk and "tail -1" in blk and _PROBE_JOURNAL.split("/")[-1] in blk
               for blk in fences), (
        "no fenced step verifies the journal with `wc -l` plus `tail -1` on "
        f"{_PROBE_JOURNAL}, which is clause 4's whole point: the exit code cannot tell a "
        "landed red row from a run that died before the append")


# ── #5071 — a fence may claim the SKILL's own root without saying ~/lloyd ──────
#
# `_command_block_roots` admitted a fenced block only when the literal `~/lloyd`
# appeared inside it. A skill telling a run `python scripts/thumbnail.py
# presentation.pptx` never writes that, because the tree it names is its own
# folder — so every such fence was invisible to the path fence, including two dead
# cites in one skill body (#4991) and 16 fenced blocks across the corpus. These
# nodes are the widening's boundary and its teeth: the door (clause 1), the recall
# it buys (clause 2), the two exclusions that keep it a rule instead of a sweep
# (clauses 3 and 4), and the corpus verdict it must not move (clause 5).

#: One ```bash``` fence holding `cmd`, optionally with the marker on its own line.
#: The marker is bare — `cd ~/lloyd`, no trailing slash — so `_LLOYD_PATH` claims
#: nothing and any row the body yields came from the command-block arm alone.
def _fenced(cmd: str, *, marker: bool = False) -> str:
    head = "cd ~/lloyd\n" if marker else ""
    return f"## Step\n\n```bash\n{head}{cmd}\n```\n"


#: The fence at `skills/powerpoint/SKILL.md:43-52` in the revision BEFORE
#: `ad2e55cfd` (`git -C ~/obsidian show ad2e55cfd^:skills/powerpoint/SKILL.md`),
#: transcribed rather than shelled out for. #4991's own vault round deleted both
#: cites from the live file, so history holds the only copy of this shape — and a
#: test that asks git for a pre-image goes quietly red the day that pre-image is
#: rewritten or pruned, taking the recall with it for a reason nothing reports.
_PP_READING_FENCE = """## Reading Content

```bash
# Text extraction
python -m markitdown presentation.pptx

# Visual overview
python scripts/thumbnail.py presentation.pptx

# Raw XML
python scripts/office/unpack.py presentation.pptx unpacked/
```
"""

#: `skills/powerpoint/qa.md:64-67` of that same pre-image, transcribed. This is the
#: fence under the one cite the old scanner DID see: `scripts/office/soffice.py`
#: reached a row only because prose backticked it at `SKILL.md:110`, which is why
#: #4991 read as half-caught rather than wholly unseen.
_QA_CONVERT_FENCE = """## Converting to Images

Convert presentations to individual slide images for visual inspection:

```bash
python scripts/office/soffice.py --headless --convert-to pdf output.pptx
pdftoppm -jpeg -r 150 output.pdf slide
```
"""


@pytest.mark.parametrize("cmd, operand, admitted", [
    pytest.param("python scripts/thumbnail.py deck.pptx", "scripts/thumbnail.py", True,
                 id="skill_local_at_token_start"),
    pytest.param("`.venvs/lloyd/bin/python scripts/x.py`", "scripts/x.py", True,
                 id="skill_local_after_a_backtick"),
    pytest.param('python "scripts/x.py" --once', "scripts/x.py", True,
                 id="skill_local_after_a_quote"),
    pytest.param("pytest tests/test_auth.py -q", "tests/test_auth.py", False,
                 id="tests_operand_only"),
    pytest.param("python app/memory.py --rebuild", "app/memory.py", False,
                 id="app_operand_only"),
    pytest.param("python eval/grade.py --all", "eval/grade.py", False,
                 id="eval_operand_only"),
])
def test_a_fence_is_admitted_by_a_skill_local_operand_and_by_no_other(cmd, operand, admitted):
    """Clause 1: the marker's job was to make a block's root unambiguous, and a
    `scripts/…` operand already does that (the skill's own folder, per
    `SKILL_LOCAL_PREFIXES`) while an `app/`, `tests/` or `eval/` operand never can.

    Every shape is read twice — without the marker and with it. A node that checked
    only the unmarked half would also go green if the arm stopped reading fences at
    all, so the marked half is the denominator: with the marker every operand
    yields its row, which is the marker doing precisely what it always did.
    """
    body = _fenced(cmd)
    blocks = _command_blocks(body)
    assert (len(blocks) == 1) is admitted, (
        f"a marker-free fence {'must' if admitted else 'must not'} be admitted for "
        f"{cmd!r}; got {blocks!r}")
    expect = {operand} if admitted else set()
    rows = {rel for _tree, rel in _named_paths(body, None)}
    assert rows == expect, (
        f"a marker-free fence over {cmd!r} named {sorted(rows)}, expected "
        f"{sorted(expect) or 'nothing'}")
    marked = {rel for _tree, rel in _named_paths(_fenced(cmd, marker=True), None)}
    assert operand in marked, (
        f"the same command carrying the ~/lloyd marker no longer yields its own "
        f"operand {operand}: {sorted(marked)}")


def test_the_two_powerpoint_fences_that_were_invisible_are_read_now():
    """Clause 2: the recall #4991 could not get, measured on the body that cost it.

    `_command_blocks` returned ZERO blocks for that `SKILL.md` pre-image — it holds
    one fence and not one `~/lloyd` anywhere — so `scripts/thumbnail.py` and
    `scripts/office/unpack.py` were never extracted and no sweep could see that
    both were dead. The harvest is asserted as an equality, not a membership:
    `python -m markitdown` names no path, so two rows is the whole of it, and a node
    that only asserted `in` would pass on a scanner reading the fence badly.
    """
    blocks = _command_blocks(_PP_READING_FENCE)
    assert len(blocks) == 1, (
        f"the reading fence is one marker-free fence, so it should be exactly one "
        f"admitted block; got {len(blocks)}")
    named = {rel for _tree, rel in _named_paths(_PP_READING_FENCE, None)}
    assert named == {"scripts/thumbnail.py", "scripts/office/unpack.py"}, (
        f"the fence that hid both dead cites yields {sorted(named)}")

    qa = {rel for _tree, rel in _named_paths(_QA_CONVERT_FENCE, None)}
    assert qa == {"scripts/office/soffice.py"}, (
        f"the qa.md fence (:64-67) should name exactly the soffice wrapper — "
        f"`pdftoppm` names no .py operand — got {sorted(qa)}")


def test_an_operand_that_is_only_a_path_component_neither_admits_a_block_nor_is_a_row():
    """Clause 3: the widening's edge, pinned from both directions.

    (a) `$HOME/skills/x/scripts/gone.py` in a marker-free fence names no operand at
    token start, so it admits nothing and rows nothing — an empty-set equality,
    because on this half there is no row that ought to survive.
    (b) the same shape inside a fence that DOES say `~/lloyd`. The anchored
    `_LLOYD_PATH` arm still has a true thing to report there (`skills/x/scripts/gone.py`
    is the path the doc cited), and it is asserted present so this node cannot pass
    by the scanner seeing nothing. What must NOT appear is `scripts/gone.py`: the
    old extractor's prefix class allowed a preceding `/`, so it cut that operand out
    of the middle of a longer path and filed a row accusing the skill folder of a
    script it never named. 13 marker-free fences in 11 live docs sit in that shape
    today and not one of them names a token-start operand, so the anchor is what
    keeps all 13 out: one of them (`skills/jupyter-live-kernel/SKILL.md`, whose
    script lives in `~/.local/share`, in neither tree) would otherwise file a row
    that resolves nowhere.
    (c) the teaching block clause 3 names: `pytest tests/test_auth.py -q` with no
    marker is a generic instruction, not a claim about this checkout.
    """
    home = _fenced("python $HOME/skills/x/scripts/gone.py")
    assert _command_blocks(home) == [], (
        "an operand reached only through a `/` admitted its fence")
    assert _named_paths(home, None) == set(), (
        f"a $HOME-rooted path component became a row: {sorted(_named_paths(home, None))}")

    inside = _fenced("cp skills/x/scripts/gone.py /home/u/lloyd/skills/x/scripts/gone.py",
                     marker=True)
    rows = _named_paths(inside, None)
    assert ("repo", "scripts/gone.py") not in rows, (
        f"the skill-local arm cut an operand out of the middle of a path: {sorted(rows)}")
    assert rows == {("repo", "skills/x/scripts/gone.py")}, (
        f"the anchored arm lost its own row for that path, so the exclusion above is "
        f"passing on a scan that reads nothing: {sorted(rows)}")

    teaching = _fenced("pytest tests/test_auth.py -q")
    assert _command_blocks(teaching) == [], (
        "a fenced teaching block with no root marker was read as a claim")
    assert _named_paths(teaching, None) == set(), (
        f"a fenced `pytest tests/test_auth.py` produced rows: {sorted(_named_paths(teaching, None))}")


def test_the_indented_arm_still_needs_no_marker_and_every_row_keeps_its_block():
    """Clause 4: the indented arm does not move, and the two arms do not blur.

    Three bodies rather than one, so provenance is measured and not assumed from a
    union: the indented block ALONE, whose checkout-rooted operand it must still
    yield with no marker anywhere in the body (that arm has never needed one — the
    four phantom nights of #85 were indented, which is why a fence-only scanner
    passed them); the marked fence ALONE; and the two TOGETHER, whose rows are the
    union of the other two and each of which still sits inside a block this scan
    returned. A row migrating between blocks, or an indented block quietly losing
    its `tests/` operand to the new marker rule, breaks one of these four.
    """
    indented = ("Prose.\n\n"
                "    cd /tmp/work\n"
                "    python scripts/indented_only.py\n"
                "    pytest tests/indented_repo.py\n"
                "\n"
                "More prose.\n")
    fence = _fenced("python scripts/fenced_here.py", marker=True)

    rows_indented = {rel for _tree, rel in _named_paths(indented, None)}
    assert rows_indented == {"scripts/indented_only.py", "tests/indented_repo.py"}, (
        f"the indented arm needs no marker and never did; it now yields "
        f"{sorted(rows_indented)}")
    rows_fence = {rel for _tree, rel in _named_paths(fence, None)}
    assert rows_fence == {"scripts/fenced_here.py"}, (
        f"a marked fence is read for both arms as it always was; it now yields "
        f"{sorted(rows_fence)}")

    blocks = _command_blocks(indented + "\n" + fence)
    assert len(blocks) == 2, (
        f"an indented block and a marked fence are two command blocks, not "
        f"{len(blocks)}: {[b[:40] for b in blocks]}")
    rows_both = {rel for _tree, rel in _named_paths(indented + "\n" + fence, None)}
    assert rows_both == rows_indented | rows_fence, (
        f"read together the two blocks yield {sorted(rows_both)}, not the rows each "
        f"yields alone ({sorted(rows_indented | rows_fence)})")
    for rel in rows_both:
        assert any(rel in block for block in blocks), (
            f"{rel} was read, but no block this scan returned contains it — the row "
            f"did not come from the block that names it")


def test_the_widened_fence_reads_no_phantom_in_the_live_corpus():
    """Clause 5: the widening is verdict-neutral on the corpus it just learned to
    read, and it bought that without a new ledger row.

    The population is every `scripts/…` operand sitting in a marker-free fence
    across `_doc_files()` — exactly the rows this widening made possible, none of
    which existed for the scanner before it. Measured at this round's base
    (`04b285713`, 2026-12-10): 414 docs; the marker-free arm reaches 15 distinct
    operands across 34 (doc, fence) places, and 14 of those 15 already reached the
    verdict by another route, so exactly 7 `doc::operand` rows are net-new — all 7
    resolve on disk, and `_unresolved()` is 23 rows before the change and 23 after
    with nothing added and nothing dropped. Those are one day's numbers and the corpus
    moves, so what is pinned here is the rule and not the count: an operand only
    this arm makes visible must not be an unresolved row.

    The question goes through `_unresolved()`, not a private existence probe, so the
    widening inherits every exemption the real verdict carries — declared outputs,
    dotted module references, the tree's ignore rules, a file that landed after this
    worktree's base. The same path is then red in the deliberately-unmarked
    `test_no_active_skill_or_task_names_a_path_absent_from_the_checkout`: that is the
    guard working, not two nodes disagreeing. And this node keeps no mark either.
    `pytest.ini` declares `live_vault`, which the gate deselects, so marking either
    node would have moved it out of every round's run; the only marker this diff adds
    is `parametrize`, on clause 1's node, which multiplies cases and excuses none.
    The second assertion is the other edge: a row this widening caused was available
    to park in `PATH_KNOWN_UNFIXED` instead of fixing, and #2422 is what such a ledger
    becomes once nobody can re-derive why a row is excused.
    """
    candidates: set[str] = set()
    docs = 0
    for label, path in _doc_files():
        docs += 1
        body = path.read_text(encoding="utf-8", errors="replace")
        for block in _FENCE_BLOCK.findall(body):
            if "~/lloyd" in block:
                continue
            for rel in _SKILL_LOCAL_IN_COMMAND.findall(block):
                candidates.add(f"{label}::{rel}")
    assert candidates, (
        f"no marker-free fence in {docs} docs names a skill-local script, so this node "
        f"is vacuous: either the arm stopped matching — run `_command_block_roots` over "
        f"`skills/arxiv/SKILL.md`, whose search script sits in exactly such a fence — "
        f"or the corpus has stopped writing them, and this node retires with it")

    def as_candidate(row: str) -> str:
        return f"{row.split('::', 1)[0]}::{_row_parts(row)[1]}"

    hits = sorted(r for r in _unresolved() if as_candidate(r) in candidates)
    assert not hits, (
        f"the widened fence reads a script that is not on disk: {hits}. Either the "
        f"cite is dead and belongs in the skill that wrote it, or the arm is naming a "
        f"path the doc did not mean — and neither is answered by the ledger below")
    parked = sorted(r for r in PATH_KNOWN_UNFIXED if as_candidate(r) in candidates)
    assert not parked, (
        f"an operand this widening newly reads is being carried as known-unfixed "
        f"instead of fixed: {parked}")
