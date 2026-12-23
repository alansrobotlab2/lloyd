"""Landing a change to the Obsidian vault through the self-modification loop.

The vault (`~/obsidian`) is not code and cannot be handled like it. It is a
separate git repo and a *live* tree that Lloyd, the nightly jobs and Alan all
write into at once — 65 files were dirty the day this was written — and
nothing reads it from a worktree: `prompt_builder` reads SOUL.md and the
skills straight from the live tree, `autonomy` reads its tasks the same way.
So there is no candidate to gate in isolation; an edit is live the moment it
is saved.

What the loop can still guarantee is the shape of its promise — nothing
lands unverified, and what lands is one commit that can be reverted alone.
The vault route is therefore validate → commit only these paths → revert on
failure:

  1. **Scope.** `.obsidian/**` (the app's own config), `.git/**` and
     `.trash/**` are denied; everything else is writable. Paths that feed a
     prompt or the scheduler — `skills/**`, `lloyd/**`, `autonomy/**` — are
     *validated*: the loaders below actually run against them.
  2. **Front matter.** Every changed `.md` that opens with `---` must parse
     to a mapping. A task file whose YAML broke is a task the scheduler
     silently drops; a skill whose front matter broke is a skill nobody can
     find.
  3. **Loaders**, for validated paths only and only for what changed: the
     system prompt must still build (SOUL.md, memories, the skills index),
     each touched skill directory must be undamaged by `agent_mcp.skills`'s own
     verdict — a skill the loader abstains on because its front matter
     quarantined it is retired, not broken, and a path under a dot-directory is
     not a skill slug at all (#777) — and each
     touched task must still parse through `autonomy`. Scoped to the diff on
     purpose — a pre-existing broken file elsewhere in the vault must not
     block every round, the same delta principle as pyflakes and tsc in the
     code gate.
     A rewritten `skills/<slug>/SKILL.md` is also scored for activation
     against the labelled corpus (#711) — recorded on every landing, and a
     refusal on the skills that corpus covers since #2148 turned
     `SKILL_ACTIVATION_ENFORCE` on.
  4. **A failure reverts the round's paths** — tracked ones back to HEAD, less
     an autonomy run stamp a newer writer left there (#2437), new ones deleted.
     The vault is live, so "nothing lands" has to mean "nothing stays".
  5. **Success commits exactly these paths**, on `main` (the branch guard
     mirrors `scripts/util/vault-commit.sh`, which every nightly writer
     uses), and records a `vault_land` ledger event with the sha.
     `revert(sha)` is the rollback, and it is a plain `git revert`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from scripts.automod import spec, state as S, vault_guards as VG

LLOYD_HOME = Path(__file__).resolve().parent.parent.parent
VAULT = Path(os.environ.get("LLOYD_VAULT_ROOT") or os.environ.get("LLOYD_VAULT") or (Path.home() / "obsidian"))  # noqa: E501  (#3403: both override names in `vault_root()`'s precedence; the agreement AND the precedence across all three readers are pinned by tests/test_no_runtime_paths_in_code.py::test_the_vault_readers_agree_under_both_names — this line stays one line because a note cites vault_round.py:237 by number)
PYTHON = Path(sys.executable)

DENIED_GLOBS: tuple[str, ...] = (".obsidian/**", ".git/**", ".trash/**")
VALIDATED_GLOBS: tuple[str, ...] = ("skills/**", "lloyd/**", "autonomy/**")


class VaultRoundError(RuntimeError):
    pass


def classify(path: str) -> str:
    norm = spec.normalize(path)
    if norm is None or spec._match(norm, DENIED_GLOBS):
        return "denied"
    if spec._match(norm, VALIDATED_GLOBS):
        return "validated"
    return "allowed"


def check_scope(paths: list[str]) -> tuple[bool, str, dict[str, list[str]]]:
    buckets: dict[str, list[str]] = {"denied": [], "validated": [], "allowed": []}
    for p in paths:
        buckets[classify(p)].append(p)
    if buckets["denied"]:
        return False, f"denied vault paths: {sorted(buckets['denied'])}", buckets
    return True, "in scope", buckets


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(VAULT), *args],
                          capture_output=True, text=True, check=False)


def frontmatter_error(path: Path) -> str | None:
    """None if the file has no front matter or it parses to a mapping."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return f"unreadable: {exc}"
    if not text.startswith("---"):
        return None
    lines = text.splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return "front matter never closes"
    try:
        fm = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as exc:
        return f"front matter is not valid YAML: {str(exc).splitlines()[0]}"
    if not isinstance(fm, dict):
        return "front matter is not a mapping"
    return None


def knowledge_type_error(path: Path) -> str | None:
    """A `knowledge/` file whose front-matter `type` may not land, else None.

    The other writer-side half of #872. `vault_write` normalises a retired
    spelling and refuses an invented one, but a note written with the generic
    file tools reaches the tree through HERE, not through that tool — and #780
    was exactly a knowledge file whose invented `type` was noticed only when a
    promotion gate went red seven hours later. Front matter that merely *parses*
    (``frontmatter_error`` above) was never a check on the vocabulary.

    Unlike `vault_write` this refuses a retired alias rather than rewriting it:
    the lander commits files byte-for-byte, and quietly editing an author's front
    matter to make a change land is worse than one line naming the value to
    write. An absent or empty `type` is left alone — that is #478's sweep, not a
    vocabulary error.
    """
    try:
        from scripts.vault import okf_taxonomy
    except Exception as exc:  # noqa: BLE001
        # A check that cannot read its vocabulary must not report "clean" — the
        # reason vault_write fails closed too (lloyd/MEMORY.md: four instances).
        return f"cannot check the `type` vocabulary: okf_taxonomy is unimportable ({exc})"
    try:
        rejected = okf_taxonomy.rejected_document_type(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return f"unreadable: {exc}"
    if rejected is None:
        return None
    return f"{okf_taxonomy.KnowledgeTypeError(rejected)}"


_LOADER_SCRIPT = r"""
import json, sys
from pathlib import Path
paths = json.loads(sys.argv[1]); vault = Path(sys.argv[2]); errs = []
if any(p.startswith(("lloyd/", "skills/")) for p in paths):
    from app.prompt_builder import build_system_prompt
    prompt = build_system_prompt()
    if not isinstance(prompt, str) or len(prompt) < 500:
        errs.append("system prompt failed to build or came back empty")
# A path is a skill's own file only if its FIRST segment under `skills/` is the
# slug. `skills/.archived/ingest/SKILL.md` has two, and `p.split("/")[1]` there
# yields `.archived` — a slug for a tree `agent_mcp/skills.py:90` told discovery
# to ignore (the dot-prefix is exactly what makes the archive an archive). The
# loader was then asked to load that invented slug, abstained, and the rename
# into the archive could never land, taking the rest of the batch down with it
# (#777). Taking segment [1] and dropping dot-segments says the same thing the
# discovery walk already says.
skills = sorted({p.split("/")[1] for p in paths
                 if p.startswith("skills/") and p.count("/") >= 2
                 and not p.split("/")[1].startswith(".")})
# The one shape a source path may name without existing: a rename INTO an
# excluded tree. `skills/.archived/foo/SKILL.md` exists and
# `skills/foo/SKILL.md` is gone, so the skill was retired, and the loader must
# not be asked whether the empty source directory loads — that is the same
# verdict-as-damage again, and it is why the retirement had to be done by hand
# (vault `60776c12`). Stated as its own verdict rather than as an absence, so
# `skills/bar/` with no SKILL.md and no destination stays the error it is.
moved = {p.split("/")[-2] for p in paths
         if p.startswith("skills/") and p.endswith("/SKILL.md") and p.count("/") >= 3
         and any(seg.startswith(".") for seg in p.split("/")[1:-2])
         and (vault / p).is_file()}
if skills:
    # NOT `_load_skill(...) is None`: that sentinel also means "deliberately
    # quarantined by front-matter `status`", so reading it as damage made
    # `automod_vault_land` unable to retire a skill by either of the two ways the
    # skills lifecycle retires one — moving it, or setting `status: archived`
    # (#777, second half, proved in item #432's implement round). `skill_load_defect`
    # answers only "is this skill damaged"; a quarantine is not damage.
    from agent_mcp.skills import skill_load_defect
    for name in skills:
        d = vault / "skills" / name
        if not d.is_dir() or name in moved:
            continue
        defect = skill_load_defect(d)
        if defect:
            errs.append(f"skills/{name}: {defect}")
tasks = [p for p in paths if p.startswith("autonomy/") and p.endswith(".md")]
if tasks:
    from app.autonomy import _parse_task_file
    for p in tasks:
        f = vault / p
        if f.exists() and _parse_task_file(f) is None:
            errs.append(f"{p}: autonomy cannot parse it")
print(json.dumps(errs))
"""


def loader_errors(paths: list[str]) -> list[str]:
    """Run the real loaders in a fresh interpreter, scoped to `paths`.

    The child's `PYTHONPATH` is `LLOYD_HOME` and nothing else, because the whole
    claim of this check is that it ran the loaders *of the tree it was pointed
    at*. Passing no `env` inherits the caller's, and `app` is a regular package
    (it has an `__init__.py`): PEP 420 keeps scanning after a namespace portion
    and returns the first regular package it finds, so a caller whose
    `PYTHONPATH` names some other checkout beats the `LLOYD_HOME` copy sitting at
    `sys.path[0]` (cwd) and the verdict comes back for the wrong tree. The gate's
    `tests` rung does exactly that — `_child_env` sets `PYTHONPATH` to the round's
    worktree (`scripts/automod/gate.py`) — so every gate run judged a tree other
    than the one it was handed, and the two tests that aim this subprocess at a
    stub checkout by patching `LLOYD_HOME` alone (#1099's auto-restore refusal,
    the fresh-interpreter loader rung inside a rollback) read "the contract
    builds" and let a broken restore through (#1562). Pinned by
    `tests/test_automod_vault_round.py::test_the_loader_subprocess_judges_the_checkout_named_by_loyd_home`.
    """
    r = subprocess.run([str(PYTHON), "-c", _LOADER_SCRIPT, json.dumps(paths), str(VAULT)],
                       cwd=str(LLOYD_HOME), capture_output=True, text=True, timeout=180,
                       env={**os.environ, "PYTHONPATH": str(LLOYD_HOME)})
    if r.returncode != 0:
        return [f"loader crashed: {(r.stdout + r.stderr).strip()[-600:]}"]
    try:
        return list(json.loads(r.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError):
        return [f"loader produced no verdict: {(r.stdout + r.stderr).strip()[-300:]}"]


#: Every loaded prompt file this route can commit. `VALIDATED_GLOBS` already
#: classifies `lloyd/USER.md` as validated, so the round could write it; until #1010
#: this tuple did not name it, which meant a diff whose only change was
#: `lloyd/USER.md` — the largest of the three, the one #507 found at 95,302 B —
#: reached no prompt-surface check at all. Naming a file here is what makes the
#: scoping guard below run the check on it; the check itself is `prompt_surface`'s.
CONTRACT_PATHS = ("lloyd/SOUL.md", "lloyd/MEMORY.md", "lloyd/USER.md")


def contract_errors(paths: list[str]) -> list[str]:
    """Prompt-surface invariants, when the change touches the identity files.

    The loaders below already answer "does the prompt still build". They do
    not answer "is it still the shape #377 left it in", and that is the
    question a writer has to answer, because the reader cannot: the gate's
    `tests` rung judges a candidate commit and `SOUL.md` is not in it.

    Scoped to a diff that names one of the contract files, like every other
    check here — a pre-existing condition elsewhere in the vault must not
    block an unrelated round. The scope is by *name*, and all three files are
    then read: a round that rewrites MEMORY.md is also the round that can push
    the total past a ceiling by growing the file it did not touch, and a check
    that only looked at the touched file would be measuring a document nobody
    is about to load.
    """
    if not any(p in CONTRACT_PATHS for p in paths):
        return []
    try:
        from app import prompt_surface
    except ImportError as exc:  # pragma: no cover - repo is always importable
        return [f"prompt_surface unavailable, cannot check the contract: {exc}"]
    errs = prompt_surface.check_paths(
        VAULT / "lloyd" / "SOUL.md",
        VAULT / "lloyd" / "MEMORY.md",
        VAULT / "lloyd" / "USER.md",
    )
    return [f"prompt surface: {e}" for e in errs]


def reflection_archive_errors(paths: list[str]) -> list[str]:
    """#436: a touched skill must still archive a reflection report before it
    overwrites it.

    `skills/**` is the only tree this reads, and only the ones the round names —
    the same scoping `contract_errors` argues for. The loaders answer "does the
    skill still load"; a skill that instructs an in-place overwrite of
    `_pipeline/reflection/<name>-latest.md` with no prior dated copy loads
    perfectly and destroys a report nobody can recover, because `_pipeline/` is
    gitignored. That question has to be answered by the writer, which is this
    function: `tests/test_skill_reflection_archive.py` marks its live-vault
    assertions `live_vault` precisely because the gate's hard `tests` rung is the
    wrong place for an invariant about a tree no round under test controls, and
    an unmarked version of them would fail the next author for the previous
    writer's wording. Here the invariant runs on the path that actually lands.
    """
    skills = sorted({
        p for p in paths
        if p.startswith("skills/") and p.endswith("/SKILL.md") and (VAULT / p).exists()
    })
    if not skills:
        return []
    try:
        from scripts import reflection_archive
    except ImportError as exc:  # pragma: no cover - repo is always importable
        return [f"reflection_archive unavailable, cannot check report retention: {exc}"]
    errs: list[str] = []
    for p in skills:
        body = (VAULT / p).read_text(encoding="utf-8", errors="replace")
        for e in reflection_archive.skill_rule_violations(p.split("/")[1], body):
            errs.append(f"{p}: reflection report retention: {e}")
    return errs


def skill_timezone_errors(paths: list[str]) -> list[str]:
    """#1189: a touched skill template must not hand-type PST/PDT beside a
    displayed time.

    Same shape and same scoping as `reflection_archive_errors` directly above,
    for the same reason: skill prose is state no round under test controls, so
    the invariant that must *stop* a bad template belongs at the writer, and
    the live-vault scan in `tests/test_skill_timezone_literals.py` is the
    reporting copy. The rule itself is `scripts/skill_timezone.py` — one
    definition, shared by this call site and that test. The class this refuses
    (a season's zone abbreviation typed into a template that the clock would
    print differently for half the year) recurred five times (#601, #1079,
    #1080, #1081, #1112) precisely because nothing on the landing path could
    fail when a template re-typed one.
    """
    skills = sorted({
        p for p in paths
        if p.startswith("skills/") and p.endswith("/SKILL.md") and (VAULT / p).exists()
    })
    if not skills:
        return []
    try:
        from scripts import skill_timezone
    except ImportError as exc:  # pragma: no cover - repo is always importable
        return [f"skill_timezone unavailable, cannot check clock literals: {exc}"]
    errs: list[str] = []
    for p in skills:
        body = (VAULT / p).read_text(encoding="utf-8", errors="replace")
        for e in skill_timezone.template_clock_violations(p.split("/")[1], body):
            errs.append(f"{p}: skill clock literal: {e}")
    return errs


def uptake_citability_errors(paths: list[str]) -> list[str]:
    """#1850: a touched skill that reads the uptake verdict must still state it.

    Third instance of the shape `reflection_archive_errors` and
    `skill_timezone_errors` argue for: skill prose is state no round under test
    controls, so the invariant that must *stop* a bad edit belongs on the landing
    path and the `live_vault` scan in `tests/test_uptake.py` is the reporting
    copy. What this one refuses is a rewrite of
    `nightly-reflection-knowledge-write` §2a that drops one citability rule while
    leaving the sentence that names the key: the nightly then archives
    loaded-memory entries on a table `stamp_engine` marked `measured: false`, the
    exact failure #1850 (and #1310 behind it) exists to close, and no code-side
    test can see it — the table's bytes stay correct, only the reader's
    instruction went. That is why clause 5 of #1850 is pinned here and not only
    in prose: the gate excludes `live_vault` nodes, so a vault sentence with no
    writer-side check is a sentence with no enforcement.

    The rule itself is `scripts/uptake_citability.py` — one definition, shared by
    this call site and that scan. Obligations are discovered from the candidate's
    own bytes, so a skill that never names the reroute key is never asked, and a
    requirement met in a #624 spill sibling counts. Measured on 2026-10-04 over
    the live vault: exactly 1 of its 202 `SKILL.md` files names `engine_rerouted`
    (`nightly-reflection-knowledge-write`), and it satisfies the rule — so this
    refuses nothing that lands today.
    """
    skills = sorted({
        p for p in paths
        if p.startswith("skills/") and p.endswith("/SKILL.md") and (VAULT / p).exists()
    })
    if not skills:
        return []
    try:
        from scripts import uptake_citability
    except ImportError as exc:  # pragma: no cover - repo is always importable
        return [f"uptake_citability unavailable, cannot check citability prose: {exc}"]
    errs: list[str] = []
    for p in skills:
        slug = p.split("/")[1]
        body = (VAULT / p).read_text(encoding="utf-8", errors="replace")
        detail = uptake_citability.detail_text(VAULT / "skills" / slug)
        for e in uptake_citability.skill_rule_violations(slug, body, detail=detail):
            errs.append(f"{p}: uptake citability rule: {e}")
    return errs


# Enforcing since #2148 (ruled 2026-10-04). What #711's human clause asked for
# before a flip — real consolidation runs showing what this would have refused —
# is the ledger's own `skill_gate` block: 137 rows from 2026-09-25T01:22:44Z to
# 2026-10-03T23:26:57Z, 0 of them would-refusals, committed as witness bytes at
# vault bb3ed6f0. Nine days of landings, nothing it would have blocked.
# Enforcement still reaches only what the corpus can measure — the eight slugs
# carrying a `recall_floor` in `eval/skill_activation_cases.yaml` (eight, as of
# #2812 on 2026-10-16; `test_the_activation_comment_names_the_live_slug_count`
# re-reads that YAML and refuses this sentence if the count drifts). An uncovered
# skill, an unchanged body, an improved body and a gate that cannot run land too.
SKILL_ACTIVATION_ENFORCE = True


def skill_activation_findings(paths: list[str]) -> list[dict]:
    """#711: one row per touched `skills/<slug>/SKILL.md` — does the rewrite
    trigger falsely more often, or push recall under the skill's floor?

    The third per-skill check on the landing path after the two above. Its rule
    (`scripts/skill_activation.py`) compares the text on disk against the vault's
    HEAD through the production matcher over the labelled corpus, and a skill
    without an entry in `eval/skill_activation_cases.yaml` has nothing to
    compare, so it is never blockable however the flag is set — enforcement is
    bounded by the corpus. Since #5015 the list also carries `kind:
    cross_inventory` rows: a skill this diff did NOT touch whose injection slot
    one of its slugs took, judged at `_cross_inventory_rows` at the foot. Only a
    gate row refuses unless `SKILL_ACTIVATION_CROSS_ENFORCE` is on. Never raises.
    """
    slugs = sorted({p.split("/")[1] for p in paths
                    if p.startswith("skills/") and p.endswith("/SKILL.md")
                    and p.count("/") == 2})
    if not slugs:
        return []
    try:
        from scripts import skill_activation
    except ImportError as exc:  # pragma: no cover - repo is always importable
        return [{"skill": s, "has_eval": False, "would_refuse": False,
                 "reason": f"skill_activation unavailable: {exc}"} for s in slugs]
    rows, cand, head = [], {}, {}
    for slug in slugs:
        rel = f"skills/{slug}/SKILL.md"
        f = VAULT / rel
        cand[slug] = f.read_text(encoding="utf-8", errors="replace") if f.exists() else None
        shown = _git("show", f"HEAD:{rel}")
        head[slug] = shown.stdout if shown.returncode == 0 else None
        rows.append(skill_activation.gate(slug, cand[slug], head[slug]))
    return rows + _cross_inventory_rows(slugs, cand, head)


# #1985 shipped this log-only; #2158 ruled it enforcing on 2026-10-04, on what
# the log caught: two real over-cap landings while the row only recorded — a
# 103-line body on 2026-10-03T08:48:22Z (commit 98823179, `would_refuse: true`,
# landed anyway; hand-fixed by 9b7b8986) and #1534 at 116 lines whose only red
# node was a `live_vault` check the gate deselects. The scope stops at the sample
# because library-wide enforcement was ruled NO, dated: #2334 on 2026-10-08, the
# gain unmeasurable on the traffic a library-wide refusal would prevent (#2272
# measured the run that would have had to pay for it at 0 USD, 93% cache read, no
# compaction event). What that ruling left the 100 in `skill_lint.MAX_BODY_LINES`
# as is the `SPILL_SAMPLE` spill target, not a ceiling on the library, and
# widening enforcement past the sampled five is a new ruled item's decision rather
# than an edit to a constant. The doc that records the scope (#2158) and the ruling
# on the library (#2334) is the repo-root architecture/skills.md — the file
# tests/test_vault_round_skill_gate.py opens as `ROOT / "architecture" / "skills.md"`
# — NOT the vault's ~/obsidian/architecture/skills.md, which answers to the same
# bare name and has no SIZE section, no spill paragraph and no `MAX_BODY_LINES` in it
# at all. Citing the bare name is what #1985 and #2148 did, at line numbers (":411",
# ":441") that exist only in the repo copy; follow the name from the vault and you
# land on a page that cannot answer the question this comment is pointing at.
#
# The 100-line cap is enforced on vault landings that touch the sampled five.  # MAX_BODY_LINES=100
SKILL_BODY_ENFORCE = True


def skill_body_findings(paths: list[str]) -> list[dict]:
    """#1985: one row per touched spill-sampled `skills/<slug>/SKILL.md` whose
    body is past `skill_lint.MAX_BODY_LINES`.

    The ceiling's only failing check was a `live_vault` node the gate
    deselects, so a landing could push a spilled skill back over it and nothing
    on the landing path could say so. Scoped to `skill_lint.SPILL_SAMPLE` on
    purpose, and the scope is ruled rather than guessed: library-wide
    enforcement was ruled NO (#2334, 2026-10-08), and the live over-cap count
    that a library-wide rule would have to be measured against is
    `skill_lint.render_size`'s to print on every sweep, not a figure to copy
    into a docstring. A touched skill outside the sample yields no row —
    enforcement reaches the sampled five only. Body = the text after front
    matter, the same rule as `skill_lint.skill_size`.

    The ceiling measures the candidate's resulting state, never its delta: a
    landing that SHRINKS a sampled skill — 120 lines cut to 101 — is refused,
    because after the cut the file still sits past `MAX_BODY_LINES`, while one
    that lands at <= 100 lines is allowed however much it grew. Nothing here
    compares against HEAD.

    Each row carries `largest_block` (heading + line count, from
    `skill_lint.skill_size`, whose `_largest_block` names it the first spill
    candidate) and says so in `reason`, so a refusal tells the writer which
    section to move into a sibling file. `land()` records every row — on the
    passing landing and on the refusal alike; `validate()` refuses on a
    would-refuse row since #2158 flipped `SKILL_BODY_ENFORCE` on. Never raises.
    """
    slugs = sorted({p.split("/")[1] for p in paths
                    if p.startswith("skills/") and p.endswith("/SKILL.md")
                    and p.count("/") == 2})
    if not slugs:
        return []
    try:
        from scripts import skill_lint
    except Exception:  # noqa: BLE001 — an advisory check never blocks a landing
        return []
    rows = []
    for slug in slugs:
        if slug not in skill_lint.SPILL_SAMPLE:
            continue
        f = VAULT / "skills" / slug / "SKILL.md"
        try:
            content = f.read_text(encoding="utf-8", errors="replace")
            size = skill_lint.skill_size(slug, f, content, skill_lint.parse_frontmatter(content)[1])
        except Exception:  # noqa: BLE001 — missing (a deletion) or unreadable: nothing to measure
            continue
        if size["over_cap"]:
            block = size["largest_block"]
            rows.append({"skill": slug, "body_lines": size["body_lines"],
                         "max_body_lines": skill_lint.MAX_BODY_LINES, "would_refuse": True,
                         "largest_block": block,
                         "reason": f"body is {size['body_lines']} lines, past the "
                                   f"{skill_lint.MAX_BODY_LINES}-line ceiling for a "
                                   f"spill-sampled skill; clear it by spilling the "
                                   f"largest block ({block['lines']} lines: "
                                   f"{block['heading']!r}) into a sibling file and "
                                   f"naming it in the body's index"})
    return rows


def _front_matter_map(text: str) -> dict | None:
    """The front matter of `text` as a mapping, or None (never raises).

    One definition, in `app.harness.policy`, shared with the `vault_write` lane
    (#2362) — this route and that one refuse the same move or they do not refuse
    it at all. #2190: the dispatch-field check needs the parsed VALUES, where
    `frontmatter_error` above answers only "does this parse", and recovery is the
    scheduler's own so a file whose YAML is corrupt but field-recoverable is
    judged on the fields the scheduler would actually read.
    """
    from app.harness.policy import front_matter_map  # function-local: see #2190 below

    return front_matter_map(text)


def schedule_state_errors(paths: list[str], session_id: "str | None" = None) -> list[str]:
    """Refuse a round that moves an autonomy task's dispatch state (#2190).

    The #724 grant rail (`app/harness/policy.py`) refuses an unattended
    `autonomy_write_task` call that changes a field the scheduler reads to decide
    whether to run a task. A round could always write the same field into
    `autonomy/*.md` and land it through HERE: `validate()` re-parsed a touched task
    file and asked nothing of its values. The route is proved live —
    `autonomy/92-vllm-prefix-miss-daily.md` landed at 2026-10-01T18:51:05Z, eighteen
    seconds after the rail denied that same round's tool call
    (`~/lloyd-data/safety/denials.jsonl`; the witness copy is
    `backlog/data/denials.jsonl`), and that commit's own message records the
    refusal it routed around. The vault route stays the way to write a task file;
    only the dispatch-affecting fields are held to the tool's rule.

    Four things this deliberately is not:

    * **Not presence-based.** Every task file already carries `status:`, so
      refusing a touched file that merely has one would refuse every autonomy
      round. The baseline is `HEAD:<path>` — the same read
      `skill_activation_findings` does — and only a changed VALUE refuses, which is
      what lets a round rewrite a description or append an activity note.
    * **Not a byte comparison.** Values are parsed (`_front_matter_map`), so
      re-quoting or reordering front matter is not a dispatch change.
    * **Not the tool gate's over-refusal.** `policy.schedule_fields_changed` reads
      the call and never the disk, so a resend of `up_next` to an already-armed
      task is denied there; this route can read HEAD, so landing the file with that
      value unchanged moves nothing and passes. Copying the over-refusal would
      deny the nightly writers that rewrite task files every cycle.
    * **Not a gate on deletions.** A round that removes a task file is not refused
      here, because the lifecycle retires a task by moving it out of the live set
      and #777 is the record of what a lander made unable to retire anything does:
      it stops retiring. That half of the door is named open on item #2190 rather
      than closed by a refusal that breaks a documented route.
    """
    # Imported here, never copied: the #724 field set has one definition, in
    # `app/harness/policy.py`, so a field added there is refused by this route with
    # no edit to this file, and tests/test_automod_vault_round.py parametrises over
    # the frozenset itself to pin that from the consumer's side. Function-local for
    # the same reason `app.autonomy` is imported locally elsewhere in this module:
    # a loaded memory note cites `vault_round.py:237` by line number, and
    # test_prompt_surface_budget.py fails the round whose diff moves it.
    # #2362: the diff itself (`schedule_value_moves`), its YAML-spelling rule
    # (`same_schedule_value`, reached through it) and its renderer are the same
    # module's, shared with the `vault_write` lane so the two file-reading lanes
    # cannot drift apart one re-quote at a time.
    from app.harness.policy import (DISPATCHING_STATUS, engine_completion_allowed,
                                    first_arm_allowed, schedule_value_moves,
                                    shown_schedule_value)

    errors: list[str] = []
    for p in sorted(set(paths)):
        if not p.startswith("autonomy/") or not p.endswith(".md"):
            continue  # `status` is a backlog item's field too; the scheduler reads only these
        f = VAULT / p
        if not f.exists():
            continue  # a deletion: see the docstring
        try:
            new_fm = _front_matter_map(f.read_text(encoding="utf-8")) or {}
        except OSError:
            continue  # `frontmatter_error` reports an unreadable file; do not double-book
        shown = _git("show", f"HEAD:{p}")
        if shown.returncode != 0:
            # A create. Mirror policy's create branch: of the dispatch fields, only
            # this status dispatches, so a draft with its skill and window set is
            # the nightly chain's hand-down shape and must stay accepted.
            if str(new_fm.get("status") or "").strip() == DISPATCHING_STATUS:
                errors.append(
                    f"{p}: creating it `status: {DISPATCHING_STATUS}` arms a task, which "
                    f"the #724 grant rail refuses unattended on autonomy_write_task — "
                    f"create it `status: draft` and let a human, or a granted call, arm it")
            continue
        old_fm = _front_matter_map(shown.stdout)
        if first_arm_allowed(p, old_fm, new_fm) or engine_completion_allowed(p, old_fm, new_fm):
            # #4974: the arm stays, but not across this round's own unwritten code half; and
            # `continue` either way, so the loop below cannot also demand a grant for it.
            errors.extend(_first_arm_errors(p, old_fm, new_fm, session_id))
            continue
        for field, old, new in schedule_value_moves(old_fm, new_fm):
            errors.append(
                f"{p}: `{field}` moved {shown_schedule_value(old)} -> "
                f"{shown_schedule_value(new)}: a dispatch-affecting "
                f"field, which the #724 grant rail refuses unattended on "
                f"autonomy_write_task, and this route holds to the same rule — land the "
                f"rest, and let a human or a granted call move `{field}`")
    return errors


def grants_widening_errors(paths: list[str]) -> list[str]:
    """Refuse a land that ADDS or WIDENS an autonomy task's `grants:` block (#4155).

    The dispatch-field rail above holds seven fields on this route, and `grants` is not
    one of them — correctly, because declaring a grant does not dispatch anything. What
    it does instead is worse than dispatching one run: `app/autonomy.py` calls
    `sync_task_grants` unconditionally before every run, so a block committed here
    becomes a live `authority_grants` row scoped `autonomy-task:<id>`, and the tool that
    row pays for can then move `preferred_hours`, which this same route may not. The
    route is proved, not theoretical: vault `60b3f2c3` (2026-10-23, #3193) added a
    five-line block to eight task files and `workers.db` holds the eight rows it
    minted (`minted_by=frontmatter:38/47/53/54/74/78/83/86`), while row 1 —
    `autonomy-task:40` / `autonomy_write_task` — is the field-moving tool, declared by a
    task file. `validate_task_grants` refuses only `grant_create`, and `issued_by` is
    free text a round may type, so nothing downstream catches what lands here.

    Three properties this shares with `schedule_state_errors`, because a rule with two
    definitions is a rule with none:

    * **Values, never bytes.** HEAD's block is parsed (`_front_matter_map`), so the
      nightly writers' `yaml.dump` re-emission of a block that means the same thing is
      not a widening, and all eight currently licensed jobs keep landing.
    * **Asymmetric on purpose.** A narrowing or a deleted block is accepted: #2313's
      withdrawal pass is a round removing a declaration, and a lane that refused it
      would make a revocation undeletable. The predicate that decides this is policy's
      (`grants_widenings`), imported and not restated here.
    * **Its own create arm, asked before any exemption.** A created file that declares
      a block is refused on the shape alone, whatever its `status`, because the
      first-arm exemption (#3464) tests `status` and nothing else — a single commit that
      arms a never-run task and writes itself the licence is exactly what a
      `status`-only rule waves through.

    Deletions of the whole file stay accepted, for the reason `schedule_state_errors`
    gives: a lander that cannot retire a task stops retiring them, and a retired task's
    block goes with it.
    """
    # Read here, at call time, never copied: the field set, the comparison, the create
    # arm and the refusal sentence all live in `app/harness/policy.py`, so a change to
    # the rule reaches this route and the two MCP lanes in one edit. Function-local for
    # the standing reason in this module — a loaded memory note cites
    # `vault_round.py:237` by line number, and `test_prompt_surface_budget.py` fails the
    # round whose diff moves it.
    from app.harness.policy import (GRANTS_CREATE_REASON, create_declares_grants,
                                    grants_rail_refusal, grants_widenings)

    errors: list[str] = []
    for p in sorted(set(paths)):
        if not p.startswith("autonomy/") or not p.endswith(".md"):
            continue  # the same scope rule as `schedule_state_errors`: the scheduler reads these
        f = VAULT / p
        if not f.exists():
            continue  # a deletion: the licence retires with the task, and #777 says why a lander must still be able to
        try:
            new_fm = _front_matter_map(f.read_text(encoding="utf-8"))
        except OSError:
            continue  # `frontmatter_error` reports an unreadable file; do not double-book it
        shown = _git("show", f"HEAD:{p}")
        if shown.returncode != 0:
            if create_declares_grants(new_fm):
                errors.append(f"{p}: {grants_rail_refusal(p, [GRANTS_CREATE_REASON])}")
            continue
        widens = grants_widenings(_front_matter_map(shown.stdout), new_fm)
        if widens:
            errors.append(f"{p}: {grants_rail_refusal(p, widens)}")
    return errors


def task_body_contract_errors(paths: list[str], *, vault: Path | None = None) -> list[str]:
    """Refuse a land whose numbered task body does not open with `TASK_BODY_CONTRACT`.

    `vault` defaults to None and is resolved to the module's `VAULT` AT CALL TIME, not
    written as `vault: Path = VAULT` in the signature: a default is evaluated once at
    import, so the scratch vault every test in `tests/test_automod_vault_round.py` installs
    with `monkeypatch.setattr(V, "VAULT", …)` would have been walked straight past, the
    checker would have read the real `~/obsidian`, found 48 compliant files, and reported
    the whole rail green while grading a tree that was not the one under test. Measured
    before this line existed: the checker returned `[]` for a scratch `autonomy/1-task.md`
    whose body was `# task`.

    The route the incident actually took. `autonomy/104-scheduled-ceiling-flip-gate-daily-record.md`
    was created at vault `d46cdd257` (2026-10-31 22:29) with the RETIRED wording of the
    contract line typed straight into it; this route parsed its front matter, asked
    nothing of its body, and committed. The next round's base probe reddened that file's
    corpus node (`tests/test_research_doc_claims.py::test_task_body_opens_by_saying_it_is_not_delivered`),
    and healing five words of prose cost item #3657 plus a 21-turn implement round
    (`SM_20261101_054543`) whose gate then aborted for want of a code diff.

    What the route checked before this was exactly one thing about a touched task file:
    that `_parse_task_file` could read it (`_LOADER_SCRIPT`, and `frontmatter_error`
    above), plus the dispatch fields (#2190) and the description's numbers (#2317). All
    three are front-matter rules. The body — the part of the file that is NOT delivered
    to a worker, which is what the contract line exists to say — was ungraded on this
    route while a pin graded it over the whole corpus, so every hand-authored body joined
    the corpus with nothing in front of it.

    One predicate with the two tool lanes and the pin: `agent_mcp._shared.body_contract_violation`,
    called with the vault-relative path the caller already holds. A land this route refuses
    could not have landed through `vault_write` or `Write`/`Edit` either, and a land it
    allows cannot redden the corpus — which is the whole point of not re-spelling the rule.

    Reads the bytes on disk, which is what `land` is about to commit: a refusal here stops
    the commit, so the file the author left in the working tree is untouched and the
    message names what to add.
    """
    from agent_mcp._shared import body_contract_violation, is_numbered_task_path

    root = VAULT if vault is None else vault
    errors: list[str] = []
    for p in paths:
        # The NAME answers this, so ask it before opening anything. A land batch is
        # whatever the round touched, and this door legitimately commits
        # `backlog/data/kg.sqlite` — a real SQLite store whose first byte is 0x83 — so
        # reading bytes to decide whether a path is a task file turned that land into a
        # UTF-8 decode error, refusing a write nothing here claims to govern. Caught by
        # `tests/test_automod_vault_round.py::test_a_store_primary_still_lands_through_this_door`,
        # which is the node this comment is a receipt for.
        if not is_numbered_task_path(p):
            continue
        f = root / p
        if not f.is_file():
            continue  # a deletion or a rename away from here: no body to grade
        try:
            violation = body_contract_violation(p, f.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{p}: the body could not be read to check its contract line "
                          f"({exc}) — repair the file rather than landing it unread")
            continue
        if violation:
            errors.append(f"{p}: {violation}")
    return errors


def validate(paths: list[str], session_id: "str | None" = None) -> tuple[list[str], dict[str, list[str]]]:  # noqa: E501  (#3870: `session_id` says WHO is landing — it picks the copy of `eval/autoresearch_assertions.yaml` a new bench card is checked against, and marks a real land as worth a journal row; a bare caller keeps today's verdict and writes nothing, which is what the CLI `validate` subcommand at the bottom of this file and `tests/test_okf_type_taxonomy.py`'s one-argument probes rely on; `vault_guards.py` never calls `validate` at all)
    """(errors, buckets). Empty errors means the change may land."""
    ok, why, buckets = check_scope(paths)
    if not ok:
        return [why], buckets
    errors: list[str] = []
    for p in paths:
        f = VAULT / p
        if f.exists() and f.suffix == ".md":
            err = frontmatter_error(f)
            if err:
                errors.append(f"{p}: {err}")
            elif p.startswith("knowledge/"):
                # Parsing front matter was never a check on its vocabulary (#872).
                terr = knowledge_type_error(f)
                if terr:
                    errors.append(f"{p}: {terr}")
    if not errors:
        # A task file whose front matter parses is not a task file whose AUTHORITY is
        # unchanged. `grants:` is not a dispatch field and so is not in the set the door
        # below reads, but it is the field that mints the authority to move them, which
        # makes it the more dangerous half and the reason it is asked FIRST — before the
        # schedule read and before the first-arm exemption inside it (#3464 tests
        # `status` and nothing else, so a single commit that arms a never-run task and
        # writes its own licence is refused for the licence, not waved through by the
        # arm). Both doors run in this one block, so a land that did both is told both
        # (#4155).
        errors.extend(grants_widening_errors(paths))
        # A task file whose front matter parses is not a task file whose schedule is
        # unchanged: the #724 rail's second door closes here (#2190), #4974 with the session.
        errors.extend(schedule_state_errors(paths, session_id))
    if not errors:
        # And a description that parses is not a description whose numbers the tree
        # still has: #2317's state-side read, judgement handed to the same checkout
        # the code-agreement probe below judges (`LLOYD_HOME`, not the vault), so the
        # prose cannot be made to agree with a tree this land also moved.
        errors.extend(VG.autonomy_description_errors(paths=paths, vault=VAULT,
                                                     tree_root=LLOYD_HOME))
    if not errors:
        # And a body that survives the loader is not a body that says what it is: the
        # contract line (#3658). Ordered with the other content rules rather than first,
        # so a land that both moves a dispatch field and lacks the line is still refused
        # for the dangerous half, as every other lane in this loop holds.
        errors.extend(task_body_contract_errors(paths)
                      + contract_errors(paths) + reflection_archive_errors(paths)
                      + skill_timezone_errors(paths)
                      + uptake_citability_errors(paths)
                      + run_citation_errors(paths) + skill_line_cite_errors(paths))
    if not errors and buckets["validated"]:
        errors.extend(loader_errors(buckets["validated"]))
    if not errors and (SKILL_ACTIVATION_ENFORCE or SKILL_ACTIVATION_CROSS_ENFORCE):
        # One sweep serves both rails; each refuses only on its own kind (#5015).
        errors.extend(_skill_activation_errors(skill_activation_findings(paths)))
    if not errors and SKILL_BODY_ENFORCE:
        errors.extend(f"skills/{r['skill']}/SKILL.md: {r.get('gate', 'skill body-line ceiling')}: {r['reason']}"  # noqa: E501
                      for r in skill_body_findings(paths) + skill_contract_findings(paths))
    return errors + _bench_card_assertion_errors(buckets['validated'], session_id), buckets


# Imported here rather than in the header for the same reason the function-local
# `app.autonomy` imports below carry one: a note cites `vault_round.py:237` by line
# number and `test_prompt_surface_budget.py` fails the round whose diff moves it.
# Module scope, not function-local, because the annotations below name the type.
import datetime

# #3236: the SQLite-sidecar matcher, which BOTH of Lloyd's commit doors read — here,
# and `scripts/util/vault-commit.sh` (as a subprocess; that door is bash and has no
# interpreter to share). Same placement rule as the `import datetime` immediately
# above: module scope, because `land()` reads it on the live write path and the
# by-path fallback below has to bind a module-level name either way, and below
# `CONTRACT_PATHS`, because the note cites `vault_round.py:237` by line number and
# `test_prompt_surface_budget.py` fails a round that moves it. `scripts/util/`
# carries no `__init__.py`, so the plain import resolves it as a namespace portion
# (the way `witness_fixture_findings` is read at `land()`'s #2381 rung); the by-path
# load is the fallback, because an ImportError escaping `land()` would be a land
# that cannot land rather than a rung that declined.
try:
    from scripts.util import sqlite_sidecar_findings as SCF
except ImportError:  # pragma: no cover - only if the namespace portion fails
    import importlib.util as _ilu
    _scf_path = Path(__file__).resolve().parents[1] / "util" / "sqlite_sidecar_findings.py"
    _scf_spec = _ilu.spec_from_file_location("sqlite_sidecar_findings", _scf_path)
    SCF = _ilu.module_from_spec(_scf_spec)
    _scf_spec.loader.exec_module(SCF)  # type: ignore[union-attr]

# #3589: the ledger-strand matcher, read by BOTH doors exactly as #3236's sidecar
# matcher above is — here and `scripts/util/vault-commit.sh`. `085f714b` (dream #47)
# is the proof this door is the one a bash-only rung misses: its own subject line says
# "merge the vault-land pair", it rewrote `lloyd/MEMORY.md` and `lloyd/USER.md`, named
# neither ledger in its `--stat`, and stranded seven rows, which is what
# `memory_ledger.py retire` — the ledger's only deleter — has refused this file for
# since. Same placement and same by-path fallback as `SCF` above, for the same reason:
# an ImportError escaping `land()` would be a land that cannot land rather than a rung
# that declined.
try:
    from scripts.util import ledger_strand_findings as LSF
except ImportError:  # pragma: no cover - only if the namespace portion fails
    import importlib.util as _ilu2
    _lsf_path = Path(__file__).resolve().parents[1] / "util" / "ledger_strand_findings.py"
    _lsf_spec = _ilu2.spec_from_file_location("ledger_strand_findings", _lsf_path)
    LSF = _ilu2.module_from_spec(_lsf_spec)
    _lsf_spec.loader.exec_module(LSF)  # type: ignore[union-attr]

# #3545: the orphan-topic-file matcher, read by BOTH doors exactly as `SCF` and `LSF`
# above are — here and `scripts/util/vault-commit.sh`. This door is not a theoretical
# second surface: `automod_vault_land` is what a round's finalizer and every nightly
# vault write go through, and 871da02a / 3b962ad7 are vault commits that reached the
# tree while the index validator was red. `agent_mcp/vault.py` has no commit site at
# all (the item named it wrongly at filing), so `land()` IS the second door. Same
# placement and same by-path fallback as the two above, for the same reason: an
# ImportError escaping `land()` would be a land that cannot land rather than a rung
# that declined.
try:
    from scripts.util import orphan_topic_findings as OTF
except ImportError:  # pragma: no cover - only if the namespace portion fails
    import importlib.util as _ilu3
    _otf_path = Path(__file__).resolve().parents[1] / "util" / "orphan_topic_findings.py"
    _otf_spec = _ilu3.spec_from_file_location("orphan_topic_findings", _otf_path)
    OTF = _ilu3.module_from_spec(_otf_spec)
    _otf_spec.loader.exec_module(OTF)  # type: ignore[union-attr]

# #4069: the skill clock-literal matcher, read as ONE module with
# `scripts/util/vault-commit.sh`, which shells out to the same file. The two doors this
# round unifies are `vault-commit.sh`, which has refused since #3881, and `land()` below,
# which has its own `git add` and its own `git commit` and never calls the wrapper — so
# since #3881 a skill template could get a fresh local clock into the vault by taking this
# door instead of that one. #3881's clause-3 rule is that a second enforcement point may
# not RESTATE the rule the first one owns, because the two drift and the drift is invisible
# from either side; the counts that prove this module states none of the patterns are
# pinned in `tests/test_vault_commit_skill_timezone_refusal.py`.
try:
    from scripts.util import skill_timezone_findings as STF
except ImportError:  # pragma: no cover - only if the namespace portion fails
    import importlib.util as _ilu4
    _stf_path = Path(__file__).resolve().parents[1] / "util" / "skill_timezone_findings.py"
    _stf_spec = _ilu4.spec_from_file_location("skill_timezone_findings", _stf_path)
    STF = _ilu4.module_from_spec(_stf_spec)
    _stf_spec.loader.exec_module(STF)  # type: ignore[union-attr]

#: #2437/#3146: the four front-matter fields a run writes into its own task file —
#: `app/autonomy.py` stamps `last_run`/`last_attempt`/`updated` at every completion
#: and `next_run` from `_next_run_after`. None is in `SCHEDULE_STATE_FIELDS`: that
#: set's own comment calls them "scheduler OUTPUT" whose gating "would deny every
#: completion stamp", so the rail above says nothing about stamps left uncommitted,
#: and the revert used to check HEAD out over them. #3146 adds `updated` because two
#: readers age a task off that field: `app/autonomy.py:117` falls back to `last_run`
#: only when it is absent, and `app/autonomy.py:4534` reads `updated` and nothing else.
RUN_STAMP_FIELDS: tuple[str, ...] = ("last_run", "last_attempt", "next_run", "updated")


def _stamp_instant(value) -> "datetime.datetime | None":
    """A run-stamp value as a `datetime`, or None when it is not an instant.

    Total — never raises, because it runs on the revert path, where a raised
    exception would leave the vault half-reverted. The shipped spelling is a
    quoted ISO string and an unquoted one parses to a `datetime`, so both
    arrive. A naive value is left naive rather than assumed UTC: that assumption
    is exactly what would let one writer's timezone-less stamp overwrite
    another's value at HEAD, and `_stamp_advanced` refuses to order the mix.
    """
    import datetime  # function-local: a top-level import shifts cited line numbers

    if isinstance(value, datetime.datetime):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


def _stamp_advanced(head_value, worktree_value) -> bool:
    """True only when the worktree's stamp is PROVED strictly later than HEAD's.

    This is the whole of #2437's rule: a revert may keep a stamp it did not
    write only on evidence that the stamp is newer than the one it is about to
    restore. Anything it cannot order — a field missing on either side, an
    unparseable string, a naive value beside a timezone-aware one — is not
    evidence, and HEAD's bytes win. That is the safe side of every ambiguous
    case: keeping HEAD leaves the item's measured "self-heals at the task's next
    run" behaviour, while keeping an unproven stamp would let a stale or
    malformed one survive the very refusal that was supposed to clean up.
    """
    head, work = _stamp_instant(head_value), _stamp_instant(worktree_value)
    if head is None or work is None:
        return False
    try:
        return work > head
    except TypeError:  # naive beside timezone-aware: no order, so no proof
        return False


def _front_matter_field_index(lines: list[str], field: str) -> int | None:
    """Index of `field`'s top-level line inside `lines`' front matter, or None.

    Top-level only: an indented `last_run:` belongs to a nested key and rewriting
    it would edit somebody else's value. Same block convention as
    `policy.front_matter_map`, so this reader and the rail's cannot disagree
    about where the front matter ends.
    """
    if not lines or lines[0].strip() != "---":
        return None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            break
        if line[:1] in (" ", "\t", "#") or not line.startswith(field + ":"):
            continue
        return i
    return None


def _front_matter_field_line(text: str, field: str) -> str | None:
    """The verbatim `field:` line of `text`'s front matter, or None if there is none.

    Verbatim on purpose: what gets preserved has to be the bytes the completion
    wrote, quotes included, and not a re-rendering whose spelling a later reader
    then has to reconcile with the scheduler's own. A block scalar is refused
    rather than half-spliced — keeping only its first line would put broken YAML
    where a stamp used to be, and a broken task file is the failure this whole
    route exists to prevent.
    """
    lines = text.splitlines()
    i = _front_matter_field_index(lines, field)
    if i is None:
        return None
    line = lines[i]
    if line[len(field) + 1:].strip()[:1] in ("|", ">"):
        return None
    return line


def _stamp_scalar(line: str) -> str:
    """The scalar text of one `field: value` line, surrounding quotes stripped."""
    value = line.split(":", 1)[1].strip() if ":" in line else line.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def _keepable_run_stamps(p: str) -> list[tuple[str, str, "datetime.datetime"]]:
    """`(field, verbatim line, instant)` for each stamp the worktree advanced past HEAD.

    Reads only, and has to run BEFORE the checkout: the checkout is what destroys
    the evidence. Every unreadable or undecidable case gives `[]` — a revert that
    preserves nothing is today's behaviour, never a failure of the revert.
    """
    try:
        worktree = (VAULT / p).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    shown = _git("show", f"HEAD:{p}")
    if shown.returncode != 0:
        return []  # an untracked path: the caller's unlink branch decides that one
    head_fm = _front_matter_map(shown.stdout) or {}
    work_fm = _front_matter_map(worktree) or {}
    keep: list[tuple[str, str, "datetime.datetime"]] = []
    for field in RUN_STAMP_FIELDS:
        work_value = work_fm.get(field)
        if not _stamp_advanced(head_fm.get(field), work_value):
            continue
        line = _front_matter_field_line(worktree, field)
        if line is None:
            continue  # newer by value, but no single line carries it
        keep.append((field, line, _stamp_instant(work_value)))
    return keep


def _restore_run_stamps(p: str, keep: list[tuple[str, str, "datetime.datetime"]]
                        ) -> list[tuple[str, str]]:
    """Write each kept stamp over HEAD's line; return the ones the file really holds.

    The return is verified by re-reading and re-parsing rather than by trusting
    the write, because the `reverted` entry is a claim about the tree and #2175
    and #2341 are both on the ledger about rows that said more than the tree
    held. Nothing raises: a restore that cannot happen leaves the file exactly
    where the bare checkout would have left it, and reports that honestly.
    """
    if not keep:
        return []
    f = VAULT / p
    try:
        lines = f.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeDecodeError):
        return []
    for field, raw, _instant in keep:
        i = _front_matter_field_index(lines, field)
        if i is None:
            continue  # HEAD has no such line to overwrite; inventing one is not ours
        terminator = lines[i][len(lines[i].rstrip("\r\n")):] or "\n"
        lines[i] = raw.rstrip("\r\n") + terminator
    try:
        f.write_text("".join(lines), encoding="utf-8")
        read_back = _front_matter_map(f.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError):
        return []
    return [(field, _stamp_scalar(raw))
            for field, raw, instant in keep
            if _stamp_instant(read_back.get(field)) == instant]


def _revert_tracked_path(p: str) -> str:
    """Check `p` out from HEAD, putting back any run stamp that beat HEAD's.

    The one `git checkout HEAD -- <path>` on this route (#2437 check 4), and the
    reason it lives in a helper rather than inline: the caller wants "the
    round's bytes are gone", and those bytes can also hold a completion's stamps
    written by a process that is not the round. The item's two ledger rows are
    `autonomy/*` paths whose run stamps vanished with the refusal, and the only
    thing that ever put them back was the task's next run — so a task that never
    runs again loses them for good.

    Returns this path's `reverted` entry: the bare path when the file went back
    whole, else the path plus each field kept and the value kept, so the row
    names what survived the refusal and not only what was destroyed by it.
    """
    keep = _keepable_run_stamps(p)
    _git("checkout", "HEAD", "--", p)
    if not keep:
        return p
    restored = _restore_run_stamps(p, keep)
    if not restored:
        return p
    return p + " (kept " + ", ".join(f"{field}={value}"
                                     for field, value in restored) + ")"


#: #3375: the prefixes whose ON-DISK PRESENCE arms behaviour, which are therefore the only
#: untracked paths a refused land still unlinks. An `autonomy/<n>-*.md` is the task file the
#: scheduler reads (#2437). A `skills/<slug>/SKILL.md` is a skill: `agent_mcp/skills.py:240-249`
#: yields a directory as soon as that file exists — its own docstring says "presence is what
#: the index, the Skills page and the tab count are reporting" — `app/uptake.py:1736` counts
#: `skills/*/SKILL.md` off disk the same way, and `skill_activation_findings` above is a
#: land-door rail that `validate()` refuses on. Keeping a skill that rail just refused would
#: leave it in the index and in every prompt's skill list, which is the refusal undone;
#: deleting it costs bytes a round can rewrite, because a skill is short, structured, and was
#: itself the thing under grading.
#:
#: Everything else is prose the vault holds by the thousand and a prompt reaches only through
#: retrieval, so #3375 inverts the default: keep, and delete only what arms something.
ARMING_PATH_PREFIXES = ("autonomy/", "skills/")

#: How a kept path is marked in a `reverted` list (#3039 clause 4; wording widened by #3375).
#: A bare entry is what a path that was put back at HEAD or unlinked has, so an unannotated
#: kept path would make the row claim a deletion that did not happen. The wording names no
#: directory because the kept class stopped being one directory: it read "untracked backlog
#: file" while the rule was all of `backlog/`, and would have booked a kept `knowledge/` note
#: onto the ledger row as a backlog file.
KEPT_UNTRACKED_NOTE = (" kept (untracked file the round created: left on disk, bytes are "
                       "the round's — git holds no pre-round copy)")


def _kept_when_untracked(p: str) -> bool:
    """True for an untracked path a refused land must leave on disk.

    #3039 carved out `backlog/`, #3272 widened that to every extension of it, and #3375
    inverts the default so the exception is behaviour-bearing and nothing else: keep
    everything outside `ARMING_PATH_PREFIXES`.

    The reason is an asymmetry, not a directory. An untracked path has no HEAD copy and the
    vault keeps no second store, so an unlink here is unrecoverable; what the same file's
    survival costs is retrieval-indexed prose in a corpus that already holds far more of it,
    written through routes with no round and no grader at all. #3272 is the record of what
    deleting costs: on 2026-10-24 a refused promotions-witness land ran this function on
    `backlog/data/2026-10-19.2992-lloyd-automod-promotions.jsonl`, answered False because the
    name does not end `.md`, and `revert_paths` unlinked the bytes it had been grading minutes
    earlier, leaving the caller no re-runnable bytes for an attempt whose grading window
    folds. A guard that consumes what it grades is a guard the caller cannot re-run.

    #3375 is that bug one directory up, and it had fired. The 2026-10-26 triage scan of all 74
    refused `vault_land` rows classified 12 bare non-backlog `reverted` entries, 3 of them
    untracked at the refusal and therefore unlinked; the newest, 2026-10-26T07:59:25Z on item
    #3366, took a created `knowledge/youtube/AI_Engineer/20261026-…-jesse-hall-liv.md` that
    exists today only because the nightly knowledge write re-committed it as `d32d8697`
    fourteen minutes later. That round was refused by a section-heading convention node, which
    says nothing about the note's content — while the deletion was final.

    `autonomy/` and `skills/` therefore stay deleted, each for the same #2437 reason: a file
    left there goes on arming the task, or the skill, that the refusal exists to stop.
    """
    return not p.startswith(ARMING_PATH_PREFIXES)


def revert_paths(paths: list[str]) -> list[str]:
    """Put the round's paths back: tracked ones to HEAD, new ones removed.

    #2437/#3146: "back to HEAD" no longer means "every byte". A tracked path comes
    back to HEAD's bytes except a `last_run`, `last_attempt`, `next_run` or `updated`
    the worktree holds strictly newer than HEAD's — those belong to the run that
    completed while the round was landing, and a refusal of the round's edit is no
    claim on them. An untracked path under `ARMING_PATH_PREFIXES` is unlinked whole: a
    created file cannot both keep a completion's stamp and stop arming the task the
    refusal exists to stop, which is owed ruling 3 on #2437 rather than a call to
    make here.

    Every other untracked path is left on disk and marked kept (#3039 → #3272 → #3375),
    which is the class #2437 was never about: a `backlog/*.md` arms no task, nor does a
    `knowledge/` note, so removal there is pure loss and the loss falls on whatever the
    round was building — the round's item file and any item it filed are in `paths` on
    every vault round, and #3366 lost a whole knowledge note the same way. The achievable
    property for an untracked path is "not deleted": it has no HEAD copy, and the vault
    keeps no second store for these files (the markdown IS the store), so the bytes that
    survive are the round's.
    """
    undone: list[str] = []
    for p in paths:
        tracked = _git("cat-file", "-e", f"HEAD:{p}").returncode == 0
        if tracked:
            undone.append(_revert_tracked_path(p))
        elif (VAULT / p).exists():
            if _kept_when_untracked(p):
                undone.append(p + KEPT_UNTRACKED_NOTE)
            else:
                (VAULT / p).unlink()
                undone.append(p)
    return undone


def _ensure_main() -> None:
    branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch == "main":
        return
    # Same policy as vault-commit.sh (#341): nothing commits to a stranded
    # experiment branch. Plain checkout, not -f: if main cannot be reached
    # without discarding work, that is a human's problem, not this round's.
    r = _git("checkout", "main")
    if r.returncode != 0:
        raise VaultRoundError(f"vault HEAD is on {branch!r} and main cannot be checked out: "
                              f"{r.stderr.strip()[:200]}")


# The review grader for vault rounds, or None. A vault round has no worktree
# and no gate ladder — the edit is live the moment it is saved — so the
# second reader runs here, between validation and `git add`. Set by the
# aggregator (`agent_mcp/automod.py`) to `review.grade_vault`; None in tests
# and from the CLI, where a missing grader records `review: skipped` rather
# than reaching for the network.
GRADER = None
VAULT_REVIEW_MAX = 2

#: #2421: how many CONSECUTIVE grader outages one item may be re-offered past.
#: `VAULT_REVIEW_MAX` is a budget about the CHANGE — a refusal names a defect an
#: author can fix, a surviving divergence names a contract the grader cannot hold.
#: An outage names neither: the backend did not answer, so nothing about this diff
#: was judged and no attempt is spent (see `_vault_review_outages`). Without a bound
#: that is an infinite retry loop against dead transport, whose only output is
#: ledger rows, so the fourth consecutive outage refuses the land with `ok: false`
#: naming the outage — and still does not revert, because the edit beside it is
#: exactly what a person wants the moment the grader answers again. This is the
#: distinction #2421 exists for: on 2026-10-08T13:03Z a `ReadTimeout` and a
#: duplicate-verdict answer consumed both of item #2410's attempts and the second
#: one REVERTED an edit every clause of had been verified against.
GRADER_OUTAGE_MAX = 3


def _ledger_clause(c: dict) -> dict:
    """One graded clause, as the promotions ledger records it.

    Three keys travel, each for a different reason. `clause` and `verdict` are the
    grading. `subject: landing` is how `land()` finds the clauses it overwrites with the
    verdict it derives from the sha. `accepted` is the record of a rail that was WAIVED —
    on a deletion clause, the evidence of absence the grader was allowed to cite — and it
    has to reach the row because on this surface the `vault_review` / `vault_land` rows
    are the only account a landing has: #2038 is readable at all today only because its
    refusal named the rail, and a `met` earned from a file's absence is otherwise
    indistinguishable in the ledger from one earned from a file. A waiver that leaves no
    trace is a rail that quietly stopped existing, which is what #2040 exists to prevent.
    """
    row = {"clause": int(c["clause"]), "verdict": str(c["verdict"])}
    if c.get("subject"):
        row["subject"] = str(c["subject"])
    if c.get("accepted"):
        row["accepted"] = c["accepted"]
    # The answers a conjunctive clause was AND-ed from (#2442). `met` for clause 5 means
    # nothing on its own when the clause names two runbooks: the reader of this row has to
    # be able to see that both subjects were graded and what each one said, or a merged
    # verdict is just a less informative word for the same silence.
    if isinstance(c.get("sub_verdicts"), list):
        row["sub_verdicts"] = c["sub_verdicts"]
    return row

def _usage_fields(usage: dict) -> dict:
    """The two token counts as ledger fields, or nothing at all (#2459).

    The keys appear only when BOTH counts were reported. A `None` in a count column
    is what makes a later mean over the ledger silently wrong — summing a handful of
    `None`s raises, and a mean that quietly skips them is a number about a subset
    nobody chose — so an unreported measurement is written as an ABSENT key, the same
    convention `findings` on the row above already uses.
    """
    if all(isinstance(usage.get(k), int) and not isinstance(usage.get(k), bool)
           for k in ("output_tokens", "reasoning_tokens")):
        return {"output_tokens": usage["output_tokens"],
                "reasoning_tokens": usage["reasoning_tokens"]}
    return {}


def _vault_review(norm: list[str], item_id: int,
                  attempt: int = 1, usage_out: dict | None = None) -> tuple[
        str, str, list[dict]]:
    """`(kind, findings, clauses)` from the grader over the staged diff. Never
    raises; an unusable grader is `("skipped", why, [])` and the landing
    proceeds — a vault edit is already validated through the real loaders,
    and a grader outage must not hold every skill edit hostage.

    `attempt` is which grading of this round this is, and it goes to the grader
    (#1868): the seam-severity decision inside `grade_vault` is a function of it,
    so a round graded on its second attempt has to be decided as attempt 2.
    `land()` passes the same count it would write to the ledger for a refusal,
    which is the only reason that number existed before this parameter — the
    grader itself was told nothing and fell back to 1.

    `usage_out` (#2459) is the CALLER's dict, filled with the token counts of the
    generation that FAILED — see `review.grade_vault`, whose docstring says why that
    travels as an out-param and not a fourth return value. It is passed through to
    the grader and only read back for a `GRADER_FAILURE_KINDS` kind, so a row for an
    outage, a `skipped`, or a `pass` keeps the shape it has today.
    On a `skipped` the `findings` slot is the REASON, and every cause has its
    own wording: no grader wired, the grader raising, the grader not answering,
    an unusable object, the surface not being `vault`, the item having no
    clauses. `land()` writes it to the ledger. Before #955 the exception label
    was a bare `RuntimeError: engine gone`, which read as engine noise rather
    than the reviewer being absent, and the abstentions all collapsed to one
    word.

    `clauses` is the grader's per-clause verdicts (`review.grade_vault`). A
    grader answering the older two-element shape reads as none graded; a row
    marked `subject: landing` says the clause is about the commit this landing
    is about to produce, which is `land()`'s to grade.

    A `skipped` here is a grader that was never consulted, raised, or declined on
    policy. A grader that WAS consulted and produced no grading of the contract
    answers `diverged` or `incomplete` instead (#2263, `review.GRADER_FAILURE_KINDS`)
    and this function passes that through unchanged: collapsing it into `skipped`
    is what let a completion cut off at 8192 tokens look identical to a caller that
    had no grader wired, on both the land row and the review row, with
    `blocking: false` on each."""
    if GRADER is None:
        # "not consulted", spelled so it cannot be read as a grader that failed.
        # The module CLI and `scripts/autoresearch/promote.py` are the callers
        # this is: neither wires a grader, so every one of their landings is
        # reviewed by nobody (#955's merged finding: one bare word covered both).
        return ("skipped",
                "no grader configured: this caller never wires one "
                "(module CLI or autoresearch promote — the reviewer was not consulted)", [])
    try:
        # `-M`: a rename already staged with `git mv` is shown as one, so the
        # reader grades the move the committer commits (#1360). The new-file
        # fallback covers only what git cannot see — an UNTRACKED path, the
        # plain-`mv` destination — or a staged destination would appear twice.
        diff = _git("diff", "-M", "HEAD", "--", *norm).stdout
        for p in norm:
            if (_git("cat-file", "-e", f"HEAD:{p}").returncode != 0 and (VAULT / p).exists()
                    and not _in_index(p)):
                diff += f"\n+++ new file {p}\n" + (VAULT / p).read_text(encoding="utf-8", errors="replace")
        res = tuple(GRADER(item_id=item_id, paths=norm, diff=diff,
                           attempt=attempt, usage_out=usage_out))
        # #2459: a grader FAILURE is the row that needs attribution. The counts
        # arrive either in a 4th slot (a grader reporting usage directly, which is
        # what the fakes write) or in `usage_out` (what the real `grade_vault`
        # writes, since it is the one that knows WHICH of its generations failed).
        # An outage has no `done` frame to read, a `skipped` never graded, and a
        # `pass` row's spend is not the missing measurement — for all three the dict
        # is left exactly as the caller handed it, so the row omits the keys instead
        # of writing a None into a count column.
        from scripts.automod import review as _RV
        if usage_out is not None and str(res[0]) in _RV.GRADER_FAILURE_KINDS \
                and len(res) > 3 and isinstance(res[3], dict):
            usage_out.clear()
            usage_out.update(res[3])
        graded = res[2] if len(res) > 2 else []
        clauses = [_ledger_clause(c) for c in (graded or []) if isinstance(c, dict)
                   and str(c.get("clause", "")).isdigit() and c.get("verdict")]
        return str(res[0]), str(res[1]), clauses
    except Exception as exc:  # noqa: BLE001 — the grader never fails a landing on its own
        return ("skipped", f"grader raised {type(exc).__name__}: {str(exc)[:200]}", [])


def _in_index(path: str) -> bool:
    return _git("ls-files", "--error-unmatch", "--", path).returncode == 0


def _stageable(norm: list[str]) -> list[str]:
    """The named paths `git add` can still match: on disk or in the index.

    A source path whose rename was already staged with `git mv` is in neither,
    and naming it made `git add -A` die with `pathspec did not match` — AFTER
    the review had passed, so the land never committed (#1360, #409). Its
    deletion is already in the index, so dropping it from the pathspec loses
    nothing. The plain-`mv` destination is untracked but on disk, so it stays.
    A path in neither that was never staged away is caught after the commit,
    by the rename-aware landing check, which grades it `unmet` by name.
    """
    return [p for p in norm if (VAULT / p).exists() or _in_index(p)]


def _committed_paths(sha: str) -> set[str]:
    """Every path a commit touched, both sides of a rename or copy.

    `git show --name-only` prints only a rename's destination under git's
    default rename detection, so a clean archive move graded its own source
    path `unmet` (#1360). `--name-status` carries the `R<score>` pair.
    """
    out: set[str] = set()
    for line in _git("show", "--name-status", "--format=", sha).stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            out.update(p.strip() for p in parts[1:] if p.strip())
    return out


def _landing_clause_indices(item_id: int) -> list[int]:
    """Which of this item's acceptance clauses have the landing as their subject.

    The grader marks the same clauses on its own rows (`subject: landing`); this
    is the belt to that brace, and it is the only one that exists on the skipped
    path where no rows come back to be marked. A contract that cannot be read
    grades nothing, so the whole call is swallowed: a missing backlog file is
    never a reason to stop a landing. The rule itself is one function,
    `review.landing_clause_indices`, shared by both callers.
    """
    try:
        from scripts.automod import review as RV
        return RV.landing_clause_indices(RV.item_contract(int(item_id))["clauses"])
    except Exception:  # noqa: BLE001 — no contract, no landing clauses
        return []


def _implement_start_ts(events: list[dict], item_id: int) -> float:
    """The ts of this item's newest `backlog_implement phase=started` row, or 0.0.

    Both vault review counters anchor here rather than on the item's whole life, so
    a fresh implement turn starts a fresh budget (#2341). Sharing ONE reader is the
    point: the attempt budget and the outage bound are two different rules over the
    SAME window, and if they disagreed about where the window opens then a re-offer
    could clear one counter and not the other."""
    started = 0.0
    for e in events:
        if (e.get("event") == "backlog_implement" and e.get("phase") == "started"
                and e.get("item_id") == item_id):
            started = float(e.get("ts") or 0)
    return started


def _vault_review_attempts(item_id: int) -> int:
    """Blocking vault reviews for this item since its implement turn started.

    A review row carrying `verdict_shortfall` counts too (#2263): that is a `pass`
    whose clause list left a contract clause ungraded, which the land let through
    with a warning on the first time and must not let through for ever. Counting
    only `blocking` rows would leave it at attempt 1 for the whole life of the
    item, so the refusal below could never arrive for the shape #2325 landed.

    A `grader_outage` row (#2421) is NOT counted, and that is the whole of the
    fix: it carries `blocking: false` and no `verdict_shortfall`, because a
    transport fault that never reached a clause is not a judgement about the diff.
    Item #2410's verified edit died because its ReadTimeout row moved this number."""
    events = S.read_events(limit=500)
    started = _implement_start_ts(events, item_id)
    return sum(1 for e in events
               if e.get("event") == "vault_review" and e.get("item_id") == item_id
               and (e.get("blocking") or e.get("verdict_shortfall"))
               and float(e.get("ts") or 0) >= started)


def _vault_review_outages(item_id: int) -> int:
    """How MANY CONSECUTIVE grader outages this item has just been through.

    The trailing run, not the total, and that is what makes the bound safe to
    re-arm: one review that reached a verdict — a `pass`, a `retry`, even a
    legitimate abstention — means the transport worked, and the streak starts
    again. Counting totals instead would let a backend that flapped three times
    over a month permanently refuse an item whose grader is now answering fine.

    Bounded at `GRADER_OUTAGE_MAX` by the caller: this returns how many outages are
    BEHIND this grading, so the call that sees three already written is the fourth
    and refuses the land.
    """
    events = S.read_events(limit=500)
    started = _implement_start_ts(events, item_id)
    streak = 0
    for e in events:
        if (e.get("event") != "vault_review" or e.get("item_id") != item_id
                or float(e.get("ts") or 0) < started):
            continue
        streak = streak + 1 if e.get("grader_outage") else 0
    return streak


def _guards_row(guards: dict) -> dict:
    """What goes on the ledger about one code-agreement probe.

    Carried on the refusal row, the pass row and the not-judged row alike, because
    the three are one measurement read three ways, and a row that names only the
    refusal cannot answer the question the owed-check job asks once this ships
    ("did the first real mixed-surface land get a validated pass or a refusal?").
    `state` and `refuse` are on every row: a pass that says nothing about the probe
    is indistinguishable from a probe that never ran, which is the #1691 failure
    shape. The detail keys — `nodes`, `reason`, the two run summaries — are written
    only when there is something to say, so an absent key means "nothing reported"
    and never "reported as nothing", the convention `review_findings` below uses
    for #1868.

    The cost keys are what #2042 added, and they are the row's answer to its own
    `skipped`: `seconds` is the whole probe and `lock_wait_s` how much of it was
    queueing behind the gate's `tests` rung, each run its seconds and file count,
    `excerpt` the pytest tail the pipe held on a kill. Those keys are what made
    #2042's three `ran=0` lands (#2040, #2027, #2038) readable; #4408 made the queue
    cost true for the skip the queue CAUSED, whose seeded 0.0 used to be dropped
    right here, so a LockHeld skip carries `lock_wait_s` non-zero and an absent key
    means no wait was MEASURED — never "the queue was free", the old misreading.

    The three parallelism keys are #2046. Since #2044 the probe decides its own
    worker count and re-asks a parallel failure serially before it may refuse
    anything, and `agreement` reports all of it (`vault_guards.py:717`, `:831`,
    `:844`) — but the projection dropped every one of those keys, so ledger row
    29142 (`ts` 2026-10-02T06:33:44Z, commit 88bab697) carries
    `candidate.failed=1, refuse=false` and states that the one failure was dismissed
    as load ONLY in its `reason` prose: a reader could not tell that row's parallel
    probe from a serial one, nor a flaker that survived the re-ask from a real
    refusal. `workers` is the count the proposed-vault run got (1 when the probe
    settled on serial, since `agreement` names the count before it decides),
    `parallel_retry` is the serial re-ask's own cost — `failed` is a node COUNT like
    the two run blocks beside it, and `workers` is 1 because the re-ask is serial by
    construction at `vault_guards.py:829`, which is the whole point of it — and
    `parallel_only_failures` names the nodes the re-ask cleared, capped at the same
    10 as `nodes` above with the true total beside it when the cap bites. A
    `parallel_retry` with `ran: 0` is the re-ask that answered nothing
    (`vault_guards.py:836-839`), which is why `parallel_only_failures` can be absent
    beside a present re-ask.

    The four #2383 keys are what a skip owes the reader of this file. `budget` is what
    the probe was ALLOWED, written beside the `seconds` it spent: the three
    `state=skipped, candidate.failed>0, ok=true` rows of 2026-10-06..10-07 carried only
    the spent half, so the shortfall they hit was readable only out of the number inside
    their `reason` prose. `budget_source` is carried ONLY on the fallback branch, because
    that is the branch that changes how every other number reads — a `budget` of 300.0
    that was measured to be 300.0 and a 300.0 that is the standing default because the
    ledger held no draw that reported are different statements about the box.

    What #5013 added is that same distinction as data rather than as prose, on every
    branch. `budget_origin` names the branch that granted the budget — `caller`,
    `fallback` or `derived` — and `budget_clamped` appears only when a derived grant was
    cut down at `PROBE_BUDGET_CEILING_S`. The need is measured, not argued: all 24
    guards-bearing `vault_land` rows in the trailing 4 MB of the live promotions ledger
    read `budget: 900.0` and 0 carried a `budget_source`, a clamp marker or a `retry_scope`
    (re-read 2026-12-10, across 42 draw blocks every one keyed `{ran, failed, seconds,
    workers}`), while the derivation the same day asked for 1165.6 s — 703.2 s parallel + 4
    x 115.6 s serial — against the 900.0 s granted: 265.6 s of measured need thrown away
    on every land with nothing on the row to say so, and `state.py`'s docstring the only
    place the clamp was written. The figure drifts with the rows the ledger holds (1176.7 s
    on 2026-12-08); what does not is that every row reads the ceiling. `retry_scope`
    (#5009's node-vs-file choice) and each re-ask block's `files` and `targets` join them
    for the same reason: the probe had already computed all three and the projection
    threw them away, so the row could not say how many arguments a draw named, and an
    84-node re-ask over 22 files read exactly like a 22-file one.
    `unadjudicated` names the node ids the probe watched fail and could not attribute,
    capped at the same 10 as `nodes` with the true total on `unadjudicated_count` beside
    it, and it appears only on a skip that DID reach a completed run: on a skip that
    never got one there was nothing seen to name, and `candidate` is absent there for the
    same reason. And each serial draw now carries the `seconds` it ran, which is the
    measurement `vault_guards.probe_budget` reads back off these very rows — no row ever
    wrote it, so no budget could be derived from measured cost before this.

    `heavy_rung_verdict` (#3718) is the marker for the skip a green result used to hide:
    a proposed-vault draw that ran zero tests, and since #5009 also a draw that ran
    thousands of nodes, SAW failures, and is committing without attributing them — which
    is why it arrives beside `unadjudicated_count`. Written by this one projection, so it
    reaches BOTH surfaces at once, the ledger row and the dict `land()` returns.
    """
    out: dict = {"state": guards.get("state", "skipped"),
                 "refuse": bool(guards.get("refuse"))}
    if guards.get("seconds") is not None:
        out["seconds"] = guards["seconds"]
    if guards.get("budget") is not None:
        # #2383 clause 5, and the reason `seconds` alone was never enough: the three
        # `state=skipped, candidate.failed>0, ok=true` rows of 2026-10-06..10-07 show
        # 240-292 s of elapsed against a budget that lived only inside the `reason`
        # prose, so "did this probe run out of room, or did it finish and shrug" had to
        # be read out of a sentence. Beside `seconds` it is one subtraction.
        out["budget"] = guards["budget"]
    if guards.get("budget_origin"):
        # #5013 clause 2, and the half the fallback-only branch below never carried: on
        # every branch, in one word, WHICH branch granted the figure above. Written by
        # `vault_guards.agreement` beside the budget itself, so a row with a `budget`
        # always has an origin to go with it — including a skip that launched nothing.
        # A short value and not `budget_source`'s sentence on purpose: the derived source
        # is ~300 characters of prose naming the ledger path and the arithmetic, and
        # copying it onto every row is the bloat that made the drop below the chosen
        # design. One word is the same information at a tenth the cost, and machine
        # readable, which the prose never was. Length-capped because it goes into a
        # JSONL row: the value is one of three words, and a cap is what keeps a caller
        # that passed something else from writing a paragraph into the ledger.
        out["budget_origin"] = str(guards["budget_origin"])[:16]
    if guards.get("budget_clamped") or "budget_derived" in guards:
        # #5013 clause 1. The ceiling binding a derived grant used to exist only inside
        # `budget_source`'s prose — which this function then declined to copy — so all 24
        # guards-bearing `vault_land` rows of the trailing 4 MB (re-read 2026-12-10) could
        # read `budget: 900.0` while the derivation measured the same day had asked for
        # 1165.6 s, and the 265.6 s loss was recorded
        # nowhere. Written only when true, so on a row written from here its absence says
        # the grant was not cut down; a row written before 2026-12-08 carries no marker
        # and no origin at all, which is why `budget_origin` is the discriminator to read
        # on the ledger's history, and this key or `budget_derived` only on its future.
        out.update(_budget_row_keys(guards))
    if str(guards.get("budget_source") or "").startswith("fallback"):
        # Only the fallback is named, because it is the case that changes how every
        # other number on the row reads: a `budget` of 300.0 that was DERIVED to be
        # 300.0 and a 300.0 that is the standing default because the ledger held no
        # measured draw cost are different statements about the box. The derived
        # source is prose about the ledger's own rows, which the ledger already holds —
        # and since #5013 the row does carry what of that distinction matters, as
        # `budget_origin`, so this prose is now the extra detail it always claimed to be
        # rather than the only trace of the branch.
        out["budget_source"] = guards["budget_source"]
    if guards.get("lock_wait_s"):
        out["lock_wait_s"] = guards["lock_wait_s"]
    if guards.get("workers") is not None:
        # A serial probe states `workers: 1` rather than dropping the key: absence
        # here means the probe never reached its worker decision (`vault_guards.py`
        # returns before :717 on a bad HEAD or an empty selection), which is a
        # different non-answer from "decided, and decided serial".
        out["workers"] = guards["workers"]
    if (cand := guards.get("candidate") or {}):
        out["candidate"] = {"ran": cand.get("ran", 0), "failed": len(cand.get("failed") or [])}
        out.update(_known_env_row_keys(cand))
        for k in ("seconds", "files"):
            if cand.get(k) is not None:
                out["candidate"][k] = cand[k]
    # `baseline` and `baseline_2` are the two draws of the pre-land side
    # (`vault_guards.BASELINE_DRAWS`): a refusal is only earned by a node that was
    # green on BOTH, so the row has to show both or it cannot be audited.
    for key in ("baseline", "baseline_2"):
        blk = guards.get(key) or {}
        if not blk:
            continue
        out[key] = {"ran": blk.get("ran", 0), "failed": len(blk.get("failed") or [])}
        for k in ("seconds", "files"):
            if blk.get(k) is not None:
                out[key][k] = blk[k]
    if guards.get("baseline_vault"):
        # The revert witness, on the row that reasons from it (#3033). The probe's
        # reason is a sentence about the PRE-LAND vault — "4 failing node(s) fail
        # against the pre-land vault too" — and the row carried what the two draws
        # counted while the fact that made the pre-land side a pre-land side (that
        # `baseline_vault` put these very paths back, and which of them had no HEAD
        # version and were deleted instead) stayed in the in-memory report. No
        # `guards` dict in the ledger's history ever carried the key, so #3029's row
        # could not be audited from the ledger at all: the reader had to re-run the
        # probe against the pre-land vault to find out the guard had not.
        out["baseline_vault"] = {
            "restored": list(guards["baseline_vault"].get("restored") or []),
            "removed": list(guards["baseline_vault"].get("removed") or [])}
    ack_row = guards.get("ack")
    if ack_row and (ack_row.get("requested") or ack_row.get("accepted")
                    or ack_row.get("unmatched")):
        # The attempt, what it bought, and what it could not buy — all three, because an
        # excuse that is only visible when it succeeds is indistinguishable from a probe
        # that quietly agreed. `unmatched` entries are the ones naming a path this land does
        # not declare: recorded, void, and readable on the row that was refused or landed.
        out["ack"] = {"requested": list(ack_row.get("requested") or []),
                      "accepted": list(ack_row.get("accepted") or []),
                      "unmatched": list(ack_row.get("unmatched") or [])}
    if guards.get("excused"):
        # Every node the ack spoke for, by id. This is the clause: an excused failure is
        # never silent, so a later reader of the ledger can see exactly which code-side
        # guard was told to move with the bytes, and go re-measure it.
        out["excused"] = list(guards["excused"])
    if guards.get("retry_scope"):
        # #5013 clause 3. Since #5009 the first serial re-ask may be drawn over the
        # failing NODE ids or over the FILES that contain them, and which of the two a
        # row's re-ask was decides how its `ran` reads: 77 nodes re-run one by one is a
        # cheap question, 22 WHOLE files re-run twice is the one that could not fit the
        # budget and let 185 of 185 landed rows commit anyway. `vault_guards` set the key
        # on every report that re-asked (`agreement`'s `report["retry_scope"]`) and no
        # projection ever copied it, so the two rows landed AFTER #5009 —
        # 2026-12-08T18:31:57Z item 5011 and 18:46:57Z item 5012 — both carried a
        # `parallel_retry` block and neither said at what scope it drew. Absent here means
        # the probe never re-asked, the same convention as the blocks below; a row that
        # re-asked always says which scope.
        out["retry_scope"] = str(guards["retry_scope"])[:16]
    # `parallel_retry` and `parallel_retry_2` are the two serial draws against the
    # proposed vault (`vault_guards.PROPOSED_DRAWS`). Written only when a draw ran,
    # so an absent key means the probe never re-asked and never "re-asked and
    # reported nothing" — the same convention as the two run blocks above. `note` stays
    # off the row on purpose: its content is already in `reason`, and the row is the
    # shape a clause put there, not a dump of the report.
    #
    # `files` no longer stays off, and that reversal is #5013 clause 4. It was dropped as
    # report detail, but the sentence the probe now puts in `reason` is a claim about
    # arguments — "84 failing node(s) name 22 file(s)" — and a reader holding the row
    # could not check it, because the row had neither denominator: the report carried
    # `files` and `_run_selection` had computed `targets` all along (`vault_guards.py:840`)
    # and both were discarded between the run and the ledger. The two pre-land blocks
    # beside these already carry `files`, so the re-ask blocks were the inconsistent half
    # of one measurement. With both, `targets != files` identifies a node-scoped draw from
    # the row alone — which is clause 3's `retry_scope` stated a second time, in the
    # numbers a cost question is actually asked in.
    #
    # `seconds` does not stay off, since #2383 clause 5. It is the only number that
    # separates the two shapes `ran: 0` otherwise shares — a draw that timed out with
    # the whole remainder spent (`seconds` ~= the run budget, the report's `note` says
    # `timed out`) from a draw that launched, collected nothing and returned in a
    # second — and it is the per-draw cost the probe's own budget is derived FROM
    # (`vault_guards.probe_budget` reads exactly this key off exactly these rows), so
    # while it was absent no budget could be derived from measured cost at all.
    for key in ("parallel_retry", "parallel_retry_2"):
        retry = guards.get(key)
        if not retry:
            continue
        out[key] = {"ran": retry.get("ran", 0),
                    "failed": len(retry.get("failed") or []),
                    "workers": retry.get("workers") or 1}
        for k in ("seconds", "files", "targets"):
            # `None`-checked, not truthy: a draw that named zero files or timed out at
            # `ran: 0` still reports its denominators, and `files: 0` is a measurement
            # while an absent key is the claim "this draw never ran".
            if retry.get(k) is not None:
                out[key][k] = retry[k]
    if guards.get("heavy_rung_verdict"):
        # #3718 clause 4. The row this key lands on is a SUCCESS row: `ok: true`, a
        # commit sha, and a heavy rung that ran zero tests — the shape that committed 85
        # times by 2026-11-02 while the caller got nothing but `ok`. It goes on the row
        # and into `land()`'s return (both are this one projection) because the
        # alternative was a refusal, which the ruling above forbids. Since #5009 the same
        # key rides on the OTHER hiding too — a draw that ran, SAW failures, and could not
        # attribute them — beside `unadjudicated_count` below, each shape worded so it says
        # which verdict is missing.
        out["heavy_rung_verdict"] = str(guards["heavy_rung_verdict"])[:400]
    if guards.get("unadjudicated") is not None:
        # #2383 clause 1. The probe reached a completed run, saw failures in it, and is
        # about to land anyway because it could not adjudicate them — which the row
        # used to record as a bare count under `candidate.failed`, indistinguishable
        # from the same count on a row that DID adjudicate them. The ids are what let a
        # later reader answer "which vault commits went out over a seen failure", and
        # first-seen order is the order the runs reported them, so the cap drops the
        # tail of that order rather than an alphabetical slice of it.
        out["unadjudicated"] = list(guards["unadjudicated"])[:10]
        out["unadjudicated_count"] = int(guards.get("unadjudicated_count")
                                        or len(guards["unadjudicated"]))
    for key, dismissed in (("parallel_only_failures", guards.get("parallel_only_failures")),
                           ("flake_only_failures", guards.get("flake_only_failures"))):
        # Both dismissal lists are the flake record a reader is told to search, so
        # both go on the row: one name is a number in the ledger, and a dismissal
        # that only exists in the report is indistinguishable from one that never
        # happened. `flake_only_failures` is #2283's second kind — a node that lost
        # some serial draws and won others, which is never a prose disagreement.
        if not dismissed:
            continue
        out[key] = list(dismissed)[:10]
        if len(dismissed) > 10:
            out[f"{key}_count"] = len(dismissed)
    # How many draws each side completed, and the seconds between the two vault
    # copies. Both are what a refusal's own sentence now claims, so both are on the
    # row: `proposed_runs`/`baseline_runs` say whether the A/B was a comparison or a
    # single observation, and `mirror_gap_s` is how far apart the two mirrors' bytes
    # actually were.
    if guards.get("pre_existing"):
        # Named here because these nodes are on NO other part of the row: they do
        # not refuse, so they never reach `nodes`, and without them a row that
        # judged a real host condition is indistinguishable from one that judged
        # nothing. Capped like the two dismissal lists above.
        out["pre_existing"] = list(guards["pre_existing"])[:10]
    for key in ("proposed_runs", "baseline_runs"):
        if guards.get(key) is not None:
            out[key] = int(guards[key])
    if guards.get("mirror_gap_s") is not None:
        out["mirror_gap_s"] = float(guards["mirror_gap_s"])
    if guards.get("nodes"):
        out["nodes"] = list(guards["nodes"])[:10]
    if guards.get("reason"):
        out["reason"] = str(guards["reason"])[:400]
    if guards.get("excerpt"):
        out["excerpt"] = str(guards["excerpt"])[-200:]
    return out


#: The head substring of every "staged nothing" refusal, and the reason the phrases
#: appended below are additions and never a replacement: `scripts/autoresearch/
#: promote.py` classifies a repeated rollback as `no_change: true` by matching this
#: text in the exception (`promote.py`'s `if "nothing to commit" in str(exc)`), so a
#: refusal that stopped carrying it would answer a re-requested undo as a failed one.
NOTHING_TO_COMMIT = "nothing to commit on those paths"


def _held_by_head(paths: list[str]) -> dict[str, str]:
    """`path -> short sha`, for the named paths HEAD's history already holds, where the
    sha is the commit that last committed that path: `git log -1 --format=%h -- <path>`.

    A land that stages nothing is not always a land that changed nothing. A concurrent
    job's pre-flight snapshot commits whatever is dirty at its instant — `vault-commit.sh
    ` with no pathspec, its documented whole-tree snapshot mode — and takes another
    job's in-flight file with it, under the OTHER job's `--author` and `Job:` trailer.
    The author's own land then answers "nothing to commit on those paths", which is true
    of the index and silent about who took the file. This is the lookup that makes that
    answer point at a sha a reader can go and read: since #1070/#1867 a swept commit
    discloses the paths it took in its own body, so the sha is the pointer to the
    disclosure.

    A path git has never committed yields NO entry — `git log` on it is empty — and
    naming a sha for it would send the next reader to a commit that does not exist
    (#2175 clause 4). A git error or a timeout is absence too, never a guess.
    """
    held: dict[str, str] = {}
    for rel in paths:
        try:
            r = _git("log", "-1", "--format=%h", "--", rel)
        except Exception:
            continue
        out = (r.stdout or "").strip()
        if r.returncode == 0 and out:
            held[rel] = out.splitlines()[0].strip()
    return held


def _no_change_refusal(norm: list[str], held: dict[str, str]) -> str:
    """The refusal text for "staged nothing", extended with the commits that already
    hold these paths. Says what the shas ARE and not which of the two readings applies:
    either this job wrote the content and somebody else's snapshot committed it, or
    there was no change to make, and the tree looks identical either way.
    """
    lacking = sorted(set(norm) - set(held))
    if not held:
        return (f"{NOTHING_TO_COMMIT}: the working tree matches HEAD for every named "
                f"path, and none of them has a commit in HEAD's history — {norm[:5]}. "
                "A path git has never committed is not someone else's taking; this "
                "land had nothing to write.")
    named = ", ".join(f"{rel} -> {held[rel]}" if rel in held else f"{rel} -> (none)"
                      for rel in sorted(norm))
    return (f"{NOTHING_TO_COMMIT}: the working tree matches HEAD for every named path, "
            f"and HEAD already holds them from these commits — {named[:600]}. If this "
            "job authored that content, a commit not its own took it: read that sha's "
            "body for its `unattributed dirty state` / LLOYD_JOB_WRITES disclosure "
            "(#2175)."
            + (f" With no commit named for it, and none invented: {lacking[:5]}."
               if lacking else ""))


#: #3988 clause 3 — what an abstaining `mixed` land writes beside the abstention, when
#: its own diff shows no code half. Observability and nothing else: a non-empty
#: `verdict_shortfall` refuses the land at the #2263 rail (`_vault_verdict_shortfall`,
#: consumed a few lines below the row), which is exactly why this goes on a key of its
#: own instead of joining that return — folded in there, it would have refused #3916's
#: witness commit, the land this item exists to make legible.
#:
#: Two readings, because the one fact ("this land changed no path under ~/lloyd") has
#: two causes and the row must not accuse where it cannot prove. The label is
#: contradicted only when nothing else in the ledger carries the code half either.
MIXED_MISLABEL_NOTE = (
    "MISLABEL WATCH (#3988): this `mixed`-surface land changed no path under ~/lloyd, "
    "and no gate row names any round the ledger names for this item — so the code half "
    "the label promises was never graded either, and the contract has now been read by "
    "neither grader (#3855's shape: five all-vault clauses, one vault path committed, "
    "`item_landed` naming no round at all). Observability only: this is NOT a verdict "
    "shortfall, and feeding it into `_vault_verdict_shortfall` would refuse every mixed "
    "vault land at the #2263 rail")
#: The same measured fact, with the accusation withdrawn because the ledger answers it.
MIXED_CODE_EVIDENCED_NOTE = (
    "NO CODE HALF IN THIS LAND (#3988): this `mixed`-surface land changed no path under "
    "~/lloyd, which is what a vault land always does; a gated round does name this "
    "item, so the label is not contradicted by this row")


def _item_surface(item_id: int) -> str:
    """The surface `confirmed_verdicts` holds for this item, `""` when it has none.

    Read here rather than passed in: `land()` is reached from MCP, from the CLI and
    from the finalizer report, and none of those carries the triage label."""
    from scripts.automod import backlog as B
    try:
        return str((B.confirmed_verdicts(S.LEDGER_PATH).get(int(item_id))
                    or {}).get("surface") or "").strip().lower()
    except Exception:                                    # noqa: BLE001
        # No surface, no note. An observability lookup that cannot read the ledger is
        # never a reason to refuse a land whose commit is already staged.
        return ""


def _item_gated_rounds(item_id: int) -> set[str]:
    """Rounds that were gated AND name this item.

    Two steps because the ledger splits the fact in two: `round_start` carries
    `item_id` and `round_id`, a `gate` row carries `round_id` and never the item. This
    is the join #3988's own re-measurement runs, and it is what distinguishes #3916
    (two `round_start` rows, zero gate rows — an intention, not a code half) from a
    mixed item whose code half really went through the gate.
    """
    try:
        events = S.read_events(S.LEDGER_PATH, 0)         # limit=0 is the whole file
    except Exception:                                    # noqa: BLE001
        return set()
    named: set[str] = set()
    for ev in events:
        try:
            if int(ev.get("item_id") or -1) == int(item_id) and ev.get("round_id"):
                named.add(str(ev["round_id"]))
        except (TypeError, ValueError):
            continue
    if not named:
        return set()
    return {str(ev.get("round_id")) for ev in events
            if ev.get("event") == "gate"} & named


def _mixed_mislabel_note(item_id: int, changed: list, kind: str) -> str:
    """What this abstaining land's own diff says about the `mixed` label. `""` if it
    has nothing to say.

    Three reads, no inference: the grader abstained — only an abstention is the row
    clause 3 describes, since a graded row already names the verdicts it reached; the
    recorded surface is `mixed`; and not one changed path is a file a round could
    commit under `~/lloyd`. Which of the two notes that fact earns is then read from
    the ledger. #3988's triage measured 214 items whose newest `vault_review` abstains
    on `mixed` and 4 of them with no gate row at all, so an unconditional accusation
    would land on 210 items whose code half did pass a gate — and an instrument that
    does that is not believed when #3855's shape shows up again.
    """
    from scripts.automod import backlog as B
    if kind != "skipped" or _item_surface(int(item_id)) != "mixed":
        return ""
    if any(B.names_landable_lloyd_path(p) for p in (changed or [])):
        return ""
    return (MIXED_CODE_EVIDENCED_NOTE if _item_gated_rounds(int(item_id))
            else MIXED_MISLABEL_NOTE)


def _vault_verdict_shortfall(item_id: int, kind: str, clauses: list,
                             landing_indices: list) -> str:
    """Why this item's newest vault review is NOT a verdict on its contract;
    `""` when it is one — a `pass` carrying a verdict row for every clause.

    #2263 clause 4. `land()` asks once the grader's retries are spent, and a
    non-empty answer refuses the land rather than committing `review: skipped`
    with `landing_clauses: []` — the row shape that let item 2260's vault change
    reach `main` at `ea9be106` with no verdict recorded at all, and then close on
    a self-report at 2026-10-06T01:37:55Z.

    Two cases have no answer, and neither is an abstention:

      * an item with no acceptance clauses has no contract to leave ungraded.
        Refusing there would refuse every land on an item nobody wrote clauses
        for, which is not what the review rung is for;
      * a NON-vault surface. `grade_vault` abstains by policy on a `code` or
        `mixed` item — its clauses are the code gate's — so a mixed item's vault
        half could never satisfy a vault verdict and its second land would be
        refused forever. `backlog.vault_review_outcome` reads a vault verdict for
        a `vault` item only, and this is the same boundary.

    An item whose triage line carried no surface at all is treated as vault,
    exactly as `grade_vault` treats it (`review.py`: `if surface and surface !=
    "vault"`): the label was made optional in #1984 and items predating it have
    none, and a gate that demanded the label would strand them.

    `landing_indices` counts as answered because `land()` grades those itself,
    from the commit's own file list, after this point — the question here is
    whether a verdict will exist for every clause, not whose verdict it is.
    """
    from scripts.automod import backlog as B, review as RV, state as ST
    try:
        contract = RV.item_contract(int(item_id))
        surface = str((B.confirmed_verdicts(ST.LEDGER_PATH).get(int(item_id))
                       or {}).get("surface") or "").strip().lower()
    except Exception:
        return ""
    n = len(contract.get("clauses") or [])
    if not n or (surface and surface != "vault"):
        return ""
    graded = {int(c.get("clause") or 0) for c in clauses if isinstance(c, dict)}
    graded |= {int(i) for i in (landing_indices or [])}
    gap = [i for i in range(1, n + 1) if i not in graded]
    if kind == "pass" and not gap:
        return ""
    bits = []
    if kind != "pass":
        bits.append(f"its newest vault review is {kind}, not pass")
    if gap:
        bits.append("no verdict for clause(s) " + ", ".join(str(i) for i in gap)
                    + f" of {n}")
    return "; ".join(bits)


def _witness_findings() -> list[str]:
    """What the #2381 witness rung has to say about the bytes this land certifies.

    The second write surface. #2381 installed the rung between staging and
    `git commit` in `scripts/util/vault-commit.sh`, which every nightly writer uses,
    and left this door un-rung — while this door is the busier of the two:
    `~/.local/state/lloyd-automod/promotions.jsonl` carries 59 `ok: true`
    `vault_land` rows since 2026-10-08, 33 of them staging `skills/` or
    `knowledge/`, and the one witnessed skill on this box (`§2a-ter curation`) came
    through here seven times `ok: true` with no witness key on any of them. The row
    that proves it is the one this item cites — `vault_land` 2026-10-08T17:24:20Z,
    item #2425, vault `5c6793be`, silent — after which the fixture drifted to
    18,554 B / 76 newlines against the copy's 17,272 B / 74, and the next morning's
    marked `live_vault` node went red as #2468. `[]` is the normal answer, and it is
    the answer that keeps this readable: one path in the whole vault has a fixture.

    Report-only, and it rides the returned dict rather than stdout. `land()` answers
    its caller with one JSON document — `agent_mcp/automod.py:946` hands the agent
    `json.dumps` of this dict, `main()` prints it — so a printed warning would corrupt
    the only channel the writer reads, and refusing would let one job's drift block
    every later land. Those are the wrapper's two reasons for not blocking, unchanged
    here, plus the one that decides the shape: re-freezing a witness is a reviewed
    act because of the byte pin, so the committing job is told to file a draft and is
    never given the edit.

    The rule is not restated. `witness_matches` decides what matches — the
    `skills/`+`knowledge/` segment test and the `tests/fixtures/*_witness_*.md`
    corpus, both unchanged here, which is why a staged `memory/` file sharing a
    witnessed basename stays silent — and `warning_line` words it, so the line in a
    ledger row is the line on a job's terminal. The bytes come from the rung's own
    `index_blobs`, read off the index because that is what this commit certifies; a
    worktree read would describe bytes this land never staged.

    A failure is a finding, not silence. The rung's `main()` prints
    `witness: CHECK FAILED` instead of exiting nonzero when the index cannot be read,
    and the analogue here is one line in this list, so a reader can tell "nothing
    matched" from "nothing could be read". A tripwire that goes quiet when its own
    input is missing is how #2381 sat unfound for two days.
    """
    try:
        from scripts.util import witness_fixture_findings as rung
        blobs = dict(rung.index_blobs(VAULT))
        lines: list[str] = []
        for rel, fixture in rung.witness_matches(sorted(blobs)):
            side = blobs.get(rel)
            if side is None or not fixture.is_file():
                continue                              # fixture moved out from under us
            lines.append(rung.warning_line(rel, fixture,
                                           rung.counts_of(fixture.read_bytes()),
                                           rung.counts_of(side)))
        return lines
    except Exception as exc:  # noqa: BLE001 — the land is not this check's to stop
        return [f"witness: CHECK FAILED ({type(exc).__name__}: {str(exc)[:200]})"]


def _land(paths: list[str], message: str, *, item_id: int | None = None,
         session_id: str | None = None, ack: list[str] | None = None) -> dict:
    """Validate these paths, commit exactly them on the vault's main, ledger it.

    `session_id` is the calling turn's session and it goes on the `vault_land`
    row. The tool handler writes it (`agent_mcp/automod.py`) from the session the
    harness stamped into the request's `_meta` — never from the caller's
    arguments — because `item_id` is optional at that boundary, and a landing
    whose row carries neither an item nor a session belongs to no one: the
    implement reconciler then reads a vault round that really landed as one that
    did not (`scripts/automod/backlog.py:round_landing_rows`).
    """
    norm = []
    for p in paths:
        n = spec.normalize(p)
        if n is None:
            raise VaultRoundError(f"not a safe vault-relative path: {p!r}")
        norm.append(n)
    if not norm:
        raise VaultRoundError("no paths given")
    if not (message or "").strip():
        raise VaultRoundError("a commit message is required")

    errors, buckets = validate(norm, session_id=session_id or '')
    if errors:
        # The rail that refused a landing has to be named on the row that records
        # the refusal (#2148). Until now the activation gate ran only *after*
        # validation passed, so a refusal of a rewritten skill named itself in
        # prose `errors` alone while the passing row carried the whole
        # `skill_gate` block — the ledger could not answer "which skill, on what",
        # which is precisely the question a refusal exists to answer. Computed
        # BEFORE `revert_paths`, and that order is the change: once the tree is
        # back at HEAD the same call reports "no regression", so a refusal row
        # written afterwards would state the absence of the thing it is refusing.
        # Recomputed here rather than threaded out of `validate()`, which keeps
        # the `(errors, buckets)` shape its other callers — this module's CLI and
        # the five test nodes in three other files — depend on. The body-line
        # ceiling is recomputed here for the same reason since #2158 flipped it
        # enforcing: after `revert_paths` the sampled skill is back at its
        # under-cap HEAD text (or deleted), so a row written afterwards would
        # carry no `skill_body` finding on the very refusal that measured one.
        refused_skill_gate = skill_activation_findings(norm)
        refused_skill_body = skill_body_findings(norm)
        undone = revert_paths(norm) if not buckets["denied"] else []
        S.append_event({"event": "vault_land", "ok": False, "item_id": item_id,
                        "paths": norm, "errors": errors[:10], "reverted": undone,
                        # The same rows, in the same shape, as the passing row
                        # below. No key at all when no touched path is a
                        # `skills/<slug>/SKILL.md`, so an absent key still means
                        # "no skill was in this batch" and never "nothing to see".
                        **({"skill_gate": refused_skill_gate} if refused_skill_gate else {}),
                        **({"skill_body": refused_skill_body} if refused_skill_body else {}),
                        **({"session_id": session_id} if session_id else {})})
        raise VaultRoundError("validation failed; the change was reverted: "
                              + "; ".join(errors[:5]))

    # Recorded on every landing, and now on a refusal too. These are the rows the
    # flip was ruled on — 137 of them, 0 would-refusals, over the nine days the
    # rail logged (#2148) — and the first thing to read when a real refusal comes.
    skill_gate = skill_activation_findings(norm)
    skill_body = skill_body_findings(norm)

    review = "skipped"
    # Always says WHICH abstention it was, and is None when nothing was abstained:
    # an item-bound land that the reviewer passed must not arrive explained by a
    # reviewer who was never consulted. #955's whole point is that a skip reason
    # has to be true, and a wrong one is worse than an absent one.
    review_reason: str | None = None
    # A land with no item never reaches the second reader at all — there is no
    # contract to grade — which is a different fact from "a grader was asked and
    # could not answer". `scripts/autoresearch/promote.py` and this module's CLI
    # land here, and until #955 both shared the single word `skipped` with a
    # grader outage.
    if item_id is None:
        review_reason = ("no item bound: the second reader has no contract to grade, "
                         "so it was not consulted (module CLI, autoresearch promote)")
    clauses: list[dict] = []
    landing: set[int] = set()
    # What the reviewer said about a round it did NOT refuse. A seam the policy
    # makes advisory lands here, and this is the only surface a passing round's
    # finding ever reaches: a refusal writes `findings` on its own row and then
    # reverts, so without this field the advisory sentence is discarded at the
    # point it first matters (#1868 clause 4 — a seam that no longer blocks has to
    # survive the pass as a post-landing check, or making it advisory is the same
    # as deleting the rail). `review_findings`, not `findings`: on a `skipped` the
    # grader's findings slot holds the skip reason, which `review_reason` already
    # carries, and one field meaning two things is what that field was fixed for.
    # Empty findings write no key, so an absent key means "nothing reported" and
    # never "reported as nothing".
    review_findings: str = ""
    if item_id is not None:
        # Which grading of this round this is, computed BEFORE the grader runs.
        # `_vault_review_attempts` counts this item's prior blocking reviews, and
        # the grader has to decide the seam on the same number the refusal row
        # would carry — a round on its second attempt decided as attempt 1 is how
        # #1621 was refused twice under a policy that permits neither (#1868).
        attempts = _vault_review_attempts(int(item_id)) + 1
        # `review_usage` (#2459) is this landing's own dict, handed down to the
        # grader: only a `GRADER_FAILURE_KINDS` kind puts counts in it, so a
        # `pass`/`retry`/`unsound`/outage row keeps the keys it has today.
        review_usage: dict = {}
        kind, findings, clauses = _vault_review(norm, int(item_id), attempts,
                                                usage_out=review_usage)
        from scripts.automod import review as _RV
        review = kind
        # The grader marks the clauses it refused to grade because they are about
        # this commit; the contract read is the belt to that brace, for the
        # skipped path where no rows come back to be marked.
        landing = {int(c["clause"]) for c in clauses if c.get("subject") == "landing"}
        landing |= set(_landing_clause_indices(int(item_id)))
        if kind == "skipped":
            review_reason = findings
        elif kind == "pass":
            # A refusal never gets here (it raises, and its own row carries the
            # text), and a `skipped` puts the skip REASON in that slot, which
            # `review_reason` already carries — so this is only ever a pass's
            # advisories.
            review_findings = findings
        if kind in ("retry", "unsound"):
            final = kind == "unsound" or attempts >= VAULT_REVIEW_MAX
            # First refusal: the edits stay in place so the model can fix them
            # and land again. Second, or an unsound premise: revert, with the
            # text in the event so the re-offer carries what was attempted —
            # and so the nightly vault-commit sweep cannot land it under
            # someone else's commit.
            undone = revert_paths(norm) if final else []
            S.append_event({"event": "vault_review", "item_id": item_id, "paths": norm,
                            "kind": kind, "blocking": True, "attempt": attempts,
                            "findings": findings[:2000], "reverted": undone,
                            # #1987: the refused clause in structured form, the
                            # same rows the non-blocking append below writes.
                            # Without it `met` was the only verdict any vault
                            # row could carry, and a refusal named its clause
                            # in prose alone. No `round_id`: a vault landing
                            # has no round.
                            "clauses": clauses,
                            "review_premise_unsound": kind == "unsound",
                            "review_retry": kind == "retry"})
            raise VaultRoundError(
                ("review: premise unsound — " if kind == "unsound" else
                 f"review sent it back ({attempts}/{VAULT_REVIEW_MAX}): ") + findings[:800]
                + ("; the edits were reverted" if undone else "; the edits are still in place — fix and land again"))
        # #2421: the transport fault, charged to the transport. Nothing below this
        # branch may run for it: no attempt spent, no revert, and — the half the
        # ledger shows was missing — no commit. Before this, `finalizer failed:
        # ReadTimeout` arrived as `kind: skipped`, `blocking: false`, fell through to
        # `_git("commit", …)` and wrote `vault_land ok: true` with `landing_clauses:
        # []` beside an ungraded contract (route witnessed by rows 21817→21825, where
        # the same fall-through was legitimate because THAT skip was the mixed-surface
        # abstention), while the item's second such row reverted a verified edit.
        if kind == _RV.GRADER_OUTAGE:
            streak = _vault_review_outages(int(item_id))
            final = streak >= GRADER_OUTAGE_MAX
            S.append_event({"event": "vault_review", "item_id": item_id, "paths": norm,
                            "kind": kind, "blocking": False, "attempt": attempts,
                            "findings": findings[:2000], "reverted": [],
                            "clauses": [], "grader_outage": True,
                            "grader_outage_streak": streak + 1,
                            "review_reason": findings[:600]})
            if final:
                S.append_event({"event": "vault_land", "ok": False, "item_id": item_id,
                                "paths": norm,
                                "errors": [f"vault review: grader unreachable "
                                           f"{streak + 1} times running: {findings[:200]}"],
                                # NOT reverted: an outage is not a verdict on the
                                # diff, and destroying the bytes the transport could
                                # not judge is the exact loss this branch exists to
                                # stop. The refusal is the record; the edit stays for
                                # the next implement turn, or for a person.
                                "reverted": [], "review": kind,
                                "review_reason": findings[:600],
                                "review_clauses": [], "landing_clauses": []})
            raise VaultRoundError(
                f"review: grader could not be reached ({streak + 1}/{GRADER_OUTAGE_MAX} "
                f"consecutive outages, attempt {attempts} unspent): {findings[:600]}"
                + ("; the land is refused until the grader answers, and the edits are "
                   "still in place — nothing was committed or reverted"
                   if final else
                   "; the edits are still in place — nothing was committed or reverted, "
                   "and this item spent no review attempt"))
        # #2263: `diverged` and `incomplete` are the two ways the grader was
        # asked and produced no grading OF THIS CONTRACT at all, and they are
        # blocking from the FIRST attempt — where `retry`/`unsound` only go
        # blocking on the second, because those name a defect an author can fix
        # and these name a grading that does not exist. #2240 capped every string
        # leaf the schema admits and the 6-clause vault grading still ran past the
        # 8192-token completion (`harness.finalizer.max_tokens`); what it recorded
        # each time was `kind: skipped` with `blocking: false` (item 2260 at
        # 2026-10-06T01:31:39Z, 2287 at 2026-10-06T13:39:20Z, 2325 at
        # 2026-10-07T02:59:59Z), which the land then wrote up as a clean review.
        if kind in _RV.GRADER_FAILURE_KINDS:
            final = attempts >= VAULT_REVIEW_MAX
            undone = revert_paths(norm) if final else []
            S.append_event({**_usage_fields(review_usage),
                            "event": "vault_review", "item_id": item_id, "paths": norm,
                            "kind": kind, "blocking": True, "attempt": attempts,
                            "findings": findings[:2000], "reverted": undone,
                            "clauses": clauses, "review_grader_failed": True,
                            "review_reason": findings[:600]})
            if final:
                S.append_event({**_usage_fields(review_usage),
                                "event": "vault_land", "ok": False, "item_id": item_id,
                                "paths": norm, "errors": [f"vault review: {kind}"],
                                "reverted": undone, "review": kind,
                                "review_reason": findings[:600],
                                "review_clauses": [], "landing_clauses": []})
            # #2341: the non-final sentence used to end "land again, whose next
            # attempt grades the contract in smaller pieces" while nothing about the
            # chunking was attempt-dependent — every re-plan lives inside one
            # `grade_vault` call, so the instruction reproduced the identical
            # 3-clause chunk that had just spent the previous attempt (item #2335's
            # two rows both name "clause(s) 1, 2, 3 (call 1 of 2)"). The shrinking
            # now happens before this row is ever written, and `findings` above names
            # the clause indices left ungraded and the per-call size reached. What
            # remains is the only promise this route can keep: the edits stand.
            raise VaultRoundError(
                f"review: grader could not grade the contract ({attempts}/"
                f"{VAULT_REVIEW_MAX}): {findings[:800]}"
                + ("; the edits were reverted" if undone
                   else "; the edits are still in place — land again"))
        # #2263 clause 4: once the retries are spent, an item-bound land needs a
        # verdict, not a land row. `review: skipped` with `landing_clauses: []`
        # used to be committable, and `backlog.vault_review_outcome` correctly
        # refuses to judge it — which left the implementing turn's own self-report
        # as the only record that the acceptance clauses were ever examined. That
        # is how #2260 (`acceptance: met, clause_outcomes: []`) and #2325
        # (five self-reported clauses beside a `skipped` grader row) both reached
        # `status: done`.
        shortfall = (_vault_verdict_shortfall(int(item_id), kind, clauses, list(landing))
                     if attempts >= VAULT_REVIEW_MAX else "")
        # #3988 clause 3: beside the abstention, when the land's own diff shows no
        # code half, the row says the label is the suspect. `review_reason` keeps the
        # grader's sentence first and verbatim — the reader must still be able to tell
        # an abstention from a verdict at a glance — and the note is a second key, so
        # nothing here can be mistaken for a shortfall (#2263, clause 4).
        mislabel = _mixed_mislabel_note(int(item_id), norm, kind)
        reason = findings[:600] if kind == "skipped" else ""
        # Every non-blocking outcome is recorded, an abstention included: before
        # #955 the reason for a skip was discarded here and the only trace was
        # the bare word `skipped` on the landing, which could not distinguish
        # "not consulted" from "the grader 503'd".
        S.append_event({"event": "vault_review", "item_id": item_id, "paths": norm,
                        "kind": kind, "blocking": False, "findings": findings[:600],
                        "verdict_shortfall": shortfall,
                        "review_reason": (f"{reason} — {mislabel}" if mislabel else reason),
                        "clauses": clauses,
                        **({"mixed_no_code": mislabel} if mislabel else {}),
                        **({"verdict_shortfall": shortfall} if shortfall else {})})
        if shortfall:
            undone = revert_paths(norm)
            S.append_event({"event": "vault_land", "ok": False, "item_id": item_id,
                            "paths": norm, "errors": [f"vault review: {shortfall}"[:300]],
                            "reverted": undone, "review": kind,
                            "review_reason": shortfall[:600],
                            "review_clauses": [], "landing_clauses": []})
            raise VaultRoundError(
                f"review never graded this item's contract ({shortfall}); the review retries "
                f"are spent, so the edits were reverted and the land is refused rather than "
                f"committed with review: {kind} and no clause verdicts")

    # #2036: does the code tree's own vault-reading selection still agree with the
    # vault as proposed? Validation above proves the prose PARSES, and that is its
    # ceiling — a sentence that parses perfectly can state a count the code does
    # not have, and then the live tree's guards start demanding code that has not
    # landed: #1975's prose land moved the retention skill to "thirteen" stores
    # while `scripts/groundskeeper/retention-sweep.py` still printed twelve, and
    # `tests/test_retention_sweep.py` has been red on every later round's base
    # probe since. Neither rung could see it, because each is blind to the half it
    # does not own — the code gate's diff never contains the vault, and
    # `review.grade_vault` abstains on a `mixed` surface at review.py:1433 for the
    # #551 reason. So this check is consistency-scoped and never surface-scoped: a
    # `mixed` item's vault land and a plain `vault` land run the identical probe,
    # and the review-rung skip exempts the land from nothing.
    #
    # It sits after validation and after the reviewer — the cheap rails first, the
    # ~70 s subprocess last — and before the commit, which is the only point that
    # can still leave the vault where it was. A probe that cannot judge does NOT
    # refuse: it records why and proceeds, the same shape as the reviewer's
    # abstention above, because holding the vault route hostage to a subprocess it
    # does not own is worse than the hole being closed. Silence is what is not
    # allowed: the report, with its denominator, goes on the row whatever it says.
    # `ack` is the one excuse this route has, and it is passed THROUGH rather than
    # interpreted here: `accepted_ack` decides which entries speak for this land, and
    # `excused_ids` decides which nodes they speak for. What is deliberately NOT passed is
    # `live_root` — the probe keeps judging HEAD's code, which is the hole #2036 closed, and a
    # caller that could point it at a candidate tree could make any land agree with itself.
    # An unacknowledged land makes byte-identically the call it made before this parameter
    # existed — `tests/test_automod_vault_round.py::
    # test_the_code_agreement_call_carries_no_surface_and_no_item` pins that keyword set as
    # exactly {"paths"}, and it should keep failing for anything that leaks into the probe.
    guards = VG.agreement(paths=list(norm), message=message.strip(),
                          **({"ack": [str(a) for a in ack]} if ack else {}))
    if guards.get("refuse"):
        undone = revert_paths(list(norm))
        S.append_event({"event": "vault_land", "ok": False, "item_id": item_id,
                        "session_id": session_id or "", "paths": norm,
                        "validated": list(norm),
                        "errors": [VG.refusal_text(guards)],
                        "reverted": undone,
                        "review": "skipped",
                        "review_reason": "code agreement refused the land",
                        "guards": _guards_row(guards)})
        raise VaultRoundError("code agreement failed; the change was reverted: "
                              + VG.refusal_text(guards)[:1200])

    _ensure_main()
    # Never `git add -A --` with an empty pathspec: that stages the whole vault.
    stage = _stageable(norm)
    if stage:
        add = _git("add", "-A", "--", *stage)
        if add.returncode != 0:
            raise VaultRoundError(f"git add failed: {add.stderr.strip()[:300]}")
    # #3236: a live SQLite store's companion files never enter THIS commit either.
    # The other door got its rung in the same change, because this function has its
    # own `git add` and its own `git commit` and never calls `vault-commit.sh`, and
    # #2468 is what guarding one of two doors and calling it coverage costs. The
    # rule is not restated here: `scripts/util/sqlite_sidecar_findings.py` is the
    # one matcher both doors read, keyed on the companion suffixes (`-wal`, `-shm`,
    # `-journal`) and never on `*.db` / `*.sqlite` / `*.sqlite3`, because a witness
    # copy of a store's PRIMARY is exactly what a land is often asked to archive
    # (33 of them are tracked under `backlog/data/`, and #3223 asked for a 34th on
    # this very item's sibling). The read is the INDEX, not `.gitignore`: the
    # `backlog/data/*.db-wal` pair #3230 shipped has no journal pattern, does not
    # reach a primary outside `backlog/data/` (`knowledge/graph.db`), and has no
    # authority at all over a path some other writer already force-added.
    #
    # Refuse-and-report, never refuse-and-abort, on the ruling
    # `vault-commit.sh:481-488` records (`:412-419` before this item's own wrapper
    # rung moved it): this vault is one shared tree, so one caller's
    # stray WAL must not strand another's note. The companion comes out of the index
    # with `git reset -q --`, which leaves its bytes on disk — deleting the WAL of a
    # store that has it open would be the corruption this guard exists to prevent.
    # Placement is load-bearing in both directions: it is after the `git add` so a
    # companion the caller NAMED is already in the index by the time it is read, and
    # before the `--cached --quiet` no-change check below so that check sees the
    # shrunken index and a land asked for nothing but a WAL takes the existing
    # ledgered `ok: False` refusal instead of reaching `git commit` with nothing
    # staged. It is also before `_witness_findings()`, whose `index_blobs` reads the
    # same index: the refused path is not in it, which is the correct answer.
    sidecars = SCF.refuse_staged(str(VAULT), norm)
    # One formatted line per companion, used three times: printed here, folded into
    # the no-change refusal below, and named in the ok row's reason. Formatting it
    # once is what keeps the stderr a caller reads and the ledger a week later from
    # disagreeing about what was refused.
    refused_reasons = [SCF.refusal_line(rec["path"], str(VAULT)) for rec in sidecars]
    for line in refused_reasons:
        # `land()` otherwise returns dicts and raises; the refusal is the one thing
        # it says out loud, because a caller reading only its dict sees the path
        # missing from `committed` with no reason attached. The ledger row below
        # carries the same list, and a tool response is not a log.
        print(line, file=sys.stderr, flush=True)
    refused = [rec["path"] for rec in sidecars]
    if _git("diff", "--cached", "--quiet").returncode == 0:
        # Every other refusal on this path — validation, code agreement — writes an
        # `ok: False` row before it raises, and this one wrote nothing at all: the
        # three refusals task-83 hit on 2026-10-04 survive only in its run record, and
        # of the twelve `vault_land` rows dated that day in promotions.jsonl every one
        # is `ok: true`. A land that committed nothing is now findable in the ledger
        # like any other, naming the paths, the refusal and the sha(s) it resolved to
        # (#2175 clause 3).
        held = _held_by_head(norm)
        text = _no_change_refusal(norm, held)
        if refused:
            # The #2175 sentence explains a path that EQUALS HEAD; it does not
            # explain a path this function pulled out of the index on purpose, and a
            # caller handed only that sentence would go looking for a stale copy of
            # its own file. The refusal line — path, primary store, the `git rm
            # --cached` that would untrack it — leads, because it is the actionable
            # half, and the #2175 text follows unchanged for the paths it does
            # explain.
            text = " | ".join([*refused_reasons, text])
        # #4417: this row used to hard-code `review: "skipped"`. On an item-bound land
        # that word asserts, in the one field a later reader greps, that the contract
        # was never graded — while the `vault_review kind=pass` row for the SAME item
        # and the SAME paths sits above it in the ledger. `land()` reviews before it
        # commits, so by this guard the verdict is already a local of this frame
        # (`review`, `clauses` above) and a `pass` has fallen straight through to here.
        # Live witness: 46 refusal rows booked `skipped` under a passing review in
        # `promotions.jsonl` since 2026-11-01. Item #4270 is the sharpest pair, and its
        # triage reads it as one call — same `session_id`, same two paths:
        # `2026-11-20T10:00:25Z vault_review kind=pass` with five `met` clauses, then
        # `2026-11-20T10:05:28Z vault_land ok=false review='skipped'` with no
        # `review_clauses` key. #4270's implement round read the land row alone,
        # concluded no verdict was obtainable, reported all five clauses `deferred` —
        # and only `not_met` is exempt in the #2691/#3186 rescue, so an item whose
        # grader had marked every clause `met` was parked in `owed`. #955's rule is the
        # standard: a skip reason has to be true, and a wrong one is worse than an
        # absent one.
        #
        # Nothing downstream moves. `backlog.held_by_head_landing` takes its grading
        # from the `vault_review` event and says so in its own docstring, and
        # `vault_review_outcome` reads per-clause rows off an **ok** land row keyed by
        # commit (`scripts/automod/backlog.py:4453-4455`), so a row with no commit
        # never reaches it. This is instrument accuracy, not a rescue.
        graded = clauses if review == "pass" else []
        S.append_event({"event": "vault_land", "ok": False, "item_id": item_id,
                        "paths": norm, "errors": [text],
                        # `commit` stays absent: this land made no commit. What HEAD
                        # holds is in `held_by`, keyed path -> sha, so a reader cannot
                        # mistake someone else's sha for this land's output.
                        "held_by": held,
                        # Named separately because a land that staged NOTHING after
                        # #3236 refused its only path reads differently from one whose
                        # bytes merely equal HEAD: the caller has to be told the path
                        # was refused, not that it was unchanged.
                        **({"sidecar_refusals": refused} if refused else {}),
                        "review": review,
                        # The grader's own rows — the very ones the `ok=true` row below
                        # writes for the same grading, minus the landing splice, which
                        # needs the sha this land never made: a clause about the commit
                        # keeps the reviewer's verdict rather than an invented one. An
                        # empty list writes no key, so an absent key means "no clause
                        # rows here" and never "graded as nothing".
                        **({"review_clauses": graded} if graded else {}),
                        # Only a genuine abstention is explained. The old sentence
                        # explains why the LAND refused — nothing staged, or the
                        # sidecars on `sidecar_refusals` — which is true of this row and
                        # no property of a grader; beside `review: pass` it would be a
                        # new false field of exactly the kind #955 forbids. It already
                        # rides in `errors[0]`, and the caller is handed it as the raise.
                        **({"review_reason": review_reason} if review_reason else {}),
                        **({"session_id": session_id} if session_id else {})})
        raise VaultRoundError(text)
    # #3589: a loaded memory line this landing removes with its ledger row still live.
    # The matcher is `scripts/util/ledger_strand_findings.py`, the same module
    # `scripts/util/vault-commit.sh` runs at its own pre-flight — one rule, two doors,
    # because this door has its own `git add` and its own `git commit` and never calls
    # the wrapper, and `085f714b` (dream #47, the commit that stranded seven rows) is
    # the landing-shaped commit a bash-only rung would have waved through.
    #
    # Here, and not further down: the witness block below prints "landed <sha>" text
    # before the commit exists (#2381), so refusing after it would leave a witness
    # claiming a landing this function then refused.
    #
    # NOTHING is reverted, which is the one place this door's refusal shape departs
    # from the validation and code-agreement refusals above. Those refuse a change that
    # is wrong; this refuses an INCOMPLETE one — the index edit is what the caller
    # wants, the ledger disposition is what it is missing — and `revert_paths` would
    # check HEAD out over the caller's own work to make a point it cannot repair. The
    # tree is left exactly as found so adding the row's disposition to the same batch
    # is the whole fix.
    strand_lines, strand_unread = LSF.findings(VAULT)
    # #3818: the report-only census of loaded lines this landing ADDS with no ledger row.
    # Printed here, in the same order the bash door prints it (`main` prints the census to
    # stderr before the refusal block), and for the same reason at both doors: the two
    # doors differ in everything else about how they commit — one is bash exec'ing a
    # subprocess, this one is in-process with its own `git add` — so a report that appeared
    # at only one of them would read as a property of the door rather than of the rule.
    # It NEVER changes the verdict: no list here is refused, nothing is raised, and the
    # REQUIRE-a-row question stays the open #3543/#3539 ruling the census exists to
    # illuminate rather than pre-empt.
    census_text, census_unread = LSF.census_report(VAULT)
    if census_text:
        print(census_text, file=sys.stderr, flush=True)
    elif census_unread:
        print(f"vault_round.py: {census_unread}", file=sys.stderr, flush=True)
    if strand_unread:
        # Said out loud rather than read as clean: a strand check that could not run is
        # the same blindness `status()`'s printed count already was, and this door
        # commits anyway only because the alternative is a landing that cannot land
        # because its own instrument is missing.
        print(f"vault_round.py: {strand_unread} — landing without it", file=sys.stderr,
              flush=True)
    if strand_lines:
        for line in strand_lines:
            print(line, file=sys.stderr, flush=True)
        S.append_event({"event": "vault_land", "ok": False, "item_id": item_id,
                        "paths": norm, "errors": strand_lines[:10],
                        # Distinct from `sidecar_refusals` above, which names PATHS
                        # this function pulled out of the index. These are anchors this
                        # landing would strand, and no path was touched.
                        "strand_refusals": strand_lines[:10],
                        "reverted": [],
                        "review": "skipped",
                        "review_reason": "ledger strand: a loaded memory line is "
                                         "removed with its ledger row still live "
                                         "(#3589, disposition per #2415)",
                        **({"session_id": session_id} if session_id else {})})
        raise VaultRoundError(" | ".join(strand_lines))
    # #3545: a topic file THIS landing adds that nothing links. The matcher is
    # `scripts/util/orphan_topic_findings.py`, the same module the bash door runs at its
    # own pre-flight — one rule, two doors, because this function has its own `git add`
    # and its own `git commit` and never calls the wrapper, and `automod_vault_land` is
    # the door a round's finalizer and a nightly knowledge write actually reach. A guard
    # on one of two write surfaces is not a guard (#2468); the #3589 strand rung above
    # is the precedent for the shape, and so is its placement: before the witness block
    # prints "landed <sha>" text for a commit this function then refused.
    #
    # NOTHING is reverted, for the #3589 reason stated above: this refuses an INCOMPLETE
    # commit — the topic file is the caller's work, the hook line is what it is missing —
    # and `revert_paths` would check HEAD over the writer's own note to make a point it
    # cannot repair. The paths ARE pulled out of the index below, which is the one thing
    # the strand rung above deliberately does not do: a strand is a modification of a
    # file the next commit fixes anyway, whereas a staged ADD left in the index becomes
    # the NEXT commit's add (`git commit` commits the index, not the pathspec), and a
    # refusal that only raised would hand this rail's refusal to whichever job lands
    # next, refusing it for a file it never wrote. The bytes are untouched, so
    # re-staging the note with its hook line is the whole remedy.
    orphan_records, orphan_lines, orphan_unread = OTF.findings(VAULT)
    if orphan_unread:
        # Said out loud rather than read as clean, exactly as the strand rung does it: a
        # check that could not run is the same blindness the validator's printed count
        # already was, and this door commits anyway only because the alternative is a
        # landing that cannot land because its own instrument is missing.
        print(f"vault_round.py: {orphan_unread} — landing without it", file=sys.stderr,
              flush=True)
    if orphan_lines:
        for line in orphan_lines:
            print(line, file=sys.stderr, flush=True)
        orphan_paths = [rec["path"] for rec in orphan_records]
        _git("reset", "-q", "--", *orphan_paths)
        S.append_event({"event": "vault_land", "ok": False, "item_id": item_id,
                        "paths": norm, "errors": orphan_lines[:10],
                        # Keyed by PATH, unlike `strand_refusals` above which keys by
                        # anchor: what this rail refuses is a file, and the caller has to
                        # be able to grep its own path out of the ledger row.
                        "orphan_topic_refusals": orphan_paths,
                        "reverted": [],
                        "review": "skipped",
                        "review_reason": "orphan topic file: a topic file is added under "
                                         "lloyd/memory/ with no staged lloyd/MEMORY.md "
                                         "line and no disposition row (#3545)",
                        **({"session_id": session_id} if session_id else {})})
        raise VaultRoundError(" | ".join(orphan_lines))
    # The #4069 skill clock-literal rung. Placed HERE, with the other index-reading
    # rungs — after the `git add` above and before the commit below — because
    # `STF.findings` reads `git diff --cached` and `git show :<path>`, and `validate()`
    # ran before anything was staged: a rung wired there would have answered `[]` at
    # every land, which is the worst shape a check can have, a green that has never
    # looked at a byte.
    #
    # `paths` is deliberately NOT an argument here, whatever the shape of the caller's
    # list suggests. `land()`'s commit carries no pathspec, so the index IS what ships,
    # and the matcher's own scope (every `.md` under `skills/`, dot-dirs excluded) judges
    # exactly that content. A file this round never staged is not in `git diff --cached`
    # and is not judged, so dirty-unstaged skill files cannot wedge this land.
    #
    # And it is DIFF-relative, which is what made it safe to open this door while a
    # violation was live in the vault: `skills/nightly-reflection-knowledge-write/`
    # `step-1-and-commit-detail.md` line 110 carried one until vault 8dc107f44 swept it on
    # 2026-11-22 (#4516). The 2026-11-11 owed-check ruling against widening
    # `skill_timezone_errors` — whole-body, above — to detail files was conditioned on
    # that line; the condition expired with it, and #4069's shape stands as shipped. The
    # diff-relative rule still holds: a line this commit did not write is context and is
    # not refused, and the matcher names any remedy in its own words below.
    clock_records, clock_lines, clock_unread = STF.findings(VAULT)
    if clock_unread:
        # Said out loud, exactly as the strand and orphan rungs say theirs. This door
        # commits anyway: a landing blocked by its own missing instrument is the failure
        # mode each of `SCF`, `LSF` and `OTF` documents, and the matcher's own exit code
        # for this state is 3 — never 0, because a blind read is not a clean read, and
        # never 1, because that is the code a real refusal answers to.
        print(f"vault_round.py: {clock_unread} — landing without it", file=sys.stderr,
              flush=True)
    if clock_lines:
        for line in clock_lines:
            print(line, file=sys.stderr, flush=True)
        clock_paths = sorted({r["path"] for r in clock_records})
        _git("reset", "-q", "--", *clock_paths)
        clock_head = (
            f"SKILL CLOCK LITERAL REFUSED: {len(clock_lines)} added line(s) in "
            f"{len(clock_paths)} file(s) state a clock in the wrong zone, in "
            f"{', '.join(clock_paths[:3])}{' (and more)' if len(clock_paths) > 3 else ''}. "
            "The matcher's line for each follows, and its patterns are "
            "scripts/skill_timezone.py's alone — this module states none of them. "
            "Fix the named line in place and re-land. #3820/#3881/#4069")
        S.append_event({"event": "vault_land", "ok": False, "item_id": item_id,
                        "paths": norm, "errors": [clock_head] + clock_lines[:10],
                        # Keyed by PATH like `orphan_topic_refusals`: what this rail
                        # refuses is a file, and the caller has to be able to grep its
                        # own path out of the row. The per-line findings ride along so
                        # the durable row carries the line numbers too — this door's
                        # stderr goes wherever the caller's does, and for an autonomy
                        # task that is one run record.
                        "skill_clock_refusals": clock_paths,
                        "skill_clock_findings": clock_records[:10],
                        "reverted": [],
                        "review": "skipped",
                        "review_reason": "skill clock literal: a .md under skills/ is "
                                         "added or modified with a line whose template "
                                         "states a clock in the wrong zone (#4069)",
                        **({"session_id": session_id} if session_id else {})})
        raise VaultRoundError(" | ".join([clock_head] + clock_lines))
    # The #2381 witness rung, on the door #2381 did not rung it on (#2520). Exactly
    # here, and not a line later: `index_blobs` reads `git diff --cached`, and the
    # index still holds these bytes only until the commit moves HEAD under it. The
    # result can only ever be text — nothing between this and `_git("commit")` reads
    # it to decide anything, and a refusal here would be the hard gate the item rules
    # out — so the landing commits whatever it says.
    witness = _witness_findings()
    commit = _git("commit", "-q", "-m", message.strip())
    if commit.returncode != 0:
        _git("reset", "-q", "--", *norm)
        raise VaultRoundError(f"git commit failed: {(commit.stdout + commit.stderr).strip()[:300]}")
    sha = _git("rev-parse", "HEAD").stdout.strip()
    # A clause about the landing is graded here, from the sha, and nowhere else:
    # `land()` reviews before it commits, so no diff can satisfy such a clause at
    # grading time and #425/#502 each died on attempt 2 for exactly that. The
    # verdict is DERIVED, not asserted: the commit's own file list is compared
    # against the paths the clause names, so a landing that silently dropped one
    # of them — a path identical to HEAD, a path someone else had staged away —
    # comes back `unmet`. "Always met" would be the same unevidenceable claim the
    # reviewer was refused for making.
    committed = _committed_paths(sha)
    missing = sorted(set(norm) - committed)
    landing_verdict = "met" if not missing else "unmet"
    # A refused sidecar is a path this land was asked for and did NOT commit, so it
    # lands in `missing` and the verdict is `unmet` — which is the derived answer,
    # not a bug: a clause that names a WAL is a clause asking for a WAL. The note
    # says WHY, because `missing` alone reads as "the diff silently dropped it", and
    # #425's whole lesson was that this note has to distinguish the two.
    landing_note = (f"named paths not in this commit: {', '.join(missing[:5])}"
                    if missing else "")
    if missing and refused:
        landed_refusals = sorted(set(refused) & set(missing))
        if landed_refusals:
            landing_note += (" — refused as SQLite sidecar(s); the primary store "
                             "stays commit-able, the companion is not")
    landing_rows = [{"clause": i, "verdict": landing_verdict, "commit": sha,
                     **({"note": landing_note} if missing else {})}
                    for i in sorted(landing)]
    # `review_clauses` is what `backlog.vault_review_outcome` reads: on a
    # landing that passed review it is the grader's verdict on the whole
    # contract, and the one verdict left when the turn dies at its budget. The
    # landing rows replace the reviewer's placeholder verdicts, so a contract
    # whose last clause is the landing can close on a passing review.
    review_clauses = clauses if review == "pass" else []
    if review_clauses and landing_rows:
        graded_indices = {int(r["clause"]) for r in landing_rows}
        review_clauses = ([r for r in review_clauses
                           if int(r.get("clause") or 0) not in graded_indices] + landing_rows)
        review_clauses.sort(key=lambda r: int(r.get("clause") or 0))
    S.append_event({"event": "vault_land", "ok": True, "item_id": item_id, "commit": sha,
                    "paths": norm, "validated": buckets["validated"],
                    "guards": _guards_row(guards),
                    "review": review, "review_reason": review_reason,
                    "review_clauses": review_clauses, "landing_clauses": landing_rows,
                    # The witness rung's line(s), verbatim, and only when it found
                    # something: an ordinary landing's row is the same shape it was
                    # before this key existed, which is what makes the key's presence
                    # the whole answer to "did that land stage a witnessed file?".
                    # The row is also the only durable copy — this door prints
                    # nothing, and `memory/audit/writes.jsonl` is `agent_mcp/vault.py`'s
                    # log, not this one's.
                    **({"witness_findings": witness} if witness else {}),
                    # Only when the reviewer said something about a round it
                    # passed: an advisory seam must outlive the pass, and this is
                    # the row a post-landing reader looks at.
                    **({"review_findings": review_findings} if review_findings else {}),
                    # The attribution `round_landing_rows` falls back to when the
                    # caller passed no item_id. A CLI/autoresearch land has no
                    # turn and so no session; it writes no key, which is honest.
                    **({"session_id": session_id} if session_id else {}),
                    **({"skill_gate": skill_gate} if skill_gate else {}),
                    **({"skill_body": skill_body} if skill_body else {}),
                    # #3236. A companion the caller named is absent from `commit` by
                    # this function's decision, and nothing else in this row says so:
                    # `paths` still lists it, `landing_clauses` says unmet. The ledger
                    # row is the durable copy, because this door otherwise prints
                    # nothing and the stderr line goes wherever the caller's stdout
                    # goes — which for an autonomy task is its run record, once.
                    **({"sidecar_refusals": refused} if refused else {}),
                    "message": message.strip()[:200], **_census_row(norm), **_strand_unread_row(strand_unread), **_sibling_unread_row(census_unread, orphan_unread, clock_unread), **_table_membership_row(norm)})  # #4962 #5046 #5082
    return {"ok": True, "commit": sha, "paths": norm, "validated": buckets["validated"],
            "guards": _guards_row(guards),
            "review": review, "review_reason": review_reason,
            "landing_clauses": landing_rows,
            # The same lines the row carries, so the caller that has to act — the
            # agent reading `json.dumps` of this dict — sees the drift in the turn it
            # caused it and not in a ledger a week later.
            **({"witness_findings": witness} if witness else {}),
            **({"review_findings": review_findings} if review_findings else {}),
            **({"sidecar_refusals": refused} if refused else {}),
            **({"skill_gate": skill_gate} if skill_gate else {}),
            **({"skill_body": skill_body} if skill_body else {}), **_census_row(norm), **_strand_unread_row(strand_unread), **_sibling_unread_row(census_unread, orphan_unread, clock_unread), **_table_membership_row(norm)}  # #4962 #5046 #5082


def revert_many(shas: list[str], reason: str = "rollback") -> dict:
    """Revert several vault commits, newest first, stopping at the first failure.

    Newest first because reverting an older commit before a newer one that
    touches the same file conflicts by construction. Partial success is
    reported rather than raised: a rollback that undid two of three commits
    has still changed the tree, and a caller told only "it failed" would have
    no idea which state it is now in.
    """
    done: list[str] = []
    for sha in reversed([s for s in shas if s]):
        try:
            revert(sha, reason=reason)
            done.append(sha)
        except Exception as exc:
            return {"ok": False, "reverted": done, "failed": sha, "error": str(exc)}
    return {"ok": True, "reverted": done}


def revert(sha: str, reason: str = "manual") -> dict:
    sha = (sha or "").strip()
    if not sha or _git("cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
        raise VaultRoundError(f"no such commit in the vault: {sha!r}")
    _ensure_main()
    r = _git("revert", "--no-edit", sha)
    if r.returncode != 0:
        _git("revert", "--abort")
        raise VaultRoundError(f"revert conflicted and was aborted: {r.stderr.strip()[:300]}")
    new = _git("rev-parse", "HEAD").stdout.strip()
    S.append_event({"event": "vault_revert", "reverted": sha, "commit": new, "reason": reason[:300]})
    return {"ok": True, "reverted": sha, "commit": new}


# ── run-record citations (scripts/skill_run_citation.py) ───────────────────
def _skill_run_citation():
    """Load `scripts/skill_run_citation.py`, or None when it cannot be loaded.

    By path, not `import`: `scripts/` is not a package and the module lives at
    its top level beside `skill_lint.py`, and `scripts.automod.spec` has already
    preloaded a module named `spec` into `sys.modules` in this process (#2398), so
    a package-style import of anything under `scripts/` is the one route that is
    known to mis-bind here.
    """
    import importlib.util
    path = LLOYD_HOME / "scripts" / "skill_run_citation.py"
    try:
        s = importlib.util.spec_from_file_location("skill_run_citation", str(path))
        mod = importlib.util.module_from_spec(s)
        s.loader.exec_module(mod)
        return mod
    except Exception:                                     # noqa: BLE001 — see the caller
        return None


def _vault_text_at_head(path: str) -> str:
    """The committed bytes of a vault path, or "" when HEAD has no such file.

    "" is also the answer for a path staged as new (`git add` without a commit),
    which is what makes an untracked skill entirely added-only to this rung: every
    citation in it is new.
    """
    r = _git("show", f"HEAD:{path}")
    return r.stdout if r.returncode == 0 else ""


def run_citation_errors(paths: list[str]) -> list[str]:
    """A skill diff that ADDS a citation to a run record already swept (#3299).

    Fourth instance of the shape `reflection_archive_errors` and
    `skill_timezone_errors` argue for: skill prose is state no round under test
    controls, and the invariant that must *stop* a bad edit belongs on the landing
    path, with `scripts/skill_run_citation.py`'s `report()` as the reporting copy.
    What this refuses is narrower than "a skill mentions a dead run id", and the
    narrowness is load-bearing in both directions:

      * **Added-only, because a permanent alarm is a disabled alarm.** Ten vault
        files carry dead ids today and the `nightly-reflection-*` and
        `morning-brief-and-triage` writers rewrite exactly those files nightly, so a
        rule keyed on a touched file CARRYING a dead id would block essentially every
        landing that touches them — `scripts/util/skill_path_findings.py:28-31`'s
        trap, which is why the pre-existing population is reported by `report()` and
        never refused here. So: a skill that removes every dead id it carries lands
        (its added set is empty), and one that adds a second dead id to a file that
        already has fifteen is refused for the one it added.
      * **Refused, not just reported, because the corpus is open-set and the writer
        cannot see the decay.** The citation resolves at the instant it is written and
        is unlinked ~30 days later by task #79, which is `frequency: daily` with
        `last_attempt: 2026-10-25T05:02:46`. A rung invoked on a *deletion* would be
        the other design, and there is none — nothing in the fleet runs on an
        `unlink` — so the land door is the only point where a human is looking at the
        citation and the corpus at the same time.

    The run-record corpus is read from the LIVE data root, not from this checkout: it
    is a deletion the land is being asked to bless, not a file in the diff —
    `scripts/consolidation_source_gate.py:33-35`'s argument about the same corpus. The
    directory comes from `skill_run_citation.autonomy_runs_dir()`, which is
    `${LLOYD_DATA:-~/lloyd-data}/autonomy-runs` — the same rule the sweeper that
    unlinks these files uses (`retention-sweep.py:493-502`), so honouring the variable
    is also how a test plants a fixture corpus and moves this rung off the live one.
    Nothing in the land path overrides it.

    Scope this does NOT have, so the gate is not read as wider than it is: it reads
    `skills/**/SKILL.md` bodies only, so the same decay in tracked code
    (`scripts/consolidation_source_gate.py:24`, one of the swept ids) passes untouched;
    and an id whose record is simply not written yet still resolves as `gone`, since
    "cited" is the only fact available at the land door.

    There is deliberately NO `ack` route for it, which is a departure from
    `VG.witness_count_errors` and the reason needs stating: an ack excuses a refusal
    whose evidence is a count that moved, whereas this error is about bytes THIS batch
    is adding, and a token that answers to no record does not start answering because
    the writer acknowledged it. The escape hatch a writer actually has is in the error
    text: bind the claim to a command or a sha instead of an id.
    """
    skills = sorted({str(p) for p in paths
                     if str(p or "").startswith("skills/")
                     and str(p or "").endswith("/SKILL.md")})
    if not skills:
        return []
    src = _skill_run_citation()
    if src is None:
        # Deliberately not VaultRoundError: the gate's canary turn lands a real
        # skills/**/SKILL.md, and a rung that cannot load must not brick every
        # land on the box. Absent rail, present reporter — the one line names
        # itself, and `report()` is the measurement.
        return ["run_citation unavailable, cannot check run-record citations "
                "(scripts/skill_run_citation.py failed to load; land proceeds)"]
    errs: list[str] = []
    for path in skills:
        new = VAULT / path
        if not new.is_file():
            continue
        try:
            added = src.added_citations(new.read_text(encoding="utf-8", errors="replace"),
                                        _vault_text_at_head(path))
            gone = src.gone_citations(added)
        except Exception as exc:                          # noqa: BLE001 — fail closed
            # A crash on a batch that touches a skill is a refusal, like
            # VG.skill_body_errors and the archive scan: a rung that reads nothing
            # must not report that everything cited a record that still exists.
            errs.append(f"{path}: run-citation check failed closed: "
                        f"{type(exc).__name__}: {exc}")
            continue
        horizon = src.horizon_days()
        for tok in sorted(gone):
            errs.append(
                f"{path}: cites run record `{tok}`, which no longer exists under "
                f"$LLOYD_DATA/autonomy-runs/ and is not a prefix of any record name there — "
                f"a citation this diff ADDS, and the retention sweep removes records at "
                f"{horizon if horizon is not None else 'the documented'} days "
                f"(`RUN_RECORD_MAX_AGE_DAYS`), so this sentence's evidence is already gone. "
                f"Bind the claim to something that survives: the command or query that "
                f"re-derives it, or a code sha.")
    return errs


# ── #3870: the bench rail's landing door ────────────────────────────────────────────
#
# Four writer lanes refuse a numbered bench task whose key has no assertion set behind it
# (`app/harness/bench_authoring.py`), and not one of them is THIS door: a card refused by
# `vault_write` could always arrive by `automod_vault_land`, which commits bytes already in
# the tree after twelve checks, none of them bench-shaped. That is how #3688's own landing
# produced red-tree item #3740 — main sat at 28 assertion keys against 31 cards, and the
# one judge node that says so is `live_vault`-marked, so the gate deselects it and the
# census node caught the class four days later. Covering `validate()` closes the door that
# incident used. It does NOT close `scripts/util/vault-commit.sh`, the second door onto the
# vault's main, which is report-only by design and stays owed-check's scope ruling.
#
# Defined here rather than beside `validate` so the lines notes cite by number do not move.
# No number is copied here: the pointers into this file, and what each names, are one table
# — `VAULT_ROUND_CITES` in `tests/test_skill_lint_size.py`, graded by that file's sweep. A
# round moves a cited line re-points the CITE to the text there, never by arithmetic.


def _round_assertion_table(session_id: "str | None") -> "Path | None":
    """Which copy of `eval/autoresearch_assertions.yaml` this landing must satisfy.

    Thin delegation to `app.harness.bench_authoring.assertion_table_for_session`, so that
    "is this session a round, and where is its worktree" is decided once for the rail and
    this door alike — the rail already answers it to choose the WORDING of a refusal
    (#2718), and a door that answered it separately could disagree about which tree it is
    refusing. None means the live checkout's copy, which is also what a non-round land and
    an unreadable session record get.
    """
    try:
        from app.harness import bench_authoring as RAIL
    except Exception:  # noqa: BLE001 — no rail module, so nothing to delegate to
        return None
    return RAIL.assertion_table_for_session(session_id)


def _bench_card_assertion_errors(validated: list[str], session_id: "str | None") -> list[str]:
    """Errors for a landing that ADDS a `lloyd/bench/bench_NN_*.md` with no assertion set.

    Called by `validate` with the validated bucket and the landing session's id ("" for a
    land that could not name one, None for a caller that is not landing — see `land`).

    **One-way, and the rule lives here because HEAD is readable only here.** A path is an
    ADD exactly when `git cat-file -e HEAD:<path>` fails; a card already committed is never
    newly refused even with its key missing, because refusing an edit to an existing card
    would make every card unfixable by precisely the landing that would fix it. A table key
    with no card stays legal — the repo may carry an assertion set for a card no round has
    landed yet — and no path outside `lloyd/bench/` is looked at at all.

    One denial-journal row for the WHOLE refused land when this is a land, `guard=
    bench_assertion_rail` like the four writer lanes' rows. One, not one-per-path, because
    `land()` refuses a batch on its first error while `validate` has already named them all
    — a per-path row would describe a refusal of only the first card and under-count the
    round. The rail itself writes nothing: the surface that was asked is what journals.

    Fails closed like `knowledge_type_error` above: a bench rail that cannot be imported
    says so over a bench-touching land rather than reporting everything clean.
    """
    cards = [p for p in validated if p.startswith("lloyd/bench/") and p.endswith(".md")]
    if not cards:
        return []
    try:
        from app.harness import bench_authoring as RAIL
    except Exception as exc:  # noqa: BLE001
        return [f"lloyd/bench/: bench assertion check failed closed: bench_authoring is "
                f"unimportable ({exc})"]
    # The bench-shaped STEMS among them is `bench_card_landing_defect`'s test, through the
    # rail's own `BENCH_TASK_FILE_RE` and not a second copy of it here: `lloyd/bench/`
    # holds its sub-index `index.md` and its triage notes, and a stem rule cloned into
    # this module is a rule that drifts from the one the writers apply.
    cards = [p for p in cards if RAIL.BENCH_TASK_FILE_RE.match(p.rsplit("/", 1)[-1])]
    table = _round_assertion_table(session_id)
    errors: list[str] = []
    refused: list[tuple[str, str]] = []
    for p in cards:
        exists_at_head = _git("cat-file", "-e", f"HEAD:{p}").returncode == 0
        text = RAIL.bench_card_landing_defect(p, exists_at_head=exists_at_head,
                                              table_path=table)
        if text:
            errors.append(text)
            refused.append((p, text))
    if refused and session_id is not None:
        try:
            from app.harness import denial_journal
            denial_journal.record(
                guard="bench_assertion_rail", where="tool",
                session_id=(session_id or None), tool="automod_vault_land",
                reason="bench card landed without its assertion rows: "
                       + ", ".join(p.rsplit("/", 1)[-1][:-len(".md")] for p, _ in refused),
                excerpt=" || ".join(f"{p} -> {p.rsplit('/', 1)[-1][:-len('.md')]}"
                                    for p, _ in refused))
        except Exception:  # noqa: BLE001 — the refusal stands without its row, as
            # `bench_authoring.record_refusal` swallows: a journal that is down must not
            # become a second verdict, and must not eat the first one either.
            pass
    return errors


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="vault_round")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("validate"); a.add_argument("paths", nargs="+")
    b = sub.add_parser("land"); b.add_argument("-m", "--message", required=True)
    b.add_argument("--item", type=int)
    # Repeatable, so `--ack` is a list the way the MCP tool's `ack` is a list, and it
    # stays `None` when absent — argparse's `default=[]` would make every ordinary land
    # look like a land that acknowledged something.
    b.add_argument("--ack", action="append", metavar="PATH",
                   help="Excuse PATH's witness-count change (repeatable). PATH must be one of "
                        "the paths being landed — an entry naming anything else is recorded and "
                        "void. The code agreement probe excuses only the test nodes that read "
                        "the named file, and records the whole exchange on the vault_land row.")
    b.add_argument("paths", nargs="+")
    c = sub.add_parser("revert"); c.add_argument("sha"); c.add_argument("--reason", default="manual")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "validate":
            errors, buckets = validate(args.paths)
            print(json.dumps({"ok": not errors, "errors": errors, "buckets": buckets}, indent=2))
            return 0 if not errors else 1
        if args.cmd == "land":
            # Same conditional as the MCP handler (`agent_mcp/automod.py`) and for the
            # same reason: an absent `--ack` must reach `land` as no keyword at all, so
            # the lander's probe call is byte-identically the one it made before the
            # parameter existed. Pinned by
            # `tests/test_automod_vault_round.py::test_the_cli_land_forwards_its_ack_flag_and_invents_none_without_it`.
            ack = [str(a) for a in (args.ack or []) if str(a).strip()]
            print(json.dumps(land(args.paths, args.message, item_id=args.item,
                                  **({"ack": ack} if ack else {})), indent=2))
            return 0
        print(json.dumps(revert(args.sha, args.reason), indent=2))
        return 0
    except VaultRoundError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1


# ── The skill authoring contract on a landing's diff (2026-11-09 review) ──────
#
# Two rules, judged on what THIS landing changes, never on what a skill already was
# (the delta principle the code gate uses for pyflakes and tsc), so an untouched
# defect elsewhere never blocks a round and a small fix to an old, long skill lands:
#
#   * description: a new skill needs one and an edit may not remove one; a NEW or LENGTHENED
#     one must fit the index's clip (`skills.index.max_description_chars`) — the
#     index is how a chat finds a skill, and a clipped description is cut mid-clause;
#   * body size: a NEW body, or one this landing GROWS, may not exceed
#     `SKILL_BODY_CHAR_CAP` characters. The autonomy and worker prompts splice the
#     whole file in and the chat injector cuts at 6,000, so past the cap the fix is
#     the spill pattern (`## Files in this skill` + sibling files), which the reason
#     names. Characters, not lines, because lines did not order cost
#     (`architecture/skills.md`: 88 lines embedded 25,856 chars, 107 lines 9,977).
#
# This is a separate rule from #2334's ruling (no library-wide LINE ceiling, a
# moving p90); it was asked for in the 2026-11-09 review, measures characters and
# refuses only growth. `SKILL_CONTRACT_ENFORCE = False` turns both rules off.
SKILL_CONTRACT_ENFORCE = True
SKILL_BODY_CHAR_CAP = 12_000


def _skill_desc_and_body(text: str | None) -> tuple[str | None, int]:
    """`(description folded to one line or None, body chars)` of a SKILL.md text."""
    if text is None:
        return None, 0
    from agent_mcp.skills import _parse_frontmatter

    fm, body = _parse_frontmatter(text)
    desc = " ".join(str(fm.get("description") or "").split()) if isinstance(fm, dict) else ""
    return desc, len(body)


def _index_description_cap() -> int:
    try:
        from app.prompt_builder import _skills_index_settings

        return int(_skills_index_settings()["max_description_chars"])
    except Exception:  # noqa: BLE001
        return 100


def _char_cap_note(skill_file: Path) -> str:
    """Append to the body-size refusal: how many skills this ceiling already freezes.

    Observability only (#4191). The refusal above is already justified and stands
    as it is; this sentence answers the question every round that hit it had to ask
    by hand. Four backlog items (#4086, #4139, #4186, #4190) each discovered per-skill
    that a body was over the ceiling only after an unattended implement attempt had been
    spent on the refusal, because the count existed nowhere: the report's `Over the cap:`
    line counts the 100-LINE spill target, and 30 of the 208 live skills sat past the
    12,000-CHAR one on 2026-11-16.

    Measured here, at refusal time, by `skill_lint`'s own census function over the
    corpus `iter_active_skills` owns — never parsed out of
    `~/obsidian/autonomy/skill-lint-report.md`, which regenerates only on the nightly
    chain and was three days stale the day this was written. It counts, and it never
    refuses: #2334 settled on 2026-10-08 that SIZE stays advisory library-wide. The
    import is lazy because `skill_lint` is imported by this module's sibling checks and
    must never import this one back.

    Second sentence, same reason: a skill that ALREADY has sibling `.md` files gets told
    siblings are not the fix. `skills/system-health-check/SKILL.md` is the named case —
    `## Files in this skill` plus four sibling files, and still 20,078 body chars —
    because the cap counts SKILL.md's own body, so another spill is not what unblocks it
    either — the arm binds growth. 7 of the 30 frozen skills on 2026-11-16 were in that shape.
    """
    try:
        from scripts import skill_lint as SL

        census = SL.live_char_cap_census()
        siblings = len(SL.sibling_md(skill_file))
    except Exception:  # noqa: BLE001 — an unavailable census never eats the refusal
        return ""
    parts = []
    if census["count"]:
        parts.append(
            f". {census['over']} of {census['count']} {census['corpus']} skills are "
            f"already frozen against that ceiling, so this is the library's shape and "
            f"not one skill's oddity; the census — each skill, its body chars, and "
            f"whether it already has sibling files — is published by "
            f"`scripts/skill_lint.py` under `### SIZE`")
    if siblings:
        parts.append(
            f". {siblings} sibling .md file{'s' if siblings != 1 else ''} "
            f"{'are' if siblings != 1 else 'is'} already beside this one, which is not "
            f"the fix on its own: the ceiling counts SKILL.md's own body, and a spill that "
            f"is already done changes nothing about this landing — the arm binds growth")
    return "".join(parts)


def skill_contract_findings(paths: list[str]) -> list[dict]:
    """One refusing row per touched `skills/<slug>/SKILL.md` that breaks the contract.

    Compared against `HEAD:` of the vault, so only what this landing changes is
    judged. A deleted file yields nothing. Never raises.
    """
    if not SKILL_CONTRACT_ENFORCE:
        return []
    slugs = sorted({p.split("/")[1] for p in paths
                    if p.startswith("skills/") and p.endswith("/SKILL.md")
                    and p.count("/") == 2})
    rows: list[dict] = []
    cap = _index_description_cap()
    for slug in slugs:
        rel = f"skills/{slug}/SKILL.md"
        try:
            f = VAULT / rel
            if not f.exists():
                continue
            new_desc, new_body = _skill_desc_and_body(
                f.read_text(encoding="utf-8", errors="replace"))
            head = _git("show", f"HEAD:{rel}")
            old_desc, old_body = _skill_desc_and_body(
                head.stdout if head.returncode == 0 else None)
        except Exception:  # noqa: BLE001 — unmeasurable is not a refusal
            continue
        if not new_desc and (old_desc is None or old_desc):   # created bare, or emptied
            rows.append({"skill": slug, "gate": "skill description", "would_refuse": True,
                         "reason": "the front matter has no description, so the index "
                                   "can only name this skill; add one sentence saying "
                                   "what it does and when to use it"})
        elif len(new_desc) > cap and (old_desc is None or len(new_desc) > len(old_desc)):
            rows.append({"skill": slug, "gate": "skill description", "would_refuse": True,
                         "description_chars": len(new_desc), "cap": cap,
                         "reason": f"the description is {len(new_desc)} chars and the "
                                   f"index shows {cap}; this landing "
                                   f"{'adds' if old_desc is None else 'lengthens'} it, so "
                                   f"cut it to one sentence of what it does and when to "
                                   f"use it, at most {cap} chars"})
        if new_body > SKILL_BODY_CHAR_CAP and (old_desc is None or new_body > old_body):
            # #4936: the arm's own semantics, stated where the fixer reads them. The rule
            # is GROWTH-only — the comment beside `SKILL_BODY_CHAR_CAP` says so, and
            # `test_contract_judges_growth_only` pins the behaviour — so an over-cap skill
            # is not a skill that has to get smaller. Naming only the spill route read as
            # an order to reach 12,000, and a round spent a 29,513-char restructure of
            # `skills/retention-sweep/SKILL.md` on it before #4850's owed-check ruling
            # rejected that split on 2026-12-06 ("Keep skills/retention-sweep/SKILL.md
            # frozen and byte-neutral-landable"). The CREATED half has no `HEAD` body to
            # stay level with, so it is named as the one shape the ceiling does bind.
            rows.append({"skill": slug, "gate": "skill body size", "would_refuse": True,
                         "body_chars": new_body, "cap": SKILL_BODY_CHAR_CAP,
                         "reason": f"the body is {new_body:,} chars, past "
                                   f"{SKILL_BODY_CHAR_CAP:,}, and this landing "
                                   f"{'creates' if old_desc is None else 'grows'} it. "
                                   "This arm is GROWTH-only: an over-cap skill whose body "
                                   "a landing leaves no longer than its `HEAD` body passes "
                                   "at any size, so coming under the cap is NOT required "
                                   "of a skill already past it, and a spill stays a ruled "
                                   "decision of its own rather than a precondition of "
                                   "landing — a byte-neutral landing, one that adds no "
                                   "characters to this body, is enough. A body CREATED "
                                   "here has no `HEAD` body to stay level with, and that "
                                   f"is the one shape {SKILL_BODY_CHAR_CAP:,} does bind: "
                                   "keep the procedure and its hard rules in SKILL.md, "
                                   "move reference sections into sibling .md files and "
                                   "list them under `## Files in this skill`"
                                   + _char_cap_note(VAULT / rel)})
    return rows



def land(paths: list[str], message: str, *, item_id: int | None = None,
         session_id: str | None = None, ack: list[str] | None = None) -> dict:
    """`_land`, bracketed by the in-flight marker its callers read (#4583).

    A land runs synchronously and can outlast the 660 s tool-call ceiling (review, then
    the code-agreement probe queued behind a running gate's tests lock: #4429 measured
    1529 s), so its caller times out on a healthy land, and the implement finalizer reads
    a ledger with no `vault_land` row yet. The marker (`state.vault_land_in_progress`) is
    what both read instead: written before any work, removed in `finally` whatever the
    outcome — so a land that raised leaves no marker, and a process that died under it
    leaves one whose pid is gone, which no reader counts.

    A second call for the same item (or, item-less, the same session) while the first is
    live is refused with the first one's state rather than run twice: it would grade and
    commit the same paths again, and the caller asking is almost always the one whose
    call timed out.
    """
    in_flight = S.vault_land_in_progress(item_id=item_id, session_id=session_id)
    if in_flight is not None:
        raise VaultRoundError(S.vault_land_in_flight_text(in_flight))
    S.write_vault_land_marker(item_id=item_id, session_id=session_id,
                              paths=[str(x) for x in (paths or [])])
    try:
        return _land(paths, message, item_id=item_id, session_id=session_id,
                     **({"ack": ack} if ack is not None else {}))
    finally:
        S.clear_vault_land_marker(item_id=item_id, session_id=session_id, pid=os.getpid())


def skill_line_cite_errors(paths: list[str]) -> list[str]:
    """#4806: a served skill's body must not anchor a line number this land cannot fix.

    Fifth instance of the shape `reflection_archive_errors`, `skill_timezone_errors` and
    `uptake_citability_errors` argue for: skill prose is state no round under test controls,
    so the invariant that must *stop* a bad edit belongs on the landing path, and the
    whole-corpus scan in `tests/test_skill_lint_gates.py` stays the reporting copy. The rule
    itself is `scripts/skill_lint.py::check_line_cites` — one definition, shared by this call
    site and that test, never re-implemented here.

    What #4718 built was the ban and its matcher, and it wired the matcher into neither of
    Lloyd's two commit doors: `git grep -n "check_line_cites" -- scripts/automod/` answered
    nothing at the base of this round, and `scripts/util/vault-commit.sh` runs its eight
    checks with no cite check among them. So the only reader of the ban was a pytest node over
    the LIVE vault, which reports an offence hours after the write that made it — the shape
    the incident on 2026-12-03 had: a nightly Knowledge Write put one bare line cite into a
    served `SKILL.md`, the land validated it, committed it and said nothing, and `main` went
    red at the next round's `tests` rung on a diff nobody was writing. A guard on one of two
    write surfaces is not a guard, and this is the surface that commits the skills tree.

    Scope is exactly what the matcher can judge: it is handed ONE file's content, so the
    selector is `skill_contract_findings`' — `skills/<slug>/SKILL.md`, two slashes, nothing
    deeper. A line cite in a skill's sibling `.md` is therefore NOT refused here, and the
    share of the corpus that sits there is measured rather than quoted from memory —
    #4858 made `skill_lint`'s LINE_CITE section print that count beside the ban's own figure,
    so the number lives with the corpus instead of rotting in this paragraph. A clean scan of
    this door means "the served SKILL.md files are clean", never "the corpus is clean". That
    scope is a RULING and not a gap: #4718's owed ledger closed both of #4806's open bullets
    on 2026-12-04 against widening the ban to sibling files, because those files are
    dated-witness archives whose figures record what was true at a date — the class #4708 and
    #4718 ruled must be CARRIED and re-dated, never re-pointed — and a refusal here would park
    a red the nightly Knowledge Write lanes have no route out of, since the exemption map is
    code. This door does not reopen it.

    It reads `check_line_cites` and never the shared flat filter, on purpose. That function
    subtracts `LINE_CITE_EXEMPT` for THIS skill, so the dated witness and the grandfathered
    keeps land exactly as they do now — which is what makes the door free to land at all over
    today's corpus. The flat filter adds back exemptions whose cite has vanished
    (`check_stale_line_cite_exemptions`), and staleness is reported today, never failed: a door
    built on it would refuse a nightly land over a corpus state the round cannot edit. That too
    is settled rather than open — the same 2026-12-04 ruling keeps stale keeps REPORTED and
    never FAILING, at this door and in the suite, for exactly the reason above: the carry table
    is code, so a nightly lane that loses a cite has no edit it is allowed to make in answer.
    A vanished keep is fixed by #4858's bookkeeping rule — the entry comes out of the table —
    and `tests/test_skill_lint_gates.py` is what holds the table to that.
    """
    slugs = sorted({p for p in paths
                    if p.startswith("skills/") and p.endswith("/SKILL.md")
                    and p.count("/") == 2})
    if not slugs:
        return []
    try:
        from scripts import skill_lint
    except ImportError as exc:  # pragma: no cover - repo is always importable
        return [f"skill_lint unavailable, cannot check line cites: {exc}"]
    errs: list[str] = []
    for p in slugs:
        f = VAULT / p
        if not f.exists():
            continue                # a deletion anchors nothing; there is no cite to re-point
        for cite in skill_lint.check_line_cites(p.split("/")[1],
                                                f.read_text(encoding="utf-8",
                                                            errors="replace")):
            errs.append(
                f"{p}: skill line cite: `{cite}` anchors a line number in a served skill. "
                "Re-point it to a symbol (`path.py::symbol`) — lines move under an editor and "
                "the skill outlives the edit (#4718). If the number is itself the evidence, as "
                "a dated witness is, add that exact text to LINE_CITE_EXEMPT for this skill in "
                "`scripts/skill_lint.py` with the reason it is carried.")
    return errs


# #5015: the cross-inventory arm — did a skill this landing added, retired or
# re-worded take an injection slot from a skill the landing did NOT touch?
#
# The rail `SKILL_ACTIVATION_ENFORCE` gates one skill: `skill_activation.gate()`
# builds the labelled cases for the slug the diff touched and compares that
# slug's candidate text against its own HEAD text, so a newly created slug has no
# entry in `eval/skill_activation_cases.yaml`, answers "no activation eval for
# this skill", and the landing is not blockable however that flag is set. Nine
# days of landings produced 137 `skill_gate` rows and 0 would-refusals (#2148's
# witness, the ledger's own `skill_gate` block), which is equally consistent with
# "nothing regressed" and with "the rail is reading the wrong quantity". It is
# reading the wrong quantity when the harm is non-local: injection keeps two
# slots (`prefetch._skill_injection_plan` puts the top skill's full body above
# the first threshold and the second's excerpt above the next), so a landing that
# ADDS a skill — rewriting no covered file at all — can push a covered skill out
# of both, and the nightly fitness arm reads only the pooled `corpus.recall`, so
# the theft arrives the next night as an unattributed dip.
#
# `scripts/skill_activation.cross_inventory_findings` re-scores every covered
# slug's labelled cases over the HEAD inventory and over the post-change one,
# through one memo keyed on (turn, inventory) so the corpus is swept once a side,
# and names victim, culprit, the case ids whose labelled positive stopped being
# injected, and recall before → after.
#
# LOG-ONLY, and deliberately so. A refusal reverts EVERY path in the batch — the
# house behaviour #2148 ruled for the gate rail ("a refusal names every offending
# skill and reverts the whole batch; that is a ruling, not a stall") — so binding
# an arm that has never logged a row would let one neighbour's wording cost a
# night of consolidation on the strength of a hypothesis. The #2148 precedent is
# the bar for flipping this constant: a window of real landings read first, with
# its denominator named — skill-adding/retiring landings, cross rows produced,
# would-refusals — and an empty window reported as `no verdict (n=0)`, never as a
# clean 0%. A permanently-zero would-block rate is an acceptable finding, not a
# malfunction: the matcher is lexical and injection has two slots, so most new
# skills displace nothing. Two limits travel with any number this produces, and
# both belong in whatever is reported: it can see only the eight covered slugs of
# 212 live skills (both measured 2026-12-08), so a clean cross verdict is never
# "no interference in the library"; and it scores the interactive injection leg
# only, because a worker job reads its SKILL.md by path and never asks the
# matcher. Flipping this constant is that logged window's ruling to make, not an
# edit to a constant.
SKILL_ACTIVATION_CROSS_ENFORCE = False

# Where this sits, and why not at the foot. Below the last line any note quotes
# by number — `skill_lint.py` and `protected_paths.py` cite `vault_round.py:2006`,
# `:2580` and `:3091`, and `tests/test_skill_lint_size.py` refuses a pointer an
# insertion leaves behind. Until #5013 that refusal was absolute, which is the
# same thing as saying no edit above :3091 was allowed and every change inside the
# functions above was line-for-line neutral; #5013's `guards` projection widening
# is the first diff to break it, by +93 lines, and the rail let it on one
# condition — the move is recorded in `VAULT_ROUND_CITES_MOVED` and every prose
# cite is re-pointed to the text at the new line. That is the cheaper half of the
# bargain: the number and the sentence naming it change together, in the commit
# that moved them. The rule the #4962
# census block below restates, and following it to the letter is what cost the
# first #5015 round its `tests` rung: the census block sits under the
# `if __name__ == "__main__"` dispatch at the foot, and it can because nothing
# that route calls ever reaches it. `validate()` IS reached from there
# (`python -m scripts.automod.vault_round validate`), the dispatch runs while the
# module is still executing, and a helper defined under it is then a NameError on
# the CLI path — `test_the_validate_subprocess_refuses_the_cite_as_a_real_process`
# is the witness, red on the foot placement and green here. So: below every
# citation, above the dispatch. `tests/test_vault_round_skill_gate.py::
# test_the_arm_sits_below_every_cited_line_and_above_the_cli_dispatch` pins both
# edges, because the file's line numbers are an interface and its definition
# order is one too.


def _cross_inventory_rows(slugs, cand: dict, head: dict) -> list[dict]:
    """Rows for the skills `slugs` displaced, over the post-change inventory.

    The two dictionaries are the same bytes `skill_activation_findings` already
    read for `gate()` — on-disk text and `HEAD` text per touched slug — so the
    arm costs no extra read of the vault. `cross_inventory_findings` never raises;
    this wrapper only covers the import, and answers in a row rather than
    returning nothing, because an absent row and an abstained one must not be the
    same ledger fact.
    """
    try:
        from scripts import skill_activation
    except ImportError as exc:  # pragma: no cover - repo is always importable
        return [{"kind": "cross_inventory", "skill": None, "has_eval": False,
                 "victim": None, "culprit": None, "cases": [],
                 "would_refuse": False,
                 "reason": f"cross-inventory pass unavailable: {exc}"}]
    return skill_activation.cross_inventory_findings(slugs, cand, head)


def _skill_activation_errors(rows: list[dict]) -> list[str]:
    """Turn one sweep of the activation rail into refusal strings, one guard a rail.

    Two row kinds come out of `skill_activation_findings`, and they are refused by
    two constants and no other: `skill_gate` rows (the touched skill regressed
    against its own HEAD text) by `SKILL_ACTIVATION_ENFORCE` exactly as before
    #5015, `cross_inventory` rows (a skill nobody touched lost its slot) only by
    `SKILL_ACTIVATION_CROSS_ENFORCE`. Keeping them in separate branches is what
    #3840 Rule 4 asks for — a log-only finding in one kind must not read as a
    ruling on the other, and either rail has to be revocable alone. A cross row's
    path is the CULPRIT's file, because the fix is to narrow the new skill's scope
    clause and not to touch the victim's — the item's own follow-on rule for an
    arm that fires.
    """
    errs: list[str] = []
    if SKILL_ACTIVATION_ENFORCE:
        errs.extend(f"skills/{r['skill']}/SKILL.md: skill activation: {r['reason']}"
                    for r in rows
                    if r.get("would_refuse") and r.get("kind") != "cross_inventory")
    if SKILL_ACTIVATION_CROSS_ENFORCE:
        errs.extend(f"skills/{r['culprit']}/SKILL.md: skill activation "
                    f"(cross-inventory): {r['reason']}"
                    for r in rows
                    if r.get("would_refuse") and r.get("kind") == "cross_inventory"
                    and r.get("culprit"))
    return errs


# ── the #4962 census advisory: report-only, on the route that actually lands ──
#
# Everything about this rule lives below the last line any note quotes by number (the
# live pointers are the table `VAULT_ROUND_CITES` in `tests/test_skill_lint_size.py`), because
# convention is that a cited line is a pointer a human may be holding — the `noqa` beside
# `VAULT` above keeps a whole clause on one line for exactly that reason. Moving the pointer
# is the failure mode #4962's refused round spent three of its five gate reds on; the two
# `**_census_row(...)` splats inside `_land` below are therefore line-count-neutral edits,
# and `tests/test_skill_lint_size.py::test_every_numbered_citation_into_this_file_still_
# resolves` is what keeps that true rather than a habit nobody checks.
#
# WHY this door at all: the two figures in `architecture/autonomy-jobs.md`'s orphaned-skill
# sentence — how many `skill_name:` values and how many id-prefixed task files the board
# holds — are hand-typed, and the only node that re-derives them carries `@live_vault`, which
# `scripts/automod/gate.py`'s `TESTS_MARK_EXPR` deselects. A task file arriving through
# `automod_vault_land` therefore reaches the board with nothing on its path able to notice:
# the sentence went stale behind #4727, #4737 and #4917, twice by this exact route, and the
# #117 land reddened four tests at its base and needed a hot fix. The linter and the nightly
# already ask this question through `jobs_membership.skill_census`; this is the same question
# asked at the instant the board changes, with the same one counting rule.
#
# Report-only by ruling, not by timidity: a land that refused a task file would withhold the
# job to protect a paragraph, and the doc it complains about lives in THIS repo while the
# commit goes to the vault, so the lander could not fix the figures in the same change even
# to be rid of the refusal. Nothing below is added to `validate()`'s refusal chain, nothing
# is reverted, and the doc is never written to.

def _is_task_file_name(path: str) -> bool:
    """Is `path` an `autonomy/<digits>-slug.md` — the minter's own name shape?

    Spelled with string methods rather than a pattern because this module imports neither `re`
    nor any `app.*` at module level, and an `import re` at the top would move every line in
    this file that a note quotes by number — the same constraint that put this rule at the
    bottom of it. It is the same test as `jobs_membership.TASK_FILE_PREFIX` on the name and
    `TASK_FILE_NAME` on the suffix: a nested `autonomy/2026/x.md` is not a task file, and a
    bare `autonomy/notes.md` is prose about the board, not a member of it.
    """
    if not path.startswith("autonomy/") or not path.endswith(".md"):
        return False
    stem = path[len("autonomy/"):-len(".md")]
    if "/" in stem:
        return False
    id_part, sep, _slug = stem.partition("-")
    return bool(sep) and id_part.isdigit()


def _created_task_files(paths: list[str]) -> list[str]:
    """The `autonomy/<digits>-*.md` paths in `paths` that THIS commit is the first to make.

    A name the board already held is an edit, and the census counts files, not edits: a land
    that re-titles a task file's body rots nothing. "First made" is asked after the commit, so
    it cannot use `_held_by_head` — that looks up HEAD's history, and the commit has just made
    HEAD the first committer of a genuinely new file, which is the opposite of the answer.
    `git rev-list --count HEAD -- <path>` is the commit-relative form of the same question: a
    path with exactly one commit behind it was created by this one. A path the commit did not
    actually carry — identical to HEAD, or staged away by another job — counts zero or more
    commits and yields no advisory, which is the honest direction to be wrong in.
    """
    out: list[str] = []
    for p in paths:
        if not _is_task_file_name(p):
            continue
        r = _git("rev-list", "--count", "HEAD", "--", p)
        if r.returncode == 0 and r.stdout.strip() == "1":
            out.append(p)
    return out


def _census_advisory(paths: list[str]) -> str:
    """The advisory for a land that put a NEW task file on the board, or "" to say nothing.

    Says nothing when nothing was created, when the figures agree, and — importantly — when
    the read could not run: `jobs_membership.skill_census` answers `unchecked` for an
    unreadable doc, and this door has no business printing a census claim it did not
    establish. Same silence, for a different reason, if `jobs_membership` will not import at
    all: a land must never fail because an advisory did.
    """
    created = _created_task_files(paths)
    if not created:
        return ""
    try:
        from scripts.autonomy import jobs_membership as jm
    except Exception:      # noqa: BLE001 — an unimportable advisory module is not a reason to refuse a land
        return ""
    try:
        text = Path(jm.JOBS_DOC).read_text(encoding="utf-8")
    except OSError:
        return ""
    return jm.census_advisory(jm.skill_census(text, VAULT / "autonomy"), doc=jm.JOBS_DOC)


def _census_row(paths: list[str]) -> dict:
    """`{"census_advisory": <the line>}` when there is one to tell, else `{}`.

    Shaped for a `**` splat so a land whose census agrees writes a row of exactly the shape it
    wrote before this key existed — the key's presence is then the whole answer to "did that
    land leave the doc's figures behind?", which is the question the owed-check pass over the
    next two real task-file lands has to be able to ask of `promotions.jsonl` without parsing
    prose. One copy of the text goes to the ledger row and one to the returned outcome, so the
    agent in the turn that caused the drift and the human reading the ledger a week later see
    the same sentence, with both figures and the fix named once.
    """
    advisory = _census_advisory(paths)
    return {"census_advisory": advisory} if advisory else {}


# ── #4974: a first arm across the vault→repo boundary ─────────────────────────
# The two halves of a self-modification round do not land together. `automod_vault_land`
# commits to the vault the moment it is called (`scripts/automod/backlog.py:1085-1090`
# names "half-landing" as the failure this is), while the repo half waits for its gate —
# measured at 8 minutes and 34 minutes in the one observed case, #115. A task whose file
# first moves to `up_next` is DUE ON SIGHT: `_is_task_due` (app/autonomy.py:3224) reads
# `status` and a parseable `frequency` and no run record, and never reads `next_run`. So
# the window is a dispatch hazard, and the dispatch hazard is on the ARM, not on a
# timestamp.
#
# The item as filed prescribed a land-time rule instead: refuse a NEW task file whose
# `next_run:` is absent or not future. That rule is NOT implemented here, because it would
# have let #115 dispatch byte-for-byte unchanged — `next_run` gates nothing, which
# app/autonomy.py:3169-3175 and architecture/autonomy-jobs.md:2527 both already state and
# triage re-measured live for this round. Its own clause 3 ("a future `next_run:` task
# dispatches unchanged") pins that ineffectiveness as an expectation. What is bounded is
# the ARM, conditionally, on the one lane that can see its own unfinished code half: an
# automod round's vault land.
_REPO_ARM_WHY = (
    "a first arm is DUE ON SIGHT: _is_task_due reads status, frequency and the absence of "
    "a run record and never reads next_run, so an armed task dispatches within the "
    "scheduler's next pass — while this vault land commits NOW and the round's repo "
    "commit is still waiting for its gate (#115: 8 minutes to the dispatch, 34 minutes "
    "to the code, graded_fail on 'No module named "
    "scripts.maintenance.witness_naming_journal')"
)


def _repo_code_changes(session_id: "str | None") -> "tuple[list[str], str]":
    """`(repo paths this round's diff carries, why-the-question-could-not-be-answered)`.

    `([], "")` means the round carries no repo change at all: a vault-only round, for
    which the #3464 first arm stays exactly as it was — #1684's hand-down is not narrowed.
    `([], reason)` means the question could not be answered, and the caller refuses on
    that: a round whose git cannot be read is a round that may be mid-commit.

    The diff is the caller's own worktree measured four ways and unioned, because at the
    moment an agent lands a task file the code half is usually in only one of these
    states and a check that read just one would answer "vault-only" for exactly the
    rounds that are mid-flight: committed on the round's branch since it forked from
    `main` (`merge-base HEAD main`, so the base is the live tree rather than the branch's
    own history), then staged-but-uncommitted, then unstaged, then untracked. A deleted
    file counts as carried: deleting a module is a change the live tree has not taken
    either, and a `command:` that named it is about to stop resolving.

    "Which checkout" is answered by `bench_authoring.round_worktree_for_session`, the one
    resolution the assertion-table door also uses — no `os.getcwd()` fallback, because a
    cwd inference is what once made a grader's directory look like an author's. A session
    that resolves to no worktree is not a round, which is why that case is `([], "")` and
    not a refusal: attended lands and every non-round agent take this route daily.
    """
    from app.harness import bench_authoring as RAIL  # function-local: #2190's cycle reason

    try:
        worktree = RAIL.round_worktree_for_session(session_id)
    except Exception as exc:  # noqa: BLE001 — an unreadable record must not sink the rail
        # This module has no logger to complain to: its reports ARE the returned errors,
        # which become the land's refusal text, so the exception type goes to the agent.
        return [], (f"worktree resolution raised {type(exc).__name__}: {exc}")
    if not worktree:
        return [], ""
    root = Path(worktree)
    if not (root / ".git").exists():
        return [], f"round worktree {root} is not a git checkout"

    def git(*args: str) -> "tuple[int, str]":
        try:
            proc = subprocess.run(["git", "-C", str(root), *args],
                                  capture_output=True, text=True, timeout=20)
        except Exception as exc:  # noqa: BLE001 — git missing, timeout, corrupt repo
            return 1, f"{type(exc).__name__}: {exc}"
        return proc.returncode, proc.stdout

    def listed(*args: str) -> "set[str]":
        code, out = git(*args)
        if code != 0:
            raise RuntimeError(f"git {' '.join(args)} in {root} exited {code}")
        return {line.strip() for line in out.splitlines() if line.strip()}

    carried: "set[str]" = set()
    try:
        code, out = git("merge-base", "HEAD", "main")
        if code != 0 or not out.strip():
            return [], f"git merge-base HEAD main in {root} exited {code}"
        carried |= listed("diff", "--name-only", f"{out.strip()}..HEAD")
        carried |= listed("diff", "--name-only", "HEAD")      # staged and unstaged
        # `--untracked-files=all`, not the default: porcelain collapses a wholly-new
        # directory to `?? scripts/`, and a refusal that names `scripts/` does not tell the
        # agent which module its `command:` cannot import.
        code, out = git("status", "--porcelain", "--untracked-files=all")
        if code != 0:
            return [], f"git status in {root} exited {code}"
        for line in out.splitlines():
            # XY PATH, or XY ORIG -> PATH for a rename; both sides are carried paths.
            if line[:2] == "??":
                carried.add(line[3:].strip())
            elif len(line) > 3:
                carried.update(part.strip() for part in line[3:].split("->") if part.strip())
    except RuntimeError as exc:
        return [], str(exc)
    return sorted(carried), ""


def _first_arm_errors(path: str, old_fm: dict, new_fm: dict,
                      session_id: "str | None") -> "list[str]":
    """Refuse a FIRST ARM by a round that still owes a repo commit (#4974).

    `first_arm_allowed` (app/harness/policy.py:2042) answers "may an unattended round
    hand down a runnable cadence at all" — a question about the ACTOR and the STATE,
    answered once for all three write surfaces, and unchanged here: an attended
    `vault_write` and a `builtin_fs` write keep their arm exactly as #3464 left it
    (tests/test_policy_first_arm_allowed.py). This function asks the question that
    predicate cannot, because it has no idea who else is mid-flight: has THIS round got
    code that the live tree does not? If yes, the task file lands at `status: draft` and
    is armed after the code it names is on disk.

    Asks the predicate itself rather than restating its status sets, so the bound is
    EXACTLY policy's first arm and nothing else: a resubmit of an already-armed status, a
    cadence move on an armed file, a `done`/`cancelled` completion the engine wrote, and a
    create (no front matter at HEAD) are not first arms and are not refused here. Those
    keep the answers this file's other nodes pin. The reason and the fix are in every
    message: an agent refused without being told to land at `draft` retries the same bytes
    on a different surface and spends a review attempt.

    Fail-closed on an unreadable diff, deliberately asymmetrical with the rail's usual
    fail-OPEN: a session with no worktree is the NORMAL case here (attended lands,
    non-round agents) and must not be refused, so "not a round" answers allowed; but a
    session that IS a round and whose git could not be read is a round that may well be
    mid-commit, and refusing one costs an agent one re-land at `draft` while allowing one
    reproduces #115's graded_fail. The asymmetry is the cost of each error, not a mood.
    """
    from app.harness.policy import first_arm_allowed  # function-local: #2190's cycle reason

    if not first_arm_allowed(path, old_fm, new_fm):
        # Not this round's move to bound: policy answered False (a creation, a claimed
        # park, an already-run task, a from-status outside `draft`/`paused`/`completed`)
        # and the rail's cadence loop below reports that refusal; or the grant came from
        # the ENGINE's completion re-arm (#4692), whose status is unchanged by definition
        # and which must never be refused here.
        return []
    changes, unknown = _repo_code_changes(session_id)
    if unknown:
        return [f"{path}: this land first-arms it to `status: "
                f"{new_fm.get('status')}` and the round's repo diff could not be read "
                f"({unknown}), so the arm is refused. {_REPO_ARM_WHY}. Land the file at "
                f"`status: draft` and arm it once the repo half has landed"]
    if not changes:
        return []
    shown = ", ".join(changes[:6]) + (", ..." if len(changes) > 6 else "")
    return [f"{path}: this land first-arms it to `status: "
            f"{new_fm.get('status')}`, and this round's diff carries repo file(s) "
            f"({shown}) — {len(changes)} such file(s) in its diff. {_REPO_ARM_WHY}. "
            f"Land the file at `status: draft` (a draft is outside the runnable set, so "
            f"it cannot dispatch) and arm it in a later land, once the repo half has "
            f"settled and the `command:` it names is on disk. A vault-only round — no "
            f"repo file in its diff — arms here unchanged; so does an attended "
            f"`vault_write` or `builtin_fs` write on any round (#3464 is not narrowed)"]


# ── #5046: a strand check that could not run becomes a fact about the run ────────
#
# WHY: `land()` takes two answers from `LSF.findings` and only one of them survived the
# process. A REFUSAL books a `vault_land` row under `strand_refusals` (the `ok: False`
# row in the strand rung above). An UNREAD check printed one line to stderr and
# committed. That stream is `logs/mcp.err`, which rotates at 10 MB, is indexed by no
# store, and is read by exactly one watch that cannot classify this sentence
# (`agent-services/guardian/logtail.py` counts only parsed ERROR/CRITICAL levels and
# tracebacks, and this line parses to neither). Measured at triage, over
# `~/.local/state/lloyd-automod/promotions.jsonl`: rows matching `strand_refusals` 1,
# rows matching `strand check unavailable` 0 — the refusal side durable, the unread side
# recoverable only until the log turns over. This key is what makes "that land committed
# on a blind strand rung" answerable by a pass that was not in the terminal.
#
# WHY IT DOES NOT BLOCK, by ruling: the comment above the print states the reason — the
# alternative is a landing that cannot land because its own instrument is missing — and
# the shipped guard's choice is executed here, not relitigated. `ok` stays true,
# `strand_refusals` stays a refusal-only key, and the stderr line is kept verbatim: the
# row is added BESIDE the witness, never in place of it, so a land that said it was blind
# out loud still says it out loud.
#
# SCOPE, as ruled by #5046 and extended by #5082: this helper stays the strand rung's
# ALONE. The three sibling unread branches (`census_unread`, `orphan_unread`,
# `clock_unread`) had the same print-only asymmetry and are booked by `_sibling_unread_row`
# at the foot of the file, each under its own key; no call site merged the two.


def _strand_unread_row(why_unread: str) -> dict:
    """`{"strand_check_unavailable": <the matcher's reason>}` when there is one, else `{}`.

    Shaped for a `**` splat, on the `_census_row` convention, so an ordinary land writes
    a row of exactly the shape it wrote before this key existed — the key's PRESENCE is
    then the whole answer to "did that land commit on a blind strand rung?", which is the
    question a later pass has to ask of `promotions.jsonl` without parsing a log. The
    value is `LSF.findings`' own `why_unread` string, un-prefixed and un-reworded, so the
    ledger grep the item's reproduce-after names goes true on the matcher's wording
    rather than on a copy invented here. One copy goes to the ledger row and one to the
    returned outcome, as `_census_row` does: the agent in the turn that hit the blind
    rung and the human reading the ledger a week later see the same sentence.
    """
    return {"strand_check_unavailable": why_unread} if why_unread else {}


# ── #5070: the membership TABLES, at the instant the board actually gains a file ──
#
# WHY: the census sentence above counts the board, and the count is only half of what the doc
# claims about it. `architecture/autonomy-jobs.md` also hand-types TWO ROSTERS — §The
# functions' `| Function | Jobs | What it is for |` and the write-authority tier table
# `| Tier | Jobs | |` — and a job those tables omit runs unseen, which is the class that
# reddened #117's land and each of #1102, #2630+#2631, #2813 and #2881. Measured at this
# round's base, the land route held zero references to `validate_tasks`,
# `doc_membership_warnings`, `DOC_MEMBERSHIP`, `table_drift` or `jm.TABLES`: the only
# `jobs_membership` use was the census sentence, so a land creating `autonomy/<digits>-*.md`
# said nothing about the rosters. The rule itself was not missing —
# `jobs_membership.table_drift` has owned it since #2881 and `validate_tasks` prints it as
# `DOC_MEMBERSHIP` — but the only nodes that re-derive it from both sides carry
# `@live_vault`, which `scripts/automod/gate.py`'s `TESTS_MARK_EXPR` deselects at every gate.
# So the first thing in a day that read both sides was a nightly, hours after the file landed.
#
# ONE COUNTING RULE, deliberately not a second one: the ids come from `jm.task_file_ids` read
# off the board and the tables from `jm.named_ids`, reconciled by `jm.table_drift` iterated
# over `jm.TABLES`, which is the same call `validate_tasks.doc_membership_warnings` makes. A
# second parse of these tables is the drift this module was extracted to end.
#
# Report-only by ruling (#4962's owed-check, 2026-12-10), and the asymmetry is why the ruling
# is right rather than timid: the doc is read from the REPO checkout (`jm.JOBS_DOC`) while the
# board is the vault, and a vault land commits vault paths only. A land that creates a task
# file therefore CANNOT add its own row in the same commit — refusing it would withhold a job
# to protect a paragraph the lander has no route to. The advisory says so, and the half-land
# hazard #4974 documents beside it is what the line is telling the reader to go and close.
#
# Two selections are made over `table_drift`'s answer and neither is a counting rule: the
# ghost and duplicate legs are not reported, and ids the doc discharges by its own `Retired`
# row are dropped. Both because this door is asked one question — "did THIS land put a job on
# the board that the rosters do not name?" — and a row the doc already retired is not an
# omission. Ghosts are the doc's own stale rows, which the nightly owns and a task-file land
# did not cause; emitting them here would make the key fire on lands that changed nothing
# about the roster, which trains a reader to ignore it.
#
# Like the census block, everything here is below the last line any note quotes by number, and
# it reaches `_land`'s two row literals as a `**` splat ON an existing line, so no pointer
# into this file moves.

def _table_membership_lines(text: str, board: Path, *, doc: Path) -> list[str]:
    """One line per (roster, id) pair where `doc`'s table omits a job the board `board` holds.

    Pure over (doc text, board directory): no git, no ledger, no journal, no writes — which is
    what lets a fixture, the landing door and the nightly ask the identical question. Raises
    `jobs_membership.UnreadableDoc` for a text holding neither table header, rather than
    returning `[]`: an empty parse and a doc in perfect agreement would otherwise look the
    same from the caller, and every caller below reads silence as "nothing to say".
    """
    from scripts.autonomy import jobs_membership as jm
    live = jm.task_file_ids(board)
    retired = jm.retired_named_ids(text)
    display = jm._doc_display(doc)
    lines: list[str] = []
    for name, header in jm.TABLES:
        _ghosts, unlisted, _duplicated = jm.table_drift(
            jm.named_ids(text, header), live, retired)
        lines += [
            f"{i}: DOC_TABLE_MEMBERSHIP: {display} omits {i} from {name}, but "
            f"{i}'s task file is on the board. This land committed the file and cannot "
            f"edit that doc — it lives in the repo, not the vault — so add {i}'s row to "
            f"that table in the round's code half"
            for i in unlisted if i not in retired]
    return lines


def _table_membership_advisory(paths: list[str]) -> str:
    """The advisory for a land that put a NEW task file on the board, or "" to say nothing.

    Silent in four states, and only the first three are "nothing is wrong": no `autonomy/`
    file created by this commit (an edit rots no roster), the tables naming every live id,
    `jobs_membership` not importable at all, and the doc being unreadable — for the last two,
    silence is the honest answer because nothing was established, and agreement is never the
    answer to a question that could not be asked. Same shape, same reasons, as
    `_census_advisory` above; a land must never fail because an advisory did.
    """
    if not _created_task_files(paths):
        return ""
    try:
        from scripts.autonomy import jobs_membership as jm
    except Exception:      # noqa: BLE001 — an unimportable advisory module is not a reason to refuse a land
        return ""
    try:
        text = Path(jm.JOBS_DOC).read_text(encoding="utf-8")
    except OSError:
        return ""
    try:
        lines = _table_membership_lines(text, VAULT / "autonomy", doc=jm.JOBS_DOC)
    except (jm.UnreadableDoc, OSError):
        return ""
    return "\n".join(lines)


def _table_membership_row(paths: list[str]) -> dict:
    """`{"table_membership_advisory": <the lines>}` when there are any, else `{}`.

    Shaped for a `**` splat on the `_census_row` convention, so a land whose rosters agree
    writes a row of exactly the shape it wrote before this key existed and the key's PRESENCE
    is the whole answer to "did that land leave a job off the tables?" — a lookup, not a prose
    parse, which is what the owed pass over the next real task-file land has to be able to do
    to `promotions.jsonl`. Spelled apart from `census_advisory` on purpose: one land can move
    the doc's counts without touching its rosters or the reverse, and a reader needs to know
    which of the two drifted. One copy goes to the row and one to the returned outcome.
    """
    advisory = _table_membership_advisory(paths)
    return {"table_membership_advisory": advisory} if advisory else {}


# ── #5082: the three SIBLING unread rungs, booked the way #5046 booked the strand ──
#
# WHY. `census_unread`, `orphan_unread` and `clock_unread` each took the unread slot of
# their own matcher and printed it to stderr, and nothing else recorded it: the same
# asymmetry #5046 closed for the strand rung. `logs/mcp.err` is rotated at 10 MB and
# indexed by no store, and `agent-services/guardian/logtail.py` surfaces only
# ERROR/CRITICAL lines and tracebacks, so "the orphan check could not look" was a
# sentence that survived exactly one rotation. The row is the durable copy.
#
# THREE KEYS, NOT ONE, as ruled on #5046's scope entry: generalising to the siblings was
# allowed and folding all four rungs into `strand_check_unavailable` was not, because a
# single key would answer "was some check blind?" when the question a ledger pass has to
# ask is WHICH one. Nor is `census_check_unavailable` the census `_census_row` writes:
# `census_advisory` is `_census_row`'s doc-membership count over `paths`, while the rung
# here is `LSF.census_report`'s unrowed-add LEDGER census — two different checks that
# share the word, which is why the keys stay apart and why the matchers are named here.
#
# EACH RUNG STAYS FAIL-OPEN and its stderr witness stays byte-unchanged, for the reason
# each of the three comments above the prints already gives: a landing that cannot land
# because its own instrument is missing is the worse failure. The key is added BESIDE the
# print.


def _sibling_unread_row(census_unread: str, orphan_unread: str,
                        clock_unread: str) -> dict:
    """One key per sibling rung that could not look; `{}` when all three read clean.

    Shaped for a `**` splat at both `_land` call sites on the `_census_row`/`_strand_unread_row`
    convention, so an ordinary land writes a row of exactly the shape it wrote before these
    keys existed and a key's PRESENCE is the whole answer to "did that land commit on a blind
    rung?". Each value is that rung's OWN matcher text, un-prefixed and un-reworded —
    `LSF.census_report`'s second slot, `OTF.findings`' third and `STF.findings`' third — so a
    `promotions.jsonl` grep goes true on the matcher's wording rather than on a sentence
    invented here. One copy goes to the ledger row and one to the returned outcome, as both
    precedent helpers do: the agent in the turn that hit the blind rung and the human reading
    the ledger a week later see the same string.
    """
    return {k: v for k, v in (
        ("census_check_unavailable", census_unread),
        ("orphan_check_unavailable", orphan_unread),
        ("clock_check_unavailable", clock_unread),
    ) if v}


def _budget_row_keys(guards: dict) -> dict:
    """The budget-marker keys a `vault_land` row carries, assembled as one dict (#5121).

    Two keys, each written only when it means something, which is what keeps the row free
    of placeholders: `budget_clamped` appears only when a derived grant was cut down to the
    probe's ceiling, and `budget_derived` only when a derivation happened at all — a grant
    named by a caller or fallen back to has no uncapped figure to state, so the key is
    absent there rather than null.

    The derived figure is the ASK and `budget` on the row is the grant. Before #5121 the
    projection copied the clamp marker and nothing else, so every probe-bearing land could
    read `budget: 900.0` with no number on the row showing that the derivation had asked
    for several times that — and the ask being several times the ceiling is the arithmetic
    that silenced the probe, which the row had no way to say. Subtract one from the other
    for the seconds the ceiling took.

    Defined at the foot of the file rather than beside the projection that calls it, which
    is #5121 clause 5: every line inserted above the live `file:line` pointers into this
    module moves those pointers off the construct each one names, and adding a field to a
    ledger row is not worth a refused round. The projection reaches it by name at call
    time, and nothing above this point needs to know it exists.
    """
    out: dict = {}
    if "budget_derived" in guards:
        out["budget_derived"] = guards["budget_derived"]
    if guards.get("budget_clamped"):
        out["budget_clamped"] = True
    return out


def _known_env_row_keys(candidate: dict) -> dict:
    """Name the draw's environment-pinned failures at row level (#5148 clauses 3-4).

    `_known_env_split` already removed those ids from `candidate.failed`; copying that
    block into `candidate` would change its pinned key set. Keep the block exactly
    `{ran, failed, seconds, files}` and put the count and ids beside it. With no pinned
    failures the keys stay absent, as with every other detail key on this row.
    """
    pinned_list = set(VG.KNOWN_ENV_FAILURES)
    failed = candidate.get("failed") or []
    split = candidate.get("known_env_failed") or []
    pinned = [node for node in [*failed, *split] if node in pinned_list]
    if not pinned:
        return {}
    return {"known_env_failed_count": len(pinned),
            "known_env_failed": pinned[:VG.KNOWN_ENV_NODES_ON_ROW]}


# ── #5123: the CLI dispatch is the LAST top-level statement in this file ──────────────
#
# It used to sit at :3340, with four of this module's own helpers below it. A dispatch is
# not a call boundary: it runs while the module body is still executing, so anything
# `main()` reaches that is defined under it is not bound yet. Both documented subcommands
# did exactly that. `validate` reached `_first_arm_errors` through `schedule_state_errors`
# and died with a NameError; `land` reached the four row splats in `_land`, which is the
# worse half because the splat builds the `vault_land` row literal after the vault commit
# is already made: the commit stood, no row was booked, stdout printed nothing, and the
# traceback went to whoever typed the command this module's docstring advertises. The
# in-process callers never saw it, because an import runs this whole body first — which is
# also why no test caught it: the suite drove `main()` in-process with `V.land`
# monkeypatched, and the one green subprocess node staged a `skills/` file, which the
# schedule rail skips before it ever reaches the helper.
#
# Sitting at the foot is what makes the class impossible rather than unlikely: no helper
# can be stranded under the dispatch again. Pinned by
# `tests/test_vault_round_skill_gate.py::
# test_the_cli_dispatch_is_the_last_top_level_statement_of_the_door`, and both routes are
# driven as real processes by the CLI nodes at the foot of
# `tests/test_automod_vault_round.py`.
if __name__ == "__main__":
    sys.exit(main())
