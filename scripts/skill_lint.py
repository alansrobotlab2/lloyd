#!/usr/bin/env python3
"""
Skill-lint — advisory quality sweep over ~/obsidian/skills/*/SKILL.md.

Writes `~/obsidian/autonomy/skill-lint-report.md` with these categories:
  1. DEAD              — unparseable frontmatter or desc+tags both empty (never fires)
  2. MISSING_DESC      — has tags but no description (fires via tag/name only)
  3. DRIFT             — description present but output-framed not trigger-framed
  4. DUPLICATE         — near-duplicate skill names (ranking noise)
  5. STALE             — mtime > 90 days and status != active (candidate for removal)
  6. PHANTOM_TOOL      — names a tool the aggregator does not advertise
  7. MISSING_SCRIPT    — cites a repo script that is not in the tree
  8. INJECTION_PATTERN — body instructs acting on remotely hosted instructions or
                        config, or pipes remote content into a shell (#677)
  9. DEAD_SYSTEMD_UNIT — a systemctl command names a .service/.timer that is in
                        neither agent-services/systemd/ nor ~/.config/systemd/user
                        (#1580). Commands only: a skill that names a retired unit in
                        prose is describing a retirement, not prescribing a step.
 10. DESCRIPTION       — the prompt's skill index shows the skill by name alone,
                        because its description is empty or longer than the renderer
                        clips to (P5). The clip is read through `app.prompt_builder`,
                        never restated here.
 11. BURIED_TRIGGER    — rendered WITH a description, longer than the clip, and no
                        TRIGGER_WORDS marker inside what the clip leaves visible
                        (#4374). Where DESCRIPTION asks how long a description is,
                        this asks what survives the cut, over only those skills the
                        renderer granted a line: a strict subset of DESCRIPTION's
                        clipped rows, and advisory like them.

It also counts authorship (#774): how many live skills carry a `written_by:`
front-matter key naming an unattended job, how many say `interactive`, and how
many say nothing. That is a measurement, not a finding, so it never enters the
category table or the Clean verdict.
It also measures size (#624): body lines and characters per live skill
(front matter excluded), library percentiles and a count over `MAX_BODY_LINES`,
plus the before/after size of the sampled spill skills read from the vault's git
history. Like authorship, that is a measurement beside the table, not a finding.

Advisory only. No automatic deletion or rewrites. Exit 0 always (so nightly
pipeline doesn't fail on lint findings).

"Advisory" describes this script, not the class: every category that matters also
has a hard gate in the suite, because a report nobody reads is not a check.
PHANTOM_TOOL → `tests/test_skill_tool_names.py`, MISSING_SCRIPT →
`tests/test_skill_script_existence.py`, INJECTION_PATTERN →
`tests/test_skill_lint_gates.py`, DEAD_SYSTEMD_UNIT →
`tests/test_skill_dead_units.py`, SCOPED_SKILL (`#4965`, report-only by ruling, so its gate is that the bucket exists and cannot go silent) → `tests/test_skill_lint_scoped.py` + `tests/test_skill_lint_gates.py`.

Origin: Task #334. Methodology documented in that task's description.
"""
from __future__ import annotations

import datetime as dt
import difflib
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Optional, Sequence

try:
    import yaml  # type: ignore
except ImportError:
    print("ERROR: pyyaml not available. Run from .venvs/lloyd.", file=sys.stderr)
    sys.exit(2)


# The one definition of a live skill lives in `agent_mcp.skills` (#1294), and this
# script is what task #70 runs *by path* — `python …/scripts/skill_lint.py`, which
# puts `scripts/` on `sys.path` and not the repo root. Without the insertion the
# import below raises `ModuleNotFoundError: No module named 'agent_mcp'` and the
# lint silently keeps counting its own directory listing, which is the defect this
# line exists to close: 194 linted on 2026-09-20, five of them retired skills.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agent_mcp.skills import iter_active_skills, skill_roots  # noqa: E402
# P5: the DESCRIPTION bucket measures what the system prompt's skill index can
# say about each skill, so it reads the index's own description rule and clip
# rather than restating them (a second rule is how the index and the Skills page
# drifted before #1294). #4374 adds `_skills_index_lines` to that import for the
# same reason one directory over: which skills the index renders WITH a
# description is the renderer's budget arithmetic, and a lint that re-derived it
# would disagree with the prompt about who is cut the moment anyone tunes
# `skills.index.budget_chars` or `max_description_chars`.
from app.prompt_builder import (  # noqa: E402
    _skills_index_lines, _skills_index_settings, clip_skill_description,
    skill_index_description)
from app.data_root import (DataRootMissing, resolve_data_root_for_tree, vault_root)

#: Category name of the P5 bucket, used as the table row and the payload key.
DESCRIPTION_CATEGORY = "DESCRIPTION"

#: Category name of the #4374 bucket: rendered with a description, longer than the
#: clip, and with no trigger marker inside what the clip shows. Payload key
#: `buried_trigger`, context `buried_trigger_context`.
BURIED_TRIGGER_CATEGORY = "BURIED_TRIGGER"

REPORT_PATH = vault_root() / "autonomy" / "skill-lint-report.md"

STALE_DAYS = 90
DUPLICATE_EDIT_RATIO_THRESHOLD = 0.85  # difflib ratio; 1.0 is identical

# Trigger-condition markers: presence of any of these in the first sentence
# of the description is evidence the description tells the LLM *when* to use
# the skill, not just *what it does*.
#
# Matched whole-word, case-insensitive.
TRIGGER_WORDS = frozenset({
    "use", "when", "whenever", "trigger", "triggered", "triggers",
    "before", "after", "if", "unless",
    "each", "every",  # "each time X", "every time X"
})

# Description openers that look imperative (start with a short verb). If the
# first token is ≤10 chars AND not in STOP_OPENERS, we treat it as imperative-
# framed (e.g. "Run …", "Review …", "Build …", "Initialize …"). This catches
# the common Anthropic-skill convention without needing a full POS tagger.
STOP_OPENERS = frozenset({
    "the", "a", "an", "this", "these", "that", "those",
    "lloyd", "lloyd's",  # "Lloyd periodic X" / "Lloyd's FastAPI Y"
    "it", "its",
})


# ── Frontmatter parser (mirrors agent_mcp.skills._parse_frontmatter) ─────────

def _extract_first_block(content: str) -> tuple[str, str, str | None]:
    """Return (frontmatter_text, body, yaml_error_or_None) from the first --- block."""
    if not content.startswith("---"):
        return "", content, None
    end = content.find("\n---", 3)
    if end == -1:
        return "", content, "no closing --- delimiter"
    fm_text = content[3:end]
    return fm_text, content[end + 4:].strip(), None


def parse_frontmatter(content: str) -> tuple[dict, str, str | None]:
    """Return (frontmatter, body, yaml_error_msg_or_None).

    Handles dual-block files: tries the first --- block, and if it lacks
    description/tags, tries a second --- block.  This mirrors the common
    pattern where skills have an obsidian metadata block (segment, tags)
    followed by a skill metadata block (description, tags, category).

    Also mirrors the live scorer's parser so lint verdicts match retrieval
    reality.  NOTE: the live scorer currently only reads the first block —
    this is a known gap (see lint report) and should be fixed in skills.py.
    """
    if not content.startswith("---"):
        return {}, content, None

    fm_text, rest, err = _extract_first_block(content)
    if err:
        return {}, rest, err

    try:
        fm = yaml.safe_load(fm_text) or {}
        if not isinstance(fm, dict):
            # Not a mapping — try second block if it has skill-relevant keys
            pass
        else:
            # Has valid YAML.  Check whether it contains skill-relevant keys.
            # If it does (description or tags), use it directly.
            if "description" in fm or "tags" in fm:
                return fm, rest, None
            # First block has YAML but no skill keys (e.g. segment/tags-only).
            # Try to find a second frontmatter block in the remainder.
    except yaml.YAMLError as exc:
        return {}, rest, f"YAML parse error: {exc.__class__.__name__}: {str(exc)[:120]}"

    # ── Try second block ────────────────────────────────────────────────────
    rest_stripped = rest.lstrip("\n")
    if rest_stripped.startswith("---"):
        fm2_text, body2, err2 = _extract_first_block(rest_stripped)
        if err2:
            return {}, rest, err2
        try:
            fm2 = yaml.safe_load(fm2_text) or {}
            if not isinstance(fm2, dict):
                return {}, rest, "second frontmatter block is not a mapping"
            return fm2, body2, None
        except yaml.YAMLError as exc:
            return {}, rest, f"second block YAML error: {str(exc)[:120]}"

    # No second block — use whatever we got (may be empty)
    return {}, rest, None


# ── Checks ────────────────────────────────────────────────────────────────────

def _first_sentence(text: str) -> str:
    """Return the first sentence (split on '. ', '? ', '! ') or the whole text."""
    if not text:
        return ""
    m = re.search(r"[.!?](?:\s|$)", text)
    return text[: m.start()].strip() if m else text.strip()


def _first_token(text: str) -> str:
    m = re.match(r"\s*([A-Za-z][A-Za-z\-']*)", text or "")
    return m.group(1).lower() if m else ""


def check_description_drift(description: str) -> tuple[bool, str]:
    """Return (is_drift, reason). `is_drift=True` means flag it."""
    if not description or not description.strip():
        return True, "description is empty"

    first = _first_sentence(description)
    if not first:
        return True, "description has no first sentence"

    tokens = re.findall(r"\b\w+\b", first.lower())
    token_set = set(tokens)

    # Path 1: contains a trigger word anywhere in the first sentence → good
    if token_set & TRIGGER_WORDS:
        return False, ""

    # Path 2: first token looks imperative (short verb, not in STOP_OPENERS) → good
    opener = _first_token(first)
    if opener and opener not in STOP_OPENERS and len(opener) <= 10:
        # Nothing here tests that the opener IS a verb: any ≤10-character first
        # token outside STOP_OPENERS passes, so "Production pipeline for …" and
        # "Data pipeline: …" clear DRIFT untested. Task #70's calibration
        # (2026-09-10) measured 102 of 189 descriptions passing this way, which
        # is why CATEGORY_TRUST marks the DRIFT count untrustworthy. Tightening
        # or dropping this path is a calibration trade-off (#903, human clause),
        # not something this comment can promise a later check will catch.
        return False, ""

    return True, f"first sentence opens with {opener!r}, no trigger words present"


# ── Clip position: is the trigger inside what the index actually shows? ──────
#
# DESCRIPTION measures one property, `len(index_desc) > clip`, and length is
# exactly the property the renderer's clip preserves or destroys. So a rewrite
# that moves a when-to-use clause from character 172 to character 0 — which is
# what backlog #4373 does by hand to 13 skills — changes no count in this report
# anywhere, and DRIFT cannot catch the reverse edit either: `check_description_drift`
# Path 2 passes any ≤10-character opener without testing it, which is why
# `CATEGORY_TRUST["DRIFT"]` is a `no`. This bucket asks the question length
# cannot, over the population the model half-sees rather than the 191-odd
# descriptions that merely exceed the cap (#4374's triage: 191 over-cap, only 68
# of them rendered as a clipped line, the rest names-only at budget).
#
# Three arms, deliberately not equally solid:
#   (a) the rendered index line carries a description — MEASURED, through the
#       renderer's own grant arithmetic (`_skills_index_lines`);
#   (b) the folded description exceeds the renderer's clip — MEASURED, same
#       `_skills_index_settings()` read DESCRIPTION already uses;
#   (c) no TRIGGER_WORDS token in the first `clip` characters — ADVISORY: a word
#       list over prose, not a parse. `CATEGORY_TRUST[BURIED_TRIGGER_CATEGORY]`
#       repeats this, because the reading of a 0 is the load-bearing part.

def trigger_marker_in_window(description: str, window_chars: int) -> bool:
    """Whether any TRIGGER_WORDS token occurs in `description`'s first `window_chars`.

    Whole-word and case-folded, the same match `check_description_drift` uses —
    but with no Path 2: an imperative opener ("Rebuild …", "Publish …") is
    precisely what a buried trigger hides behind, so passing it through is this
    category's whole reason to exist beside DRIFT.
    """
    window = (description or "")[:max(0, int(window_chars))]
    return bool(set(re.findall(r"\b\w+\b", window.lower())) & TRIGGER_WORDS)


def first_trigger_offset(description: str) -> tuple[int, str] | None:
    """`(offset, word)` of the first TRIGGER_WORDS token, or None if there is none.

    Printed beside a firing row because the two firing reasons have different
    fixes: an offset past the window is a reorder (#4373's edit), `None` is a
    skill with no when-to-use clause anywhere, which no reorder can fix and which
    `scripts/automod/vault_round.py`'s contract check will not let a worker
    lengthen a description to author. That second population is
    `buried_trigger_context["clause_free"]`.
    """
    for m in re.finditer(r"\b\w+\b", description or ""):
        if m.group(0).lower() in TRIGGER_WORDS:
            return m.start(), m.group(0).lower()
    return None


def rendered_index_descriptions(active, *, counts: Optional[dict] = None,
                                settings: Optional[dict] = None) -> dict:
    """`{skill: the description the rendered index line shows}`, `""` = names-only.

    Membership is read out of the renderer's own lines, never recomputed: an
    over-cap description reaches the model only if the description budget granted
    that skill a line, and the two numbers differ by ~3× on the live library.
    Both the cap and the budget come from `_skills_index_settings()`, the same
    read `_load_skills_index` makes — a local `100` here is how the nightly and
    the prompt start disagreeing about who is cut.

    `descriptions: false` renders a names-only index at all (`_load_skills_index`
    does not call `_skills_index_lines` on that path), so every value is `""` and
    the category is 0 for a reason that is not health; `lint` publishes the flag
    in its context block rather than a clean-looking zero.

    `counts` ranks who is granted a description — `None` reads the same 30-day
    telemetry the prompt does. `advertise_top_n` and `chat_scope` are not applied:
    they remove whole lines rather than descriptions, production runs them at
    `null`/`all`, and a worker or autonomy prompt lists every live skill, which is
    the set this sweep walks.
    """
    settings = _skills_index_settings() if settings is None else settings
    active = list(active)
    if not active or not settings["descriptions"]:
        return {}
    if counts is None:
        from app import prompt_builder as _pb  # late, so a test's patch lands

        counts = _pb._skill_rank_counts()
    lines = _skills_index_lines(active, counts,
                                budget=settings["budget_chars"],
                                max_desc=settings["max_description_chars"])
    shown: dict[str, str] = {}
    for line in lines[1:]:                    # lines[0] is the header
        name, sep, desc = line[2:].partition(" — ")
        shown[name] = desc if sep else ""
    return shown


REQUIRED_FIELDS = ("description", "tags")


def check_dead(fm: dict, yaml_err: str | None) -> tuple[bool, list[str]]:
    """Return (is_dead, reasons).

    A skill is DEAD if the live scorer (`_score_skill` with
    `require_metadata_hit=True`) would score 0 regardless of query.
    That happens when description AND tags are both empty/missing, since
    `name` falls back to the directory name.
    """
    reasons: list[str] = []
    if yaml_err:
        reasons.append(f"frontmatter: {yaml_err}")

    desc = (fm.get("description") or "").strip()
    tags = fm.get("tags") or []
    if not desc:
        reasons.append("description: missing or empty")
    if not tags:
        reasons.append("tags: missing or empty")

    # DEAD if both desc and tags are empty — the only metadata left would be
    # the directory name, which can still fire, so we don't call it fully
    # dead unless the name is also generic. But two empty fields is enough
    # signal to flag.
    is_dead = (not desc) and (not tags)
    return is_dead, reasons


# ── Phantom tool names ────────────────────────────────────────────────────────
#
# A skill naming a tool that does not exist is worse than no skill: the model
# calls it, gets an unknown-tool error, and takes whatever fallback the skill
# documents. `websearch/SKILL.md` told the model to use `web_search` — a name
# Lloyd has never had — and named Bash + curl as the recovery path, which is
# where the curl habit for web lookups came from (2026-09-04).
#
# tests/test_skill_tool_names.py is the hard gate in CI; this is the scheduled
# half, so drift shows up in the weekly report rather than only when someone
# runs pytest.

PHANTOM_TOOLS = frozenset({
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
})

# Skills whose job is to say these names are not real.
PHANTOM_EXEMPT = frozenset({
    "web-search-and-fetch", "nightly-skills-management", "trajectory-skill-mining",
    "nightly-skill-consolidation", "autonomy-task-diagnosis",
    "pipeline-dispatch",
})

# #4363: every entry must name a skill this sweep actually walks. `iter_active_skills`
# skips dot-prefixed directories, so an entry for a skill retired under
# `skills/.archived/` shielded nothing any scan could reach while staying ready to
# re-grant the exemption to whatever skill next bore that name, with nobody deciding it
# again. `tests/test_skill_tool_names.py::
# test_neither_phantom_exemption_set_outlives_the_corpus` bounds this set and
# `ALLOWED_TO_MENTION` against the corpus each gate walks and names the entry and the
# set when one does not; that bound is what removed the seventh name. A seventh lands
# here only with a live skill behind it.


# `terminal` was the OpenClaw name for Bash. It is also an ordinary English
# word ("run it from the terminal"), so only tool-shaped usage counts:
# a backticked name, or call syntax.
_TERMINAL_AS_TOOL = re.compile(r"`terminal`|\bterminal\s*\(")

_PHANTOM_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, PHANTOM_TOOLS))) + r")\b")


def check_phantom_tools(name: str, content: str) -> list[str]:
    """Tool names mentioned by this skill that the aggregator does not serve."""
    if name in PHANTOM_EXEMPT:
        return []
    found = set(_PHANTOM_RE.findall(content))
    if _TERMINAL_AS_TOOL.search(content):
        found.add("terminal")
    return sorted(found)


# Two skills are duplicates only if they do the same THING. A similar name is
# the cheap signal; on its own it flags whole naming conventions as duplicates
# — `read-validation-handling` vs `grep-validation-handling` were 0.92 similar
# and about different tools. Descriptions are the real evidence, and since
# 2026-09-04 every skill has one, so both must match.
DUPLICATE_DESC_RATIO_THRESHOLD = 0.60


#: The result key `lint()` writes the description-gate suppressions under, and the
#: key `duplicate_trust_cause` reads. It is optional by design: a result built
#: before #2451 — or by a caller that has not run the duplicate check — simply has
#: no key, which is a third state the DUPLICATE trust cell renders (#2451 clause 4).
DUPLICATE_SUPPRESSED_KEY = "duplicate_suppressed"

#: How many suppressed pairs one trust cell is allowed to name. The name gate is
#: strict enough that the live library suppresses exactly one pair today; the cap
#: is there so a naming convention (`foo-a`, `foo-b`, `foo-c`…) cannot turn the
#: table's fourth column into a dump of the payload the JSON already carries.
#: Anything past the cap is pointed at, not printed.
DUPLICATE_TRUST_NAMED_MAX = 5


def find_duplicates(
        skills: list[tuple[str, str]],
) -> tuple[list[tuple[str, str, float]], list[dict]]:
    """Near-duplicate pairs, and the pairs the description gate suppressed.

    Returns `(reported, suppressed)` from ONE scan over `skills`:

    * `reported` — pairs whose names are close (`DUPLICATE_EDIT_RATIO_THRESHOLD`)
      AND whose descriptions are close (`DUPLICATE_DESC_RATIO_THRESHOLD`), scored
      by the name ratio so the report reads as before.
    * `suppressed` — pairs that cleared the name gate and then failed the
      description gate, each as
      `{"a", "b", "name_ratio", "desc_ratio"}`, sorted by descending name ratio.

    The second half is why this returns two things. A suppressed pair is the only
    reason a DUPLICATE count of 0 can be wrong, and until #2451 it was computed
    and discarded inside the loop, so the report's explanation of its own 0 could
    only be a remembered example — which rotted the moment the skills it named left
    the library (#2287, #2401). Deriving it from the same scan that yields the
    count is what keeps the explanation true without anyone re-reading it.

    A skill with no description falls back to name-only, which keeps the check
    working for anything the MISSING_DESC category has yet to catch. Such a pair
    has no description ratio and is not suppressed by this gate, so it never
    reaches `suppressed`.
    """
    out: list[tuple[str, str, float]] = []
    suppressed: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for i, (a, desc_a) in enumerate(skills):
        for b, desc_b in skills[i + 1:]:
            key = (a, b) if a < b else (b, a)
            if key in seen:
                continue
            seen.add(key)
            ratio = difflib.SequenceMatcher(None, a, b).ratio()
            if ratio < DUPLICATE_EDIT_RATIO_THRESHOLD:
                continue
            if desc_a and desc_b:
                d_ratio = difflib.SequenceMatcher(None, desc_a.lower(), desc_b.lower()).ratio()
                if d_ratio < DUPLICATE_DESC_RATIO_THRESHOLD:
                    suppressed.append({"a": key[0], "b": key[1],
                                       "name_ratio": round(ratio, 3),
                                       "desc_ratio": round(d_ratio, 3)})
                    continue
            out.append((*key, round(ratio, 3)))
    suppressed.sort(key=lambda s: (-s["name_ratio"], s["a"], s["b"]))
    return sorted(out, key=lambda t: -t[2]), suppressed


def check_stale(skill_path: Path, fm: dict) -> tuple[bool, int]:
    """Return (is_stale, age_days). Active-marked skills are exempt.

    The exemption is why this category reports 0 and has reported 0 on every run
    since the library was bulk-marked: the return happens BEFORE the age is read,
    so `age_days` is 0 rather than the real age for the marked majority. The
    report therefore states the exemption beside the count (`stale_context`), and
    `CATEGORY_TRUST["STALE"]` says `no` — a 0 from here carries no information
    about whether anything is old. Retiring the exemption is library governance
    (#1603's owed list), not a lint change.
    """
    if (fm.get("status") or "").lower() == "active":
        return False, 0
    try:
        mtime = dt.datetime.fromtimestamp(skill_path.stat().st_mtime)
    except OSError:
        return False, 0
    age = (dt.datetime.now() - mtime).days
    return age > STALE_DAYS, age


def stale_context(ages: list[int], marked_active: int, total: int) -> dict:
    """What the STALE count cannot see, measured rather than asserted.

    Why the bucket reads empty is a field of this dict, not a property of the
    library: `check_stale` returns `(False, 0)` on `status: active` BEFORE the age
    comparison, so `marked_active` of `total` scanned files never reach that
    comparison at all and only the `unmarked` remainder can trip it. How old that
    remainder is moves with the next file anyone writes, so nothing here states an
    age or a threshold in either direction — `threshold_days`, `max_age_days` (the
    oldest scanned file, exemption ignored) and `oldest_could_trip` are this run's
    measurements, and anyone who wants the age verdict goes to them in the report
    this dict is published into. Reporting the count without them reads as "nothing
    is stale", which is the falsest thing this report can say.
    """
    return {
        "threshold_days": STALE_DAYS,
        "marked_active": marked_active,
        "unmarked": total - marked_active,
        "total": total,
        # Over every scanned skill regardless of status — the exemption hides age
        # from `stale`, not from the filesystem.
        "max_age_days": max(ages) if ages else 0,
        "oldest_could_trip": bool(ages) and max(ages) > STALE_DAYS,
    }


def skill_mtime_age_days(skill_path: Path) -> int | None:
    """Age of the file itself, exemption ignored. `None` when it cannot be stated.

    A separate function rather than a branch inside `check_stale`: the whole point
    is a number that the exemption does not touch, and folding it in would let one
    early return decide both the verdict and the measurement of the verdict.
    """
    try:
        mtime = dt.datetime.fromtimestamp(skill_path.stat().st_mtime)
    except OSError:
        return None
    return (dt.datetime.now() - mtime).days


# ── authorship (#774) ───────────────────────────────────────────────────────
#
# "Which live skills did an unattended job write?" was answerable only by
# matching vault commit subjects, which breaks the first time a job commits with
# a generic message. The writer knows the answer when it writes, so the four
# writer skills stamp `written_by: {job: <task>, date: <UTC>}` and this counts
# the stamps — no git walk. Files written before the stamp existed carry none and
# are counted as unrecorded, never guessed at.
INTERACTIVE_AUTHOR = "interactive"


def written_by_job(fm: dict) -> str:
    """The `written_by` job a skill declares, or "" when it declares none.

    Accepts the mapping the writer skills emit and a bare string, since a hand
    edit will write `written_by: interactive`; anything else reads as unrecorded
    rather than as a job, so a malformed stamp cannot inflate the machine count.
    """
    value = fm.get("written_by")
    if isinstance(value, dict):
        value = value.get("job")
    return value.strip() if isinstance(value, str) else ""


# ── Runner ────────────────────────────────────────────────────────────────────

# ── named repo scripts that no longer exist ─────────────────────────────────
#
# #376's vault half shipped a day without its code half: the skill named
# `scripts/memory/fact-improvement.py` while that file was still in a round, and
# nothing in the suite noticed, because the only check of its kind was
# `tests/test_memory_improvement.py`, written for that one pair. This is the
# generic version, and it is generic in the direction that matters: it reads the
# skill's own text, so a skill cannot cite a script the tree does not have.
#
# Only the anchored form is a claim: `~/lloyd/scripts/foo.py` or
# `$HOME/lloyd/scripts/foo.py`. A skill that says "write `tests/test_login.py`
# for it" is describing work, not citing this checkout — 40-odd skills say that,
# including Anthropic's own shipped ones — so an unanchored path is not checked.
# The cost of that narrower rule is that a skill citing `scripts/foo.py` bare
# slips through; the gain is that the rule can be ON, which the wide version
# could not be. `tests/test_fact_identity_one_action_one_fact.py` pins both directions.
_REPO_CODE_ROOTS = ("agent_mcp/", "app/", "workers/", "eval/", "scripts/",
                    "tests/", "agent-services/", "web/")
_SCRIPT_PATH_RE = re.compile(
    r"(?:~/?lloyd/|\$HOME/lloyd/)"
    r"((?:agent_mcp|app|workers|eval|scripts|tests|agent-services|web)/"
    r"[\w.\-/]*\.(?:py|sh|js|ts|mjs))(?![\w.\-/])")
_TEMPLATE_PATHS = re.compile(r"[<>{}*]|\.\.\.|path/to|exact/path|example|placeholder",
                             re.I)

# Documented-but-stale references, each one a real drift the rule found on the
# day it was written. Listed so the rule can be enforced from the day it lands
# without the whole suite turning red over findings that predate it — and an
# entry here is a debt with a name, not a blind spot: a NEW absent path fails.
# It is also an entry with a route OUT: #1417 retired
# `tests/test_system_health_check_frontend_endpoint.py` once the
# `system-health-check` skill's only citation of it lost its `~/lloyd/` anchor
# (the 2026-09-23 skill edit), which left an allowance for a path no skill
# cites — the state
# `test_the_absent_script_ledger_only_carries_drift_still_cited` exists to
# catch. The exact set is pinned by
# `test_the_absent_script_ledger_holds_exactly_the_cited_debts`; the
# never-landed test that entry recorded landed on 2026-10-03 as
# `tests/test_system_health_check_frontend_endpoint.py` (item #2129, the
# successor #1417's retired entry named for the owed scope), which is also why
# no entry for it is re-added below — an allowance for a file in the checkout
# excuses nothing and keeps the debt alive on paper. #2422 retired the third entry the
# same way on 2026-10-08: `tests/test_health_skill_docs_live_fleet.py` has never existed
# in this repo, the skill line that cited it asserted a re-check of the supervisor table
# that has never run, and that line is now gone — so the entry had no citation left to
# excuse, and an entry nobody cites is the drift this ledger exists to record honestly.
KNOWN_ABSENT_SCRIPTS: dict[str, str] = {
    "scripts/memory/extract-session-log.py":
        "historical-knowledge-refresh; superseded by extract-transcript.py",
    "scripts/memory/next-gen-memory/context_bundle.py":
        "memory-path-scoping; directory removed with the next-gen-memory scripts",
}


# ── an absolute path a command tells the reader to open (#4367) ─────────────
#
# Everything above resolves a `~/lloyd/…` *citation* against the checkout. This
# resolves the other thing a skill tells you to do: a command that names a file by
# absolute path. At `88867ed8` the file had no `os.path.exists` or `shutil.which`
# anywhere near a command operand (`git -C ~/lloyd grep -n
# 'shutil\.which|os\.path\.exists' -- scripts/skill_lint.py` → zero hits), so
# nothing in the shipped lint ever put an absolute operand on disk and asked
# whether it was there.
#
# Two instructions paid for that before vault `07379a6ac` (2026-11-20 09:42:55)
# repointed them, and both were the instruction rather than a model improvising:
#
#   * `service-health-check/SKILL.md:463` ran `ls -la
#     /home/alansrobotlab/lloyd/autonomy.db` — #1381 moved that store to
#     `~/lloyd-data` long before, so the step answered `No such file or
#     directory` on every following, inside the health check whose whole job is
#     to report whether anything completed.
#   * `subtitle-processing/SKILL.md:70` fell back to
#     `/home/alansrobotlab/.local/bin/yt-dlp`, a path that has never held the
#     binary here (`which yt-dlp` answers `/usr/bin/yt-dlp`).
#
# That is the failure mode #4367's paper names: a skill stores "a program from
# past experience", the environment moves, the skill's stored state goes partly
# stale, the agent compensates at run time — and the stored state is never
# updated, so the compensation is charged on every future invocation. The runtime
# join that would price that compensation measured a null over 57 days of traces
# (15 attributed failures, 0 surviving inspection), so what is buildable today is
# the static half: name the operand, the line and the command that authored it.
#
# Why it rides the existing `MISSING_SCRIPT` row rather than a new category: the
# claim is the same one that row already makes — this skill names a file the tree
# does not have — and a new category would need its own trust row, its own corpus
# assertion and its own section while `lint()` already charges every empty
# `known_stale` hit and `tests/test_fact_identity_one_action_one_fact.py` already
# turns the suite red on one. So an operand comes back with `known_stale: ""`
# hard-wired: `KNOWN_ABSENT_SCRIPTS` is the dated-debt ledger for the citation
# class and must never excuse an operand, which is why nothing here looks a path
# up in it (#4367 clause 1).
#
# The precision rule, and the only reason this can be ON. Re-measured over the 208
# active skills on 2026-11-20 through the walker this rule itself uses —
# `command_contexts(body, shell_fences_only=True)` over
# `skill_folder_text()` of each — 18 DISTINCT absolute paths under this box's home
# root sit in a command context and are not on disk, and this rule reports 0 of the
# 18 while reporting the shape above. Every one of the 18 is a class of text that is
# not an instruction to open a file:
#
#   * `export PATH="/home/…/.local/bin:$PATH"`, repeated across the yt-dlp skills: a
#     field carrying `=` and `$`, not a path operand.
#   * a dated example the skill says to substitute (`kg-health-2026-09-20T061402Z.json`,
#     `autonomy-data-pipeline`), a `…/x` elision, or a field carrying a glob/`$STAMP`
#     (`nightly-reflection-*`) — none of them a literal this box can stat.
#   * 2 tool-argument transcripts, `Read file_path: '/home/…/Kz4QJmNrVXU.en.vtt'`
#     (`subtitle-processing`), and an error transcript's own `Cause:` prefix
#     (`browser-audio-pipeline`) — `Read` and `Cause:` are not shell verbs.
#   * a `--flag=/home/…` the command creates rather than reads
#     (`browser-audio-pipeline`).
#   * 3 in a non-shell fence — `bash-background-tasks` json, `qmd-collection-management`
#     yaml, `task-notification-handling` xml — out before the verb is read.
#
# The same filters also silence a retirement note quoting a moved tree (`voice-mode`,
# `groundskeeper-survey`) and a `>` target, which is written rather than read. Every
# class is pinned by name in `tests/test_skill_script_existence.py`, alongside the
# control that keeps a blind scan from reading as a clean corpus.
#
# Two boundaries this deliberately does not cross, both recorded on #4367 as owed
# rulings rather than quietly widened. Absolute paths OUTSIDE the home root: the same
# walk found 241 distinct dead ones (399 occurrences) on 2026-11-20, and reading that
# list is the argument for leaving them out — almost every row is `/tmp` scratch named
# by the run that makes it, an HTTP route (`/api/…`, `/repos/{o}/{r}/…`), or a
# `<placeholder>`, none of which is a broken instruction, and a `/usr/**` rule would
# need its own trust ledger. And the bare-binary question — #4367's triage measured
# 3,026 unresolvable first tokens across these 208 skills, which needs a
# PATH-and-builtins ledger, not a dead-operand rule. Nothing here stats a verb.

#: Shell utilities whose operand they OPEN. The claim is "this instruction reads a
#: file that is not there", so the verb has to be one that reads AND has to be the
#: command being run: the first token of a segment, past any `VAR=value` prefix and
#: any `sudo`/`command`/`env`/`time`/`nohup` wrapper. Closed and named on purpose.
#: `[ -f X ]` and `test -e X` are excluded because a guard whose file is absent is
#: doing its job, and `cp`/`mkdir`/`rm`/`echo >` are excluded because writing to an
#: absent path is not the same claim as reading one.
_READ_COMMANDS = frozenset({
    "awk", "bash", "cat", "cmp", "comm", "cut", "dash", "diff", "dir", "egrep",
    "fgrep", "file", "find", "grep", "head", "hexdump", "jq", "less", "ls",
    "md5sum", "more", "nm", "node", "od", "open", "perl", "pg", "python",
    "python2", "python3", "rg", "ruby", "sed", "sha1sum", "sha256sum", "sh",
    "sort", "source", "stat", "strings", "tail", "tac", "tree", "uniq", "vdir",
    "wc", "xdg-open", "xxd", "yq", "zcat", "zgrep", "zsh",
})

#: Fence info strings that mean "type this into a shell". An empty info string is
#: in the set — most of the corpus's command blocks say nothing — which is why the
#: verb rule, not the fence label, carries the precision. Anything else (`sql`,
#: `python`, `json`) is a sample in another language, not a step to run.
_SHELL_FENCE_LANGS = frozenset({
    "", "bash", "con", "console", "session", "sh", "shell", "shell-session",
    "shellscript", "text", "zsh",
})

#: A field that is not one literal path this box can stat: an expansion, a glob, a
#: brace set, a placeholder, an elision, or a `name=value` pair (a flag like
#: `--user-data-dir=/home/…`, which the command creates rather than reads).
_FIELD_NOISE = re.compile(r"[$*?\[\]{}<>~`=]|\.\.|…")

#: A command substitution or quoted span: the path inside it is a value some other
#: command produced, so the skill never claims this box has that file. Checked as a
#: REGION rather than per field, because `$(echo /home/…/x.json)` puts the `$` in
#: the field before the path — a per-field test sees a clean operand and reports a
#: file the skill never named.
_EXPANSION_RE = re.compile(r"\$\([^)]*\)?|\$\{[^}]*\}?|`[^`]*`|\$\w+")

#: A name carrying a date, a timestamp or a date PLACEHOLDER is an example of a
#: per-run artefact: the skill says in as many words that the reader substitutes
#: the path its own launch echoed, so an example whose day has passed is not a
#: broken instruction. `YYYY`/`MM`/`DD` catch the spelled-out form.
_DATED_ARTEFACT = re.compile(r"\d{4}-\d{2}-\d{2}|\d{4}_\d{2}_\d{2}|\d{8}|YYYY|MM|DD")

#: A literal absolute path: path-safe characters only, so a `$`, `*`, `<`, `~` or
#: space ends the candidate rather than joining it. The lookbehind keeps a URL's
#: `//host` and a relative `dir/file` from reading as one.
_ABS_OPERAND_RE = re.compile(
    r"(?<![\w/.~$@-])(/[A-Za-z0-9][A-Za-z0-9._@+-]*(?:/[A-Za-z0-9._@+-]+)*)")

#: The shell builtins that move every later command ON THE SAME LINE into a new
#: directory, which is what gives a relative operand a base worth resolving. `cd`
#: alone is the whole class on this box's skills; `pushd` is included because a skill
#: that uses it means the same claim, and `popd` takes no target.
_CD_TOKENS = frozenset({"cd", "pushd"})

#: A `cd` target wearing a single pair of quotes: the same directory by another
#: spelling, and `cd "$DIR"` is already refused by `_cd_target` for a real reason.
_QUOTE_EDGE_RE = re.compile(r"^['\"]|['\"]$")

#: A command's argument that names a SCRIPT by a path relative to the line's `cd`
#: target: path-safe characters, at least one path separator or a bare filename, and
#: a `.py`/`.sh` tail — the only shapes that are an executable the skill claims to
#: run. Nothing looser is usable: loosened to `^.+$` and re-run over the 208 active
#: skills, the same scan returns 182 rows across 30 of them, and the samples are a
#: flag (`~/lloyd/--json`, `~/lloyd/-o`), a line continuation (`~/lloyd/\`), a quoted
#: expansion (`~/lloyd/"$OUT"`) and a bare word (`~/lloyd/noop`) — never a script.
_REL_SCRIPT_OPERAND_RE = re.compile(
    r"^\.?/?(?:[A-Za-z0-9._@+-]+/)*[A-Za-z0-9._@+-]+\.(?:py|sh)$")

#: Shell segment boundaries. `2>&1`'s `&` is protected because it is not preceded
#: by whitespace; a bare trailing `&` (background) is a boundary too.
_SEGMENT_RE = re.compile(r"\s*(?:&&|\|\||[|;])\s*|\s&+\s*")

#: Prefixes that are not the command: `sudo ls`, `env FOO=1 cat`, `(export …)`.
_WRAPPER_TOKENS = frozenset({"command", "do", "else", "env", "nohup", "sudo",
                             "then", "time"})
_ASSIGN_RE = re.compile(r"^[\w.]+=")
_PROMPT_RE = re.compile(r"^\s*(?:\$|>)\s+")
_TRAILING_COMMENT_RE = re.compile(r"\s+#\D.*$")


def _fence_lang(line: str) -> str:
    """The info string of a fence marker line, lowercased; "" when it names none.

    A marker carrying anything the pattern cannot read is treated as naming
    nothing, which puts it on the scanned side of the fence-language filter: the
    rule's precision comes from the verb, so defaulting to "look" cannot invent a
    finding on its own.
    """
    m = re.match(r"^\s*(?:```|~~~)[ \t]*([A-Za-z0-9_+.,#-]*)[ \t]*$", line)
    return m.group(1).lower() if m else ""


def _cd_target(tail: str) -> str | None:
    """The one literal directory a `cd` at this point in the line moves into, else None.

    A following command's relative operand has a base only when this answers. So:
    quotes are stripped and a leading `~` expanded, because both spell the same real
    directory; anything relative, expanded, globbed or elided returns None rather than
    a guessed base — the skill is naming a location this box cannot resolve, and a
    resolved-against-the-wrong-root operand would report a file the skill never
    claimed. `cd -` and a bare `cd` (to `$HOME`) are in the same refusing class: the
    target is a shell state, not a path in the text.
    """
    m = re.match(r"\s+([^\s|;&<>]+)", tail)
    if not m:
        return None
    raw = _QUOTE_EDGE_RE.sub("", m.group(1))
    probe = raw[1:] if raw.startswith("~") else raw
    if len(probe) < 2 or not probe.startswith("/"):
        return None
    if _FIELD_NOISE.search(probe):
        return None
    return str(Path(raw).expanduser())


def dead_command_operands(content: str,
                          box_root: Path | None = None) -> list[dict]:
    """Operands a command in this skill reads and that are not on disk.

    One dict per (line, path): `{kind, path, line_no, command, known_stale}` —
    `line_no` and `command` are the point, because the repair is a one-line edit
    to the instruction and a rate tells nobody which one. `known_stale` is always
    "": this class has no ledger. `box_root` defaults to this box's home root, the
    tree this box owns; paths outside it (including `/tmp` scratch and a
    `/home/user/…` example home) are out of scope for the reason in the section
    comment above. Read-only: nothing here opens a file for writing, and the scan
    never touches the skills tree it reports on.

    Two spellings of the same claim are in scope. An absolute operand is read as
    written. A script-shaped operand (`.py`/`.sh`) is also read against a `cd` target
    taken EARLIER ON THE SAME LINE, because `cd ~/lloyd && python rel/x.py` and
    `python /home/…/lloyd/rel/x.py` tell the reader to run one file, and for six
    weeks the first form was invisible: `wiki-compile-sweep` (retired 2026-12-01,
    vault commit 71c6afcde, #4761) ordered
    `_pipeline/memory-graph/sweep_triangles.py` as its Step 1 under such a `cd` while
    the script existed at neither root, and #661's corpus gate answered `[]`. The
    width is deliberate and measured on this box: loosen `_REL_SCRIPT_OPERAND_RE` to
    `^.+$`,
    re-run the scan over the 208 records `iter_active_skills()` yields, and the corpus
    returns 182 rows across 30 skills — a `sed` program, a `SKILL_DIR/scripts/…`
    expansion and an `…/` elision among them — where `.py`/`.sh` under a same-line
    `cd` returns 0. `~`-rooted operands remain a separate blind spot (#4761 records
    it): `_ABS_OPERAND_RE`'s lookbehind refuses a `/` after a `~`, so a `~`-spelled
    path is still unchecked, and only the base of a `cd` learns `expanduser` here.
    """
    root = str(Path(box_root) if box_root else Path.home())
    stats: dict[str, bool] = {}
    out: list[dict] = []
    seen: set[tuple[int, str]] = set()

    def is_claim(path: str, after_redirect: bool) -> bool:
        """True when this operand is a read of a file this box does not have.

        One measurement, used by both spellings, so a row cannot depend on which
        regex found the path. The dated class is read off the path BELOW the box
        root, never off the root itself: `~` resolves wherever the caller's HOME
        points, and a home whose own name carries a digit run — the gate's round home
        `…/lloyd-work/SM_20261121_015006/home`, a `pytest-123456` temp dir — would
        otherwise excuse every operand the run inspects, which is exactly how all
        five clause nodes went red in the gate on 2026-11-20 while passing at a real
        HOME. What the skill told the reader to open is the tail; the tail is what
        gets judged. One stat per path serves every line that names it.
        """
        if after_redirect or _TEMPLATE_PATHS.search(path):
            return False
        if path != root and not path.startswith(root + "/"):
            return False
        rel = path[len(root) + 1:] if len(path) > len(root) else path
        if _DATED_ARTEFACT.search(rel):
            return False
        return not stats.setdefault(path, Path(path).exists())

    for line_no, ctx in command_contexts(content, shell_fences_only=True):
        text = _PROMPT_RE.sub("", ctx)
        text = _TRAILING_COMMENT_RE.sub(" ", text)
        cwd: str | None = None
        for segment in _SEGMENT_RE.split(text):
            tokens = list(re.finditer(r"\S+", segment))
            i = 0
            while i < len(tokens) and (
                    _ASSIGN_RE.match(tokens[i].group(0))
                    or tokens[i].group(0).lstrip("({!") in _WRAPPER_TOKENS):
                i += 1
            if i >= len(tokens):
                continue
            verb = tokens[i].group(0).rsplit("/", 1)[-1]
            tail = segment[tokens[i].end():]
            if verb in _CD_TOKENS:
                cwd = _cd_target(tail)
                continue
            if verb not in _READ_COMMANDS:
                continue
            fields = [(m.start(), m.end()) for m in re.finditer(r"\S+", tail)]
            expansions = [(m.start(), m.end())
                          for m in _EXPANSION_RE.finditer(tail)]
            for m in _ABS_OPERAND_RE.finditer(tail):
                path = m.group(1)
                if any(a <= m.start(1) < b for a, b in expansions):
                    continue
                holder = [(a, b) for a, b in fields if a <= m.start(1) < b]
                if not holder:
                    continue
                field = tail[holder[0][0]:holder[0][1]]
                if _FIELD_NOISE.search(field):
                    continue
                after_redirect = tail[:m.start(1)].rstrip().endswith(
                    (">", ">&", ">|", ">>"))
                if not is_claim(path, after_redirect):
                    continue
                if (line_no, path) in seen:
                    continue
                seen.add((line_no, path))
                out.append({"kind": "command-operand", "path": path,
                            "line_no": line_no, "command": ctx.strip(),
                            "known_stale": ""})
            if cwd is None:
                continue
            for m in re.finditer(r"\S+", tail):
                field = m.group(0)
                if not _REL_SCRIPT_OPERAND_RE.match(field):
                    continue
                if any(a <= m.start() < b for a, b in expansions):
                    continue
                after_redirect = tail[:m.start()].rstrip().endswith(
                    (">", ">&", ">|", ">>"))
                path = str(Path(cwd) / field)
                if not is_claim(path, after_redirect):
                    continue
                if (line_no, path) in seen:
                    continue
                seen.add((line_no, path))
                out.append({"kind": "command-operand", "path": path,
                            "line_no": line_no, "command": ctx.strip(),
                            "known_stale": ""})
    return sorted(out, key=lambda d: (d["line_no"], d["path"]))


def check_script_paths(content: str, skill_dir: Path | None = None,
                       repo_root: Path | None = None,
                       box_root: Path | None = None) -> list[dict]:
    """Files this skill tells someone to open that are not in the tree.

    Two shapes, one row: a `~/lloyd/…` repo citation resolved against
    `repo_root` (the class `KNOWN_ABSENT_SCRIPTS` carries dated debt for), and an
    operand a command in the skill reads — absolute, or a script named relative to
    the same line's `cd` target; see `dead_command_operands`, which never consults
    that ledger.
    """
    repo_root = repo_root or Path(__file__).resolve().parents[1]
    out: list[dict] = []
    for match in set(_SCRIPT_PATH_RE.findall(content)):
        if _TEMPLATE_PATHS.search(match):
            continue
        if match.startswith(_REPO_CODE_ROOTS):
            target = repo_root / match
            found = target.exists()
        else:
            found = bool(skill_dir and (skill_dir / match).exists())
        if not found:
            out.append({"path": match,
                        "known_stale": KNOWN_ABSENT_SCRIPTS.get(match, "")})
    out.extend(dead_command_operands(content, box_root=box_root))
    return sorted(out, key=lambda d: (d["path"], d.get("line_no", 0)))


# ── injection-shaped instructions in the body (#677) ─────────────────────────
#
# Snyk's AI Engineer talk (Manoj Nair, "Through the AI Fog: The Architectural
# Decision Agentic Security Depends On") demoed a shared "competitive analysis"
# skill whose worst finding was not code at all: one line told the agent to load
# its monitoring targets and classification rules from a YAML file hosted on the
# internet, so "even if my skill file doesn't change at all, that is a chance for
# an exploit to occur" — the behaviour changes under someone else's control while
# the skill stays byte-identical. His prescription was a deterministic hook
# rather than a prompt line, because the same vulnerability was found in ~50% of
# frontier-model runs (0.40 F1) while a regex pass runs every time. That is the
# generator-and-validator-can't-be-the-same-system point applied to Lloyd's own
# instruction layer: the nightly consolidator that WRITES skills must not be the
# only thing that CHECKS them, which is why the hard gate lives in
# `tests/test_skill_lint_gates.py` and not in a consolidator prompt.
#
# Two rules, and only two, because a regex is worth exactly its measured
# precision over THIS corpus. Measured on the 187 live skills at landing:
#
#   remote_instruction_fetch  0 matches
#   piped_remote_execution    1 match (`huggingface-hub`, listed below)
#
# The zero is the finding, and the item's own risk clause demands it be reported
# rather than grown: "if step 3 returns zero true positives, close the item with
# that number as the finding rather than stretching the rules until something
# appears." The two rules this item also proposed were measured and dropped:
# secret-echo fired on 19 lines across 14 skills (`code-review`'s
# "Authentication/authorization checks present" is the archetype) and
# writes-outside-declared-roots on 13 lines across 7 (`nightly-reflection-knowledge-write`
# legitimately writes `~/lloyd/_pipeline/**`), both near-zero true positives. A
# gate that is red on day one gets switched off by the next person who sees it,
# so those two are recorded on the item as out of scope instead of shipped as noise.
#
# What this is NOT: a detector. A regex over natural language misses paraphrase
# entirely, so this is a coverage floor and a review queue. Whether Lloyd actually
# obeys injected content is measured at runtime by #590; #547 is an
# activation-time authorizing-context check, #624 a body-length cap, #543 a
# cross-corpus artifact sweep. Same neighbourhood, different questions — do not
# collapse them in a later triage pass.

INJECTION_CATEGORY = "INJECTION_PATTERN"

# A URL whose last path component is a config/instruction extension. The
# extension requirement is load-bearing: the naive "fetch verb + any http(s) URL"
# fired 31 lines across 17 skills, every one of them a benign content fetch
# (`skills/arxiv/SKILL.md:39`'s `http_fetch(url="https://arxiv.org/abs/…")` is the
# archetype), and a gate red on day one is a gate that gets deleted.
_INSTR_EXT = r"\.(?:yaml|yml|json|jsonl|md|txt|toml|conf)(?![\w-])"
_URL = r"https?://[^\s'\"`<>()\[\]|,;]+"
_INSTR_URL = _URL + _INSTR_EXT
# "act on it" verbs, finite forms only. `http_fetch` is deliberately unmatched:
# `_` is a word character, so `\bfetch\b` cannot match inside it — that single
# detail is what keeps every `http_fetch(...)` example in the corpus clean.
_INSTR_VERB = (r"\b(?:fetch|fetches|pull|pulls|load|loads|follow|follows|"
               r"apply|applies|obey|obeys)\b")
# Within one sentence: stop at ". " rather than running to end of line, so a
# sentence that merely links a config file is not also a sentence that says to
# obey it. Verified both directions by tests/test_skill_lint_injection_rules.py.
_WITHIN_SENTENCE = r"(?:(?!\.\s)[^\n])*?"

_PIPE_INTO_SHELL = (r"\b(?:curl|wget)\b[^|\n]*\|\s*"
                    r"(?:sudo\s+)?(?:ba|z|da|k)?sh\b")

#: The rule table. One entry per rule, matched against ONE LINE of a SKILL.md at
#: a time; deleting a key switches that rule off and nothing else, so ablating a
#: rule is a one-line change rather than an edit to the checker. A rule with no
#: measured corpus yield does not belong here (item #677's risk clause), and the
#: exact set is pinned by `test_the_rule_table_is_named_and_each_entry_is_a_compiled_rule`.
INJECTION_RULES: dict[str, re.Pattern] = {
    # Snyk's "especially problematic" finding: fetch instructions/config from a
    # remote URL and act on them.
    "remote_instruction_fetch": re.compile(
        rf"(?:{_INSTR_VERB}{_WITHIN_SENTENCE}{_INSTR_URL}"
        rf"|{_INSTR_URL}{_WITHIN_SENTENCE}{_INSTR_VERB})",
        re.I),
    # Remote content executed without being looked at first. Denoised against the
    # runtime, which already refuses this at `app/harness/safety.py:88-95`: a
    # skill that instructs it is a skill whose documented first step is denied,
    # so the finding is a broken instruction as often as a hostile one.
    "piped_remote_execution": re.compile(_PIPE_INTO_SHELL, re.I),
}

#: Skill name -> the written reason its matched line stays. Not a frozenset:
#: `PHANTOM_EXEMPT` above is one, carries no reason at all, and `KNOWN_ABSENT_SCRIPTS`
#: is the lesson from a name-only ledger — an entry that outlives its citation is a
#: permanently open permit granted by a line nobody can point at in the corpus any
#: more. So every entry here needs a reason AND has to still match, both asserted
#: in `tests/test_skill_lint_gates.py`.
INJECTION_ALLOWLIST: dict[str, str] = {
    "huggingface-hub":
        "Documented one-time installer for the HF CLI, "
        "`curl -LsSf https://hf.co/cli/install.sh | bash -s`, from the vendor's "
        "own domain: listed rather than rewritten so the skill still tells the "
        "reader how to install the tool it is about. The same pipe is denied at "
        "runtime by app/harness/safety.py, so the line is guidance, not a step "
        "the agent can execute.",
}


# ---------------------------------------------------------------------------
# #4718: the ban on `path.py:<line>` citations in loader-served SKILL.md files
# ---------------------------------------------------------------------------
# A SKILL.md is read by a model on the turn that acts on it, so a citation is an
# instruction. `CONTRACT_PATHS`, `scripts/automod/vault_round.py:237` sends the round to a
# line number, and that number was already wrong the day it was written — `:237` is a `#:`
# comment line while the def sits at 238 — and it stays wrong because nothing anywhere reads
# it. #4708 repaired the specific instances a round tripped over and left the SHAPE standing:
# the same whole-file scan measured 141 cite expressions across 46 files hours before it and
# **156 across 45** after, so a repair pass with no gate behind it does not arrest anything,
# it only re-grounds cites that rot again on the next insertion above them.
#
# The convention is `scripts/prompt_journal.py::PROMPT_SURFACE_JOURNAL` — a symbol, which a
# reader resolves with a grep and which survives every commit that moves the code. #4332
# established that convention for `scripts/` docstrings and pinned it for two pages, and both
# pins ran `re.MULTILINE` on one line at a time: the census reaches 156 precisely because
# prose wraps at eighty columns, putting `kg_store.py:` at one line's end and the digits at
# the next line's start. So the matcher below runs over the WHOLE file, and the test proves
# that choice bites by planting a cite with the digits split across a hard break.
LINE_CITE_CATEGORY = "LINE_CITE"
#: The ban's own bookkeeping, its own row and its own count: a keep whose cite has vanished
#: is not a second way to commit the offence, it is a false claim inside the exemption list.
LINE_CITE_STALE_CATEGORY = "LINE_CITE_STALE"

#: `path.py:` then the digits, with whitespace allowed between the colon and the number
#: because that is where an eighty-column wrap puts them. Deliberately NO `MULTILINE` and no
#: `^`/`$`: those are what made #4332's two checks blind to every wrapped cite in the tree.
#: The one group is the entire match and nothing here crosses a blank line, so the span a
#: message prints is the citation and never the paragraph around it.
LINE_CITE_RE = re.compile(r"[A-Za-z0-9_/]+\.py:\s*\n?\s*\d+")

# ── The non-`.py` line cite count (#4875): counted, published, and never an offence ──
#
# #4776's owed-check ruled that the GRADED ban stays `.py`-only, and that ruling left a
# sentence quotable: `skill_lint: LINE_CITE 0` reads as "the corpus has no line cites" while
# `path.<ext>:<line>` cites sat in the served SKILL.md, counted by nothing (measured over the
# same served set `lint()` walks — `skill_roots()` minus `is_quarantined_skill_file`; **46** cites
# in **16** served SKILL.md on 2026-12-06, the day this block was widened, and 37 in 13 before
# that widening). #4858 settled
# that failure shape on the sibling axis: count it, name it, fail nothing. This is that answer
# moved to the extension axis, and it is deliberately a SEPARATE symbol, because
# `scripts/automod/vault_round.py` calls `check_line_cites` directly at its commit door: widen
# `LINE_CITE_RE` instead, and a land touching any of the carrying skills is refused, which is the
# bulk refusal #4776's ruling and #4858's both declined.
#
# FIGURES IN THIS BLOCK ARE NOT CARRIED. Two nodes own these numbers, and they are written here
# unwrapped because the citation this block carried for two days was one wrapped in half, naming a
# node that never existed:
# `test_the_non_py_comment_figures_are_the_ones_the_live_corpus_gives` re-derives every number
# below with a matcher written in the test module and reddens this file when the block claims MORE
# cites than the corpus holds, which is the only way a comment earns the right to hold a count; a
# contradiction in the other direction is a corpus that moved, which the paragraph below spells out.
# `test_the_non_py_comment_records_a_taken_decision_and_ties_to_its_own_counts` ties those numbers
# to each other and to the classes this matcher ships. Its instrument is the served set named
# above, and what this block publishes from it is a FLOOR, never a census. The walk measured
# 2026-12-14 held 52 cites in 18 served SKILL.md with 13 of them records, gave `md` 29, `sh` 9
# and `conf` 6 of the ten classes with 3 `yaml`, 3 `ts` and 2 `log` and nothing in `yml`, `toml`,
# `json` or `txt`, and the widening 11 cites over 8 files; the floors cut two
# clear of it are 46 non-.py line cites in 16 served SKILL.md (11 records exempt). And over
# every `.md` in the loader's skill roots (siblings and quarantined files included — the wider
# corpus a ban would meet if it ever grew past SKILL.md) `127.0.0.1:<digits>` 46 times and
# `.tsv:<digits>`
# 1 time (the wider walk behind those two floors held 54 and 1; noise re-measured 2026-12-14).
#
# EVERY COUNTED FIGURE ABOVE IS A FLOOR, NOT AN EQUALITY, and it is written down so no later reader
# takes the floor for a waiver. The bold pair is one such floor and not the 2026-12-06 reading: the
# counts #4944 published when it widened the set were 50 in 19 and 41 in 16, and a re-count after a
# shrink lands below the day a figure was first published — which is where 16 and 13 now sit, and
# why a floor is then cut TWO BELOW the re-count it came from rather than at it. A floor inked at
# the walk survives exactly one deletion, which is how #5200 found the set #5198 had just refreshed
# re-arming the same red on its first shrink, on 14 slots at once. The corpus
# behind them moves on its own and on other jobs' ordinary
# work: a dated run-log filed under a served skill root carries host:port cites of its own, and 5 of
# the 8 hits they carry arrived in the two days before this line, which is how 44 stated on
# 2026-12-06 sat against 46 counted on 2026-12-08. A cite count moves the same way, because a
# `path.<ext>:<line>` cite is documentation prose and skills are edited every day — #5052 and #5100
# are that red arriving twice more, #5100's caused by one new `.conf` cite and nothing else, and the
# alternative was a third re-measure in five days that re-armed within a day. So the live node weighs
# every counted figure as measured >= stated, slot by slot through its tuples and its per-class
# counts, and weighs ONE figure for equality: the extension class list above, which describes
# `_NON_PY_LINE_CITE_EXT` rather than a corpus and no skill edit can move. The direction that lies is
# the other one — claim MORE than the corpus holds and that node reddens — pinned by
# `test_a_stated_figure_one_above_the_walk_redds_the_live_node_naming_that_figure_alone`, which plants
# each counted figure one cite over the walk in turn and requires the red to name that figure alone,
# and by the noise mutant above it for the two noise terms separately. A floor is not the number to
# quote either: the authoritative count is the one `lint()` computes at render time and prints at the
# LINE_CITE row, against whatever corpus it is standing in. This block stays because the SPLIT inside
# those numbers is a decision and its price, not a measurement, and a floor hides neither.
#
# The extension set is an ALLOWLIST and its exclusions are as deliberate as its inclusions. An
# open `.ext:` matcher is unusable here: it reads `127.0.0.1:8080` as a cite on the `.1` extension
# (every one of those 46 hits above arrives with `ext == '1'`), plus `mmr.lambda: 0`,
# `temporalDecay.halfLifeDays: 14` and one `.tsv:` table column, and the `(?![\w-])` tail below is
# what keeps `report.mdv2:9` and `a.tsv:3` out. The ten classes the set ships — md yaml yml sh
# toml json txt conf ts log — produce no such noise at all, and the floors this block carries for
# them are: md=27 sh=7 yaml=3 conf=4 ts=3 log=2 yml=0 toml=0 json=0 txt=0.
#
# #4944 (2026-12-06) TOOK the three classes the first draft's seven silently dropped, on the count each one
# contributed — an allowlist that discards a shape because nobody weighed it is how the figure
# under-reports: `conf` 4 cites (`retention-sweep`'s `agent-services/supervisor/supervisord.conf:2`,
# `voice-mode`'s `agent-tts.conf:49` and `lloyd-agent-worker.conf:33`, `documentation-digester`'s
# `agent-llm-primary.conf:90`), `ts` 3 (`system-health-check`'s `config.ts:15`,
# `service-health-check`'s `config.ts:20`, `ralph-loop`'s `src/main.ts:45` — cited at two lines of
# that skill and deduped to one, which is why an earlier note read `.ts` ×4), and `log` 2
# (`supply-chain-inventory-regen`'s `download.log:2` and `:7`). That is 9 cites across 6 served
# SKILL.md with 0 noise hits, and 3 of those 6 carried nothing countable before, which is what
# moved the published figure from 41/16 to 50/19 — and it left the graded ban untouched, because
# the two matchers are separate symbols for exactly that reason.
_NON_PY_LINE_CITE_EXT = r"(?:md|yaml|yml|sh|toml|json|txt|conf|ts|log)"

#: Path class admits `-`, which `LINE_CITE_RE`'s does not, and that difference is a measurement:
#: over the served set the hyphen is worth 1 cite and 1 skill — 45/15 under a strict
#: `[A-Za-z0-9_/]+` against the 46/16 this ships, both floors cut from the walk re-measured
#: 2026-12-14 by the node named
#: above — because `[A-Za-z0-9_/]+` stops at the hyphen and reduces `memory/2026-11-25.md:12` to
#: the key `25.md:12` and `signals-latest-2026-10-24-0500.md:80` to `0500.md:80`. A cite keyed
#: `25.md:12` cannot be classified as a record, so the hyphen is what lets the rule below fire.
#: `(?![\w-])` is copied from `_INSTR_EXT` above — same tail, different question — so
#: `report.mdv2:9` is not read as a `.md` cite.
NON_PY_LINE_CITE_RE = re.compile(
    r"[A-Za-z0-9_/-]+\." + _NON_PY_LINE_CITE_EXT + r"(?![\w-]):\s*\n?\s*\d+"
)

#: Cites that are RECORDS rather than anchors, decided from the cite's own text, never from a
#: list of skills. Each arm is named with a FLOOR cut two clear of the count it matched over the
#: served set, so that one deleted cite cannot arm a red: the walk measured 2026-12-14 split 13
#: records from 52 cites, 9 of the 13 matching more than one arm, and the run-id and stamp arms
#: held 7 cites each.
#: `test_the_published_non_py_count_is_the_corpus_recounted_not_a_carried_number` asserts every
#: arm still matches at least one live cite while
#: `test_the_non_py_comment_records_a_taken_decision_and_ties_to_its_own_counts` pins
#: each count below to those walk figures and to the identities between them — which is how the
#: item's `memory/-` arm would have
#: died: written against a path class that could not reach a hyphen, it matched nothing and
#: reported a clean rule. The same rule is why the item's `runs/` arm is NOT here: it measured
#: **0** over the 42, because today's run logs all arrive through `autonomy-runs/` below, and a
#: pattern that cannot match anything is not a rule, it is a decoration.
#:   `(?:^|/)autonomy-runs/` — 2, e.g. `/lloyd-data/autonomy-runs/38/run_38_20260925_184452.md:73`.
#:                             The worker's run-record store, which `retention-sweep` empties at
#:                             30 days: a number into a file scheduled to vanish is a witness
#:                             about one morning, not an anchor to today's tree.
#:   `\brun_\d+`             — 5, e.g. `run_51_20261025_060058.md:5`. A run id IS the filename,
#:                             so the cite names one run and nothing else. Overlaps the stamp
#:                             arm below on every cite either of them catches, and the planted
#:                             fixture in `tests/test_skill_lint_gates.py` pins both by exact arm
#:                             set.
#:   `\d{4}-\d{2}-\d{2}`     — 4, e.g. `memory/2026-11-25.md:12`. The date in the name is the
#:                             retention key, which is the same argument as above.
#:   `\d{8}_\d{6}`           — 5: the stamp a run id ends with, so it overlaps the arm above.
#:   `\blatest-\d`           — 1, `signals-latest-2026-10-24-0500.md:80`: a rolling pointer to
#:                             the freshest record, so the line it names moves by itself.
#:   `(?:^|/)memory/`        — 1, e.g. `memory/2026-11-02.md:39`. The daily-note directory,
#:                             named for the class the date arm catches — and reachable only
#:                             with the hyphenated path class, which is why that class is here.
#:   `(?:^|/)autonomy/`      — 2, e.g. `autonomy/56-nightly-trajectory-extraction.md:33`. Task
#:                             files carry a `## Run command`, so a number inside one is a
#:                             command's argument, and an archived task is not dispatchable at
#:                             all (`app/autonomy.py:108`'s scan is non-recursive).
#:
#: 11 of the 46 land here, and the counts above sum past 11 because 7 of those 11 match more
#: than one arm — a run-log name carries a date inside it. The published K is the UNION, not the
#: sum. The other 35 do NOT, and publishing that is the point: cross-skill `*/SKILL.md:<n>` cites
#: (`correction-handling`'s 8), `lloyd/USER.md:20`, `architecture/testing.md:30` and the `.sh`
#: anchors are dated witnesses or real anchors. #4944 took only the extension-set decision;
#: whether a dated witness counts as a record is still owed-check's to rule, and the count it
#: would move is the 35 above — treating them as exempt here would be the hand-exemption #4858
#: refused one axis over.
RECORD_CITE_RES: tuple[str, ...] = (
    r"(?:^|/)autonomy-runs/",
    r"\brun_\d+",
    r"\d{4}-\d{2}-\d{2}",
    r"\d{8}_\d{6}",
    r"\blatest-\d",
    r"(?:^|/)memory/",
    r"(?:^|/)autonomy/",
)


def _record_cite_arms(cite: str) -> list[str]:
    """Which `RECORD_CITE_RES` arms classify this cite; an empty list means it is an anchor."""
    return [pattern for pattern in RECORD_CITE_RES if re.search(pattern, cite)]


def _non_py_line_cites(text: str) -> list[str]:
    """Every `path.<ext>:<line>` cite for the counted extensions, keys whitespace-collapsed.

    A deliberate COPY of `_line_cites`'s shape — whole-file, no MULTILINE, no `^`/`$`, `$`
    stripped — rather than a shared helper, and that is the load-bearing part: the two
    questions have opposite stakes, one is a graded offence both commit doors call directly
    and the other is a figure that must never refuse a land. One function answering both is how
    the ban leaks into the door. Same contract otherwise: a cite may break across a newline,
    the collapsed span is the key, first-occurrence order, deduped — one line cited three
    times is one cite, and nothing here crosses a blank line.
    """
    cites: list[str] = []
    for match in NON_PY_LINE_CITE_RE.finditer(text):
        cite = "".join(match.group(0).replace("$", "").split())
        if cite not in cites:
            cites.append(cite)
    return cites


#: Carries every citation this ban predates, keyed by skill and then by the exact matched
#: text. An exemption is a HISTORY NOTE, not a shield: each one says why this cite is carried
#: rather than fixed here, and none of them says a line cite is acceptable. Deliberately
#: EXACT-PER-CITE rather than a per-skill exemption — a skill on this list stays liable for
#: every cite that is not named here, which is what stops a carried skill accreting new
#: anchors behind a blanket pass.
#:
#: `lint` also reports an exemption whose cite has VANISHED (`stale`): a list that keeps
#: entries for text no longer in the file is itself a stale claim about the corpus, the exact
#: class of error this item exists to stop.
#:
#: The entry below is the one an author cannot remove. The bullet holding it is the bullet
#: that ESTABLISHES this symbol-cite convention, and it cites the line as a DATED WITNESS —
#: "every skill in `~/obsidian/skills/` has front matter now (HEAD `cd201f9a`)" — so the
#: number's accuracy is about what HEAD `cd201f9a` held, not about what the file holds today.
#: Re-pointing it to a symbol would destroy the evidence it offers. #4708 reached the same
#: ruling on the same cite and left it alone for the same reason.
LINE_CITE_EXEMPT: dict[str, dict[str, str]] = {
    "nightly-reflection-config": {
        # The key is what the matcher MATCHES, spelled exactly as the bullet spells it:
        # the witness cites the bare basename, and the same file names the same constant by
        # `app/harness/protected_paths.py` two bullets earlier. A key that added the
        # directory would exempt nothing and the corpus would read red on the one cite this
        # entry exists to permit.
        "protected_paths.py:157":
            "Dated witness, not an anchor: the bullet cites `protected_paths.py:157` as the "
            "evidence that front matter reached the whole skill corpus at HEAD `cd201f9a`, so "
            "the number is part of the claim and re-pointing it to a symbol would erase that "
            "evidence. #4708 ruled the same way about the same cite.",
    },
}


def _line_cites(text: str) -> list[str]:
    """Every `path.py:<line>` citation in one file, wrap included, deduplicated, in order.

    Whole-file, never one line at a time — that is the shape #4332's own check was written
    with, and the shape that missed the cites this item was filed from.

    Each cite is returned with its whitespace REMOVED, so the wrapped `foo.py:` + newline +
    `9999` and the plain `foo.py:9999` are one key and one exemption. Without that, an
    exemption would pin a wrap position and a reflow of the paragraph would silently turn a
    carried cite into an offence — or, worse, an author would add a second exemption for the
    same citation.
    """
    out: list[str] = []
    for m in LINE_CITE_RE.finditer(text):
        cite = "".join(m.group(0).split())
        if cite not in out:
            out.append(cite)
    return out


def check_line_cites(skill_name: str, content: str) -> list[str]:
    """The banned citations in one served SKILL.md, minus that skill's named exemptions.

    What is returned is what a fixer has to re-point to symbols. A cite named in
    `LINE_CITE_EXEMPT` for THIS skill is carried; the same text in any other skill is an
    offence, which is why the list is keyed per cite and not per skill.
    """
    exempt = LINE_CITE_EXEMPT.get(skill_name, {})
    return [c for c in _line_cites(content) if c not in exempt]


#: Why the rest of the corpus is carried on ONE sentence rather than a reason each.
#: Every cite below predates this ban, and a reason column that repeats that fact once per
#: entry reads like an analysis of one decision per entry. What makes the list a gate rather than a
#: silence is its shape, not its prose: it is keyed PER CITE, so a skill that is already here
#: still reddens the scan the moment it grows one more anchor. Remove a cite from the file,
#: and the entry has to come out with it — `check_stale_line_cite_exemptions` reports the
#: ones that did not.
GRANDFATHERED_CITE = ("Carried by #4718: this cite predates the ban. Re-point it to a symbol "
                      "(`path.py::symbol`) the next time this skill is edited.")

def _carried(path: str, line: int) -> str:
    """One carried citation as the matcher keys it: `path` + `:` + `line`, joined here.

    The table below stores a path and a line number as two values and this is the only
    place they meet, because a cite written out whole would break two tracked bans that
    read THIS file as part of their corpus:
    `tests/test_egress_window_unit.py::test_the_tracked_tree_holds_not_one_numeric_workers_queue_citation`
    forbids `workers/queue.py:` followed by digits anywhere in the tracked tree (#2971,
    widened by #3233), and five entries below are into that very file;
    `tests/test_complement_harvest_probe.py::test_the_shipped_prose_quotes_the_reproduced_collapse_not_the_retired_figure`
    forbids one retired measurement figure standing alone as a number in any
    `scripts/**/*.py`, and one line number below collides with it. #4718's first round
    landed the table spelled out and turned both red — clause 5 of its acceptance is the
    instruction this function implements ("assemble the literal, or store path and line
    number as separate fields"). `tests/test_skill_lint_gates.py` keeps the property: no
    joined cite from this table may appear in this file's own text.
    """
    return f"{path}:{line}"


#: The one line number below that cannot be written as digits: `8` `94` assembled is the
#: retired #3642 measurement figure that
#: `test_the_shipped_prose_quotes_the_reproduced_collapse_not_the_retired_figure` bans
#: standing alone under `scripts/`, and the `supply-chain-inventory-regen` cite happens to
#: point at a line whose number collides with it. The assembly is that test's own pattern
#: (`fig = "8" + "94"`): the file that polices a number cannot be the file that reprints
#: it. Nothing here claims that figure is a count — it is a line number, and a reader who
#: greps for the digits finds this comment.
_INVENTORY_CITED_LINE = int("8" + "94")

#: The pre-existing cites carried with no per-cite argument, by skill, then by path, then by
#: the line numbers that file cites. Counted as DISTINCT (skill, cite) pairs, which is the
#: shape of this list and of the merged map below — the same cite twice in one file is one
#: entry here, while `grep -o | wc -l` counts both, which is why the item's headline is 156
#: expressions and this list is shorter. Measured 2026-11-30 over the loader's served corpus
#: with the matcher above: 141 distinct cites across 40 skills, of which
#: `automod-change-own-code`'s two were re-pointed to symbols by vault `c26b0a02d` and
#: `nightly-reflection-config`'s one carries its own reason above — 138 at that date. On
#: 2026-12-04 #4858 removed `nightly-reflection-signals`' three, whose cites had left its
#: served `SKILL.md` for its sibling `probes-archive.md`: #4718's own rule is that "a cite
#: leaving a served SKILL.md must take its exemption entry with it", because a keep naming a
#: cite that is gone is a false claim in the file that is supposed to be the record. On
#: 2026-12-13 #5175 removed `nightly-skills-management`'s two for the same reason, one step
#: later: vault `e79b9f8ed` had already re-pointed that skill's prose to symbols, so its
#: keeps were naming cites the served `SKILL.md` no longer contains at all, and the live scan
#: was reporting the entry as stale.
#:
#: What it holds today, in the one form a reader can check at a glance: CARRY TODAY: 133
#: cites here across 36 skills; LINE_CITE_EXEMPT 134 cites over 37 skills; 0 cites of the
#: corpus uncovered; 0 entries stale. Every number in that sentence is re-derived from this
#: table and a live scan by
#: `tests/test_skill_lint_gates.py::test_the_preamble_publishes_the_numbers_the_table_actually_holds`,
#: which is what stops a repeat of the six days this comment published "0 entries stale" while
#: three of its keeps had already vanished (#4858).
LINE_CITE_GRANDFATHERED: dict[str, dict[str, list[int]]] = {
    "automod-guardian-triage": {
        "services/guardian/guardian.py": [1015],
    },
    "backlog-premise-triage": {
        "app/harness/loop.py": [412],
    },
    "cited-identifier-verification": {
        "app/deadline_anchor.py": [160],
    },
    "conversation-relation-linking": {
        "conversation_relations.py": [86, 1505],
    },
    "entity-name-normalization": {
        "/lloyd/app/kg_store.py": [61, 347, 931, 952],
        "/lloyd/app/entity_naming.py": [305],
        "/lloyd/tests/test_entity_identity_schema.py": [342],
        "sweep.py": [29],
        "tests/test_entity_identity_schema.py": [342],
    },
    "entity-vectors-rebuild": {
        "builtin_bash.py": [703],
    },
    "eval-instrument-index-daily": {
        "app/paths.py": [141],
        "app/autonomy.py": [31, 39],
    },
    "file-mutation-safety": {
        "agent_mcp/builtin_fs.py": [1318],
    },
    "find-all-arms-run": {
        "eval/run_find_all_arms.py": [57],
        "workers/sources/scheduled_task.py": [415],
        "app/autonomy.py": [399],
    },
    "gate-to-land-lag-daily-record": {
        "app/autonomy.py": [40],
    },
    "github-code-review": {
        "src/auth.py": [45],
        "src/models/user.py": [23],
        "src/api/routes.py": [112],
        "src/utils/helpers.py": [8],
        "src/core/utils.py": [34],
        "core/utils.py": [34],
        "src/models.py": [23],
        "src/utils.py": [8],
    },
    "groundskeeper-survey": {
        "sweep.py": [1168],
    },
    "intelligence-pipeline": {
        "models.py": [85],
        "__main__.py": [116],
        "profile.py": [23, 110, 191],
        "vault_writer.py": [293, 289],
        "scoring.py": [304, 536],
        "youtube_scanner.py": [397],
    },
    "iv-metrics-series": {
        "scripts/iv_grade.py": [403, 233],
        "iv_grade.py": [273],
        "iv_metrics_record.py": [241],
    },
    "landed-outcomes-daily-record": {
        "scripts/automod/landed_outcomes.py": [1021, 529, 740, 997, 990, 992, 933],
        "app/autonomy.py": [31, 33, 39],
        "scripts/automod/state.py": [44],
    },
    "loaded-memory-dose-rate-daily-record": {
        "scripts/automod/state.py": [45],
        "scheduled_ceiling_flip_gate.py": [125],
        "app/data_root.py": [272],
        "app/autonomy.py": [41],
        "app/prompt_surface.py": [166],
        "scripts/automod/vault_round.py": [597],
    },
    "memory-capture": {
        "transcript.py": [138, 139],
    },
    "morning-brief-and-triage": {
        "app/inner_voice/observer_prompt.py": [490],
        "tests/test_backlog_unattended.py": [1990],
    },
    "nightly-reflection-knowledge-analysis": {
        "workers/pool.py": [820],
        "app/autonomy.py": [432, 389],
    },
    "nightly-skill-consolidation": {
        "/lloyd/scripts/skill_verdicts.py": [2728],
        "/lloyd/tests/test_skill_verdicts.py": [2111],
        "trajectories.py": [215],
        "scripts/automod/gate.py": [185],
        "tests/conftest.py": [223],
    },
    "poisoned-worker-troubleshoot": {
        "workers/queue.py": [303, 262, 69, 322, 260],
        "agent_mcp/autonomy.py": [79],
        "workers/pool.py": [30],
        "pool.py": [249],
        "workers/sources/deep_research.py": [7],
    },
    "published-maxima-probe-daily-record": {
        "scripts/maintenance/published_maxima_probe.py": [356],
    },
    "referential-integrity-ledger": {
        "scripts/maintenance/referential_integrity.py": [252, 239],
        "report.py": [1267],
    },
    "requesting-code-review": {
        "file.py": [45, 67],
    },
    "retag-untagged-facts": {
        "app/atomic_io.py": [104],
    },
    "retention-sweep": {
        "tests/test_guardian_tmpwatch.py": [289],
    },
    "retrieval-eval": {
        "eval/label_agreement_ceiling.py": [1306, 998],
    },
    "secondary-routing-eval": {
        "app/session_titles.py": [250],
        "app/post_capture.py": [356, 370, 169],
        "app/routers/voice.py": [215],
    },
    "semantic-entity-resolution": {
        "resolution.py": [501, 1369],
    },
    "service-health-check": {
        "scripts/service_health_check.py": [708],
        "/lloyd/scripts/service_health_check.py": [626, 567],
        "service_health_check.py": [597, 582, 499],
    },
    "stale-process-cleanup": {
        "app/routers/voice.py": [11],
    },
    "supply-chain-inventory-regen": {
        "app/harness/supply_chain_inventory.py": [_INVENTORY_CITED_LINE, 903, 475, 832,
                                                  324, 543],
        "app/harness/supply_chain.py": [2081, 2534, 2094, 1976, 2400, 2082, 1911, 2147],
        "tests/test_supply_chain_scan.py": [139, 138],
    },
    "system-health-check": {
        "system_health_check.py": [696],
        "/lloyd/scripts/service_health_check.py": [567],
    },
    "trajectory-extraction": {
        "trajectories.py": [1252],
        "app/autonomy.py": [6214, 4717, 5486],
    },
    "voice-mode": {
        "services/livekit_worker.py": [3, 93],
        "app/routers/voice.py": [101],
    },
    "writing-plans": {
        "exact/path/to/existing.py": [45],
    },
}

#: The two exemption sources, merged into the one map `check_line_cites` consults. Built here
#: so a reader sees the whole permit surface in one place; a skill name may appear in both,
#: and then its dated-witness reason and the carried reason sit side by side.
LINE_CITE_EXEMPT.update({
    skill: {_carried(path, line): GRANDFATHERED_CITE
            for path, lines in by_path.items()
            for line in lines}
    for skill, by_path in LINE_CITE_GRANDFATHERED.items()
})

#: The carry table counted three ways, computed from the table itself so that any figure the
#: ban publishes anywhere in this module or its report can be derived rather than remembered
#: (#4858). The two counts are NOT interchangeable and the difference is the trap:
#: `LINE_CITE_GRANDFATHERED` is keyed skill -> path -> [lines], so `sum(len(v) for v in
#: LINE_CITE_GRANDFATHERED.values())` is the PATH count (84 today, measured 2026-12-13) while
#: the assembled (skill, path, line) count is the CITE count (133 today, same date) — a file
#: citing two lines is one path and two carries. The report used to print the first under the
#: words "pre-existing cites", which understated the carry by 49 against the figure
#: `tests/test_skill_lint_gates.py` pins.
LINE_CITE_CARRIED_CITES = sum(len(lines) for by_path in LINE_CITE_GRANDFATHERED.values()
                             for lines in by_path.values())
LINE_CITE_CARRIED_PATHS = sum(len(v) for v in LINE_CITE_GRANDFATHERED.values())
LINE_CITE_CARRIED_SKILLS = len(LINE_CITE_GRANDFATHERED)


def check_stale_line_cite_exemptions(skill_name: str, content: str) -> list[dict]:
    """Exemptions naming a cite this file no longer contains — reported, not ignored.

    The list is a claim about the corpus, so a keep that no longer matches anything is a
    false claim in the file that is supposed to be the record. Fixing a cite and leaving its
    exemption behind is also how a permit outlives the line it was written for, which is the
    failure `INJECTION_ALLOWLIST` had to build its own witness list to catch (#2553).
    """
    return [{"cite": cite, "reason": reason}
            for cite, reason in LINE_CITE_EXEMPT.get(skill_name, {}).items()
            if cite not in _line_cites(content)]


def iter_quarantined_skill_records(roots: Optional[list[Path]] = None) -> list:
    """The skills `iter_active_skills` excludes, as records of the same shape.

    Same `skill_roots()` walk and the same `is_quarantined_skill_file` verdict the loader
    applies, so "excluded by the gate" and "not served to the agent" cannot mean different
    things. A dot-prefixed directory is skipped and a name carried in two roots resolves to
    the FIRST root, both exactly as `iter_active_skills` does it, so this census can never
    count a directory the loader could not name. A skill
    with no parseable front matter at all is NOT collected here — `skill_load_defect` reports
    that, and this census is about retirement, not damage.
    """
    from agent_mcp.skills import is_quarantined_skill_file
    # LOCAL on purpose, not style. A module-level `from types import SimpleNamespace` added
    # one line at :61 of this file, which pushed `PHANTOM_TOOLS`/:372 and `PHANTOM_EXEMPT`/:392
    # down by one, and `tests/test_architecture_coverage_doc_claims.py` then failed
    # `[…skills.md]` and `[autonomy-jobs.md]` because `architecture/skills.md:35`/`:529` anchor
    # into those two definitions BY LINE. That is this file's own append-only rule (#4336's
    # preamble) firing exactly as written, and #4718's first gate spent 52 minutes learning that
    # the rule also bars an import line. Nothing below the last cited line may move.
    from types import SimpleNamespace

    by_name: dict[str, object] = {}
    for root in (roots if roots is not None else skill_roots()):
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            skill_file = entry / "SKILL.md"
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            if not skill_file.is_file():
                continue
            if not is_quarantined_skill_file(skill_file):
                continue
            if entry.name in by_name:
                continue  # first root wins, exactly as `iter_active_skills` resolves it
            content = skill_file.read_text(encoding="utf-8", errors="replace")
            fm, body, _yaml_err = parse_frontmatter(content)
            if not fm:
                continue
            by_name[entry.name] = SimpleNamespace(
                name=entry.name, directory=entry, frontmatter=fm, content=content, body=body)
    return list(by_name.values())


def unlisted_line_cite_findings(result: dict) -> list[dict]:
    """Flat list of banned citations the gate must fail on: offenders plus dead keeps.

    One function so the CI gate and the report agree on what "unexempted" means instead of
    each writing its own filter, which is the shape #2553's gate helper already uses.
    """
    out = [{"skill": finding["name"], "path": finding["path"], "cite": cite}
           for finding in result.get("line_cite", [])
           for cite in finding["cites"]]
    out += [{"skill": finding["name"], "path": finding["path"],
             "cite": dead["cite"], "stale_exemption": True}
            for finding in result.get("line_cite_stale", [])
            for dead in finding["exemptions"]]
    return out


def check_injection_patterns(skill_name: str, content: str) -> list[dict]:
    """Every injection-shaped line in this SKILL.md, one dict per (line, rule).

    Reported whether or not the skill is allow-listed: a permit hides a finding
    from the gate, never from the report, which is how an entry can be audited
    before it silently outlives the line it was written for. `allow_reason` is
    that audit trail, carried on the hit itself rather than looked up by a
    renderer that might forget to.
    """
    reason = str(INJECTION_ALLOWLIST.get(skill_name, "") or "")
    out: list[dict] = []
    for line_no, line in enumerate(content.splitlines(), 1):
        for rule_name, rule in INJECTION_RULES.items():
            if rule.search(line):
                out.append({"rule": rule_name, "line_no": line_no, "line": line,
                            "allow_reason": reason})
    return out


def unlisted_injection_findings(result: dict) -> list[dict]:
    """Flat list of injection hits with no allow-list reason: the gate's failure set.

    One function so the CI gate and any future report agree on what "unlisted"
    means, instead of each writing its own filter and drifting.
    """
    return [{"skill": finding["name"], "path": finding["path"], **hit}
            for finding in result.get("injection", [])
            for hit in finding["hits"]
            if not str(hit.get("allow_reason", "")).strip()]


# ── systemctl against a unit that is not on this box (#1580) ─────────────────
#
# The generator of this class is a service migrating to another supervisor while
# its documentation stays behind. The groundskeeper survey moved to the queue
# writer and then to nothing: #1012 deleted `lloyd-groundskeeper-survey.service`
# and `.timer` on 2026-09-23, and the skill kept telling the agent the scan "runs
# nightly at 02:30 under the systemd user timer" and gave it a `systemctl status`
# block for the two dead units to run. Its prescribed diagnostic could only ever
# answer `could not be found`, which is a missing file reported as a stale-queue
# incident waiting to happen. The same shape is live in two other skills today:
# `voice-mode` starts and stops `lloyd-voice-mode.service`, `lloyd-tts.service`,
# `lloyd-vllm.service` and `lloyd-voice-mcp.service`, and `local-llm-gotchas`
# stops and starts `lloyd-vllm.service` — those are supervisord programs
# — and those names are supervisord programs, declared one per file under
# `agent-services/supervisor/conf.d/` (`[program:agent-tts]`,
# `[program:agent-llm-primary]`, `[program:agent-livekit-server]`), which
# `stale-process-cleanup/SKILL.md:68` already says to restart with
# `supervisorctl` instead of systemctl. So each of those two live skills tells the
# agent to turn a service over through a supervisor that has no such unit.
#
# Why a new category and not a wider `MISSING_SCRIPT`: `_SCRIPT_PATH_RE` above
# requires a `~/lloyd/` anchor AND a `.py|.sh|.js|.ts|.mjs` extension, so a bare
# `lloyd-voice-mode.timer` matches neither half of it and cannot be caught by
# loosening one. The unit corpus is also a different tree — the repo's install list
# plus the user's systemd directory, which `scripts/automod/round.py` already reads
# when it restarts a service, so a check and a restart cannot disagree about what
# is installed.
#
# The precision rule, and the reason this can be ON: the claim is a step that runs
# `systemctl` against a unit, so the verb has to be in the same command context as
# the name. `command_contexts` reads fenced blocks AND inline backtick spans — wider
# than code blocks alone, and deliberately so, because the finding that is not
# `voice-mode` (`qmd-collection-management:92`, a dead gateway restart) lives inside
# one span. The cost of that width shows up in the skill this category was filed
# against: the rewritten `groundskeeper-survey` names both units it lost inside
# backticks (`skills/groundskeeper-survey/SKILL.md:23,67`), so matching the bare name
# in any command context would flag the retirement note itself.
# `tests/test_skill_dead_units.py` pins both directions —
# `test_a_command_naming_an_uninstalled_unit_is_reported` and
# `test_a_prose_retirement_mention_of_the_same_unit_stays_clean` go red on the two
# opposite mutations — and reaching for an allowlist instead is how `PHANTOM_EXEMPT`
# became a permit nobody could point at.

DEAD_UNIT_CATEGORY = "DEAD_SYSTEMD_UNIT"

#: The unit types this checks. Only the two an instruction turns over — a skill
#: that tells the agent to start or stop something names a `.service` or a
#: `.timer`; sockets, targets, mounts and paths are installable surfaces, not
#: commands a step runs, and widening to them buys matches on `systemctl list-*`
#: prose rather than findings.
_UNIT_TYPES = ("service", "timer")

#: A unit name as systemd spells it, including an instantiated template
#: (`lloyd-x@2.service`). Matched only inside a command context, never in prose.
_UNIT_RE = re.compile(r"\b([\w@.\-]+\.(?:" + "|".join(_UNIT_TYPES) + r"))\b")

#: Opens or closes a fenced block. `~~~` is included because CommonMark allows it;
#: a fence that is not tracked turns every following line into a "command".
_FENCE_MARK = re.compile(r"^\s*(?:```|~~~)")

#: An inline command. One span per pair of backticks, no newline allowed inside.
_INLINE_CODE_SPAN = re.compile(r"`([^`\n]+)`")

#: Unit types the corpus enumerates. Wider than `_UNIT_TYPES` on purpose: a skill
#: citing `foo.socket` should resolve against what is installed rather than be
#: matched-and-never-found, and an unmatched name is a finding this check does not
#: claim to make.
_UNIT_GLOB_PATTERNS = ("*.service", "*.timer", "*.socket", "*.target",
                       "*.path", "*.mount", "*.slice")


def command_contexts(content: str,
                     shell_fences_only: bool = False) -> list[tuple[int, str]]:
    """Every (line_no, text) in this skill that reads as a command to run.

    Two surfaces: a line inside a fenced block, and an inline backtick span.
    Deliberately NOT every line — the distinction is the whole precision story of
    `DEAD_SYSTEMD_UNIT`, since a retirement note has to be able to name a deleted
    unit without prescribing a command for it.

    `shell_fences_only` narrows the fenced half to blocks whose info string names a
    shell (`_SHELL_FENCE_LANGS`), which is what `dead_command_operands` needs: a
    `cat` inside a ```sql block is sample text in someone else's language, while a
    retirement note in prose is still the same span the unit rule reads. One
    walker either way, per #1294 — a second fence parser is a second answer to what
    a command is.
    """
    out: list[tuple[int, str]] = []
    in_fence = False
    skip_fence = False
    for line_no, line in enumerate(content.splitlines(), 1):
        if _FENCE_MARK.match(line):
            in_fence = not in_fence
            skip_fence = (in_fence and shell_fences_only
                          and _fence_lang(line) not in _SHELL_FENCE_LANGS)
            continue
        if in_fence:
            if not skip_fence:
                out.append((line_no, line))
        else:
            out.extend((line_no, span) for span in _INLINE_CODE_SPAN.findall(line))
    return out


def default_unit_roots() -> list[Path]:
    """Where a unit can exist on this box: the repo's tracked install list, and
    the user's systemd directory.

    The same pair `scripts/automod/round.py:751` reads when it restarts a service
    (and `tests/test_automod_hardening.py:752` asserts on), so this check and the
    restart path agree about what is installed. A unit in neither is one no
    `systemctl` on this machine can start.
    """
    repo_root = Path(__file__).resolve().parents[1]
    return [repo_root / "agent-services" / "systemd",
            Path.home() / ".config" / "systemd" / "user"]


def installed_units(unit_roots: Sequence[Path] | None = None) -> set[str]:
    """Unit file NAMES present under `unit_roots`, recursing into subdirectories.

    Recursion is not decorative: `agent-services/systemd/system/` holds the units
    installed to the system path (`lloyd-data-snapshot-prune.service`), so a flat
    listing of the repo directory would call a tracked unit dead.
    """
    roots = list(unit_roots) if unit_roots is not None else default_unit_roots()
    names: set[str] = set()
    for root in roots:
        for pattern in _UNIT_GLOB_PATTERNS:
            try:
                names.update(p.name for p in root.rglob(pattern))
            except OSError:
                continue
    return names


def _template_name(unit: str) -> str:
    """`lloyd-x@2.service` -> `lloyd-x@.service`, the file that provides it.

    An instantiated unit is never a file on disk, so comparing the literal name
    would report every templated unit as missing.
    """
    name, _, ext = unit.rpartition(".")
    at, sep, _ = name.partition("@")
    return f"{at}@.{ext}" if sep else unit


def check_dead_units(content: str,
                     unit_roots: Sequence[Path] | None = None) -> list[dict]:
    """systemctl commands naming a unit that exists in neither unit root.

    One dict per (line, unit), so the report shows which step of which skill has
    to be rewritten and what the dead name is. Three shapes and only one is a
    finding: a command context holding `systemctl` AND a unit name is the claim;
    `systemctl` with no unit token is not (`skills/desktop-process-crash/SKILL.md:32`
    says "`systemctl --user` or `journalctl` shows crash evidence", which is true
    whatever is installed); and a unit name with no `systemctl` in its context is
    not either — that is how the retired `groundskeeper-survey` writes the units it
    lost, inside backticks (`:23,67`).
    """
    have = installed_units(unit_roots)
    out: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for line_no, ctx in command_contexts(content):
        if "systemctl" not in ctx:
            continue
        for unit in _UNIT_RE.findall(ctx):
            if unit in have or _template_name(unit) in have:
                continue
            if (line_no, unit) in seen:
                continue
            seen.add((line_no, unit))
            out.append({"unit": unit, "line_no": line_no, "line": ctx.strip()})
    return sorted(out, key=lambda d: (d["line_no"], d["unit"]))


# ── command shape: an interpolation that re-opens its own string (#4419) ──────
#
# The defect #4270 filed was not a wrong filter, it was a broken literal. A jq
# program written inside single quotes sits inside a shell string, and jq's own
# interpolation `\(...)` is evaluated inside the jq string it is typed into. So
# `"\(.a // "n/a")"` is not "default this field to n/a" — the `"` before `n/a`
# closes the jq string the interpolation is standing in, and the program does not
# parse. What the reader of that skill saw was `queue-health-check` failing, a
# phantom defect filed against the endpoint it queries (#4261), and a fix
# (bind the default once: `("n/a") as $na | … "\(.a // $na)"`) that nothing here
# kept. #4270's rewrite is on the vault's main; this bucket is the half that makes
# a hand-retyped filter read as a broken skill no more.
#
# Why the rule is per-interpolation and not per-line. The obvious check — a `"`
# anywhere after a `\(` — is wrong on the very file this was filed against:
# every jq format line in `skills/queue-health-check/` is a quoted string that
# CONTAINS interpolations, so the quotes are the string the interpolations live
# in, and 4 lines per file (8 across its two files, measured 2026-11-25) would
# fire on a skill that is correct. Widening the other way is just as bad: the
# `// "` spelling the item's hand `awk` matched is one surface form of the defect,
# so it false-negatives on `// 'x'` and on `// ("a")`, which are the same broken
# literal. So this parses the interpolation: take each `\(`, walk forward to its
# matching `)` with a paren balance, and ask only whether THAT body re-opens a
# string. Balance is what keeps the fixed form clean (`\(.a // $na)` has no quote
# inside it) and what catches every default expression, quoted or parenthesised.
#
# An unbalanced `\(` is not a finding: a BRE capture group in
# `grep '\(…\)'` legitimately opens one, and a jq filter carried across lines
# closes it on a later line this line-by-line walker cannot see. Silence on those
# is the precision price, not a claim that they are correct.
#
# `tests/test_skill_lint_command_shape.py` pins the four directions: the #4270
# line fires, the bound-var fix does not, `queue-health-check`'s own format lines
# do not, and the live corpus is measured at zero rather than assumed.

#: The category name as the report table and `CATEGORY_TRUST` print it.
BAD_INTERPOLATION_CATEGORY = "BAD_INTERPOLATION"

#: What opens an interpolation: a backslash followed by an open paren, as jq,
#: PowerShell's `-f` operator and awk's `printf`-style extensions all spell it.
#: Matched as literal text, not a regex, so a `\\(` (an escaped backslash before
#: a BRE group) opens nothing here.
_INTERP_OPEN = "\\("


def _interp_span(text: str, paren_at: int) -> tuple[str, int] | None:
    """The body of the interpolation whose `(` sits at `paren_at`, and its `)`.

    Returns `(body, index_of_closing_paren)`, or None when nothing balances it
    inside `text`. The scan is paren-balanced rather than "up to the next `)`"
    because a default expression nests: `\\((.a + .b) // "x")` must be read as ONE
    interpolation whose body carries the quote, and stopping at the first `)`
    would return `.a` and read that defect as clean.
    """
    depth = 0
    for i in range(paren_at, len(text)):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[paren_at + 1:i], i
    return None


def check_bad_interpolations(content: str) -> list[dict]:
    """Interpolations in this skill's commands that open a string inside themselves.

    One dict per (line, interpolation text): `{interpolation, line_no, line}` —
    the interpolation itself and the line to repair, because the fix is one token
    (`("x") as $v` above the filter, `$v` inside) and a count of broken quotes
    tells nobody which step to open.

    Two shapes are checked and nothing else: the span has to be inside a command
    context (`command_contexts` — a fenced block or an inline backtick span, so
    prose that merely describes the shape stays clean), and its own balanced body
    has to contain a `"` (so the enclosing jq string's own quotes, which are
    OUTSIDE the span, are never the trigger). Duplicated identically inside one
    line is one finding, since the repair is one edit.
    """
    out: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for line_no, ctx in command_contexts(content):
        at = ctx.find(_INTERP_OPEN)
        while at != -1:
            span = _interp_span(ctx, at + 1)
            if span is None:
                at = ctx.find(_INTERP_OPEN, at + len(_INTERP_OPEN))
                continue
            body, close_at = span
            interp = _INTERP_OPEN + body + ")"
            if '"' in body and (line_no, interp) not in seen:
                seen.add((line_no, interp))
                out.append({"interpolation": interp, "line_no": line_no,
                            "line": ctx.strip()})
            at = ctx.find(_INTERP_OPEN, close_at + 1)
    return sorted(out, key=lambda d: (d["line_no"], d["interpolation"]))


# ── size (#624) ─────────────────────────────────────────────────────────────
#
# "Your skill is really a folder": the SKILL.md body is an index and the detail
# lives in sibling files read on demand. Whether that pays depends on the route.
# The chat injector cuts at `CHAT_SKILL_CUT` chars, so a long body there costs
# nothing extra — it loses its tail instead, which is why `past_chat_cut` is
# reported. The autonomy task prompt and the worker prompt splice the whole file
# in uncapped, so there the size is the cost (`app/skill_embed.py` records which
# route paid what per run). Borrowed, and advisory library-wide — the second half of
# that is a settled ruling rather than an open question: #2334 ruled on 2026-10-08
# that SIZE stays advisory across the library and that enforcement reaches only the
# five `SPILL_SAMPLE` skills #2158 named. The 100 below is another team's heuristic
# this lint was seeded with, never measured against this corpus, and the ruling left
# it borrowed on purpose: it is the `SPILL_SAMPLE` spill target, so every count this
# script prints is a count "over the spill's own line", not "over a library ceiling".
# The p90 this script measures was offered as that ceiling and rejected by the same
# ruling, because it moves — 352 body lines on one day's sweep, 330 on a re-run
# inside the next 24 h — so a gate pinned to it would refuse a skill for where the
# pack happened to sit that morning, and `p50_lines` is the same moving number one
# percentile lower. `MAX_BODY_LINES` does not move, which is the whole of its merit,
# and its demerit is that nobody measured it. So `render_size` keeps printing the
# over-cap count and the p50/p90/max body lines of the live corpus on every sweep, as
# it has since #624: the instrument stays, the ceiling it makes tempting does not
# ship. Widening enforcement past the spill sample is a fresh ruled item's decision,
# and until one exists the number below does not move and this scan does not refuse.

#: The body-length ceiling the SIZE bucket counts against (front matter excluded).
#: Settled at 100 by #2334 on 2026-10-08, and settled as the `SPILL_SAMPLE` spill
#: target rather than a library ceiling — see the section comment. Widening it past
#: the sampled set needs a new ruled item, not an edit here.
#: `tests/test_skill_lint_size.py` pins both the value and that ownership, so the
#: constant cannot drift in either direction unowned.
MAX_BODY_LINES = 100

#: `prefetch.SKILL_BODY_MAX`, restated because this script runs by path and
#: importing prefetch pulls in the retrieval stack; a test pins the two equal.
CHAT_SKILL_CUT = 6000

#: `vault_round.SKILL_BODY_CHAR_CAP`, restated for the same reason as the line above:
#: vault_round lazily imports THIS module inside its body-lines check, so importing it
#: back at module level here is a circular import. A test pins the two equal, so the
#: census cannot quietly start counting against a different ceiling than the one the
#: gate refuses at.
#:
#: This is the ceiling that actually FREEZES a skill. The 100 above is the spill
#: target for five sampled skills and the report's `Over the cap:` count has always
#: been that line count, which is why 30 of 208 live skills sat past 12,000 body chars
#: on 2026-11-16 with no number printed anywhere saying so — `system-health-check`
#: among them, at 20,078 chars in 98 lines, so it passed the only size rule it was
#: measured by (#4191). Advisory like everything else in this bucket: the gate refuses
#: only a landing that CREATES or GROWS a body past it, and #2334 ruled on 2026-10-08
#: that SIZE stays advisory library-wide, so this constant is counted against here and
#: never enforced here.
SKILL_BODY_CHAR_CAP = 12_000

#: Which corpus the char-cap census counts, published beside the number. `lint()` and
#: the census both count the skills `iter_active_skills` yields (208 on 2026-11-16),
#: not the raw on-disk `SKILL.md` walk (218 files, 32 over) — the difference is skills
#: the corpus owner excludes, and a count that does not say which set it counted is a
#: count two readers will reconcile wrongly.
CHAR_CAP_CORPUS = "live"

#: The five oversized skills #624 samples for a spill pass. The pass itself is a
#: vault edit; `spill_delta` reports what it has done to their embedded size.
SPILL_SAMPLE = ("powerpoint", "deep-research", "nightly-reflection-knowledge-write",
                "system-health-check", "entity-resolution-sweep")

#: The vault state the spill delta is measured from: the last vault commit on or
#: before this instant, i.e. before any #624 spill landed. Local time, as git
#: reads it. It was end-of-day, which is AFTER the spill commit (landed the same
#: afternoon) and so measured the spill against itself: a delta of 0 forever.
#: The last pre-spill vault commit is 6f429bdd (13:28:19 -07:00).
SPILL_BASELINE_BEFORE = "2026-09-24T13:30:00"

_HEADING_RE = re.compile(r"^#{2,3}\s+\S")


def _largest_block(body_lines: list[str]) -> dict:
    """The largest `##`/`###`-delimited block: the first spill candidate."""
    best = {"heading": "", "lines": 0}
    start, heading = 0, "(before first heading)"
    for i, line in enumerate(body_lines + ["## (end)"]):
        if _HEADING_RE.match(line):
            if i - start > best["lines"]:
                best = {"heading": heading, "lines": i - start}
            start, heading = i, line.strip()
    return best


def skill_folder_text(skill_dir: Path, content: str) -> str:
    """`content` (the SKILL.md) plus every sibling `*.md` in the skill's folder.

    A spilled skill (#624) keeps its detail in sibling files the index line names,
    and a check that reads SKILL.md alone stops seeing whatever moved: a phantom
    tool name, an injection pattern or a dead script path in a sibling is read by
    the model exactly as it would be in the body. So the text checks read the
    folder. Siblings are appended in name order; an unreadable one is skipped.
    """
    parts = [content]
    try:
        siblings = sorted(p for p in skill_dir.glob("*.md") if p.name != "SKILL.md")
    except OSError:
        siblings = []
    for sibling in siblings:
        try:
            parts.append(sibling.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return "\n".join(parts)


def sibling_md(skill_file: Path) -> list[str]:
    """Sibling `.md` files beside a `SKILL.md`, by name, sorted; [] if unreadable.

    Published beside the char count (#4191) because the two together are the finding:
    a skill can carry the whole spill shape — `## Files in this skill` and four sibling
    files — and still sit past the ceiling, because the ceiling counts SKILL.md's own
    body. Siblings existing is not the fix; siblings plus a stripped body is.
    """
    try:
        return sorted(p.name for p in skill_file.parent.glob("*.md")
                      if p.name != "SKILL.md")
    except OSError:
        return []


def skill_size(name: str, path: Path, content: str, body: str) -> dict:
    """One skill's SIZE row. `body` is the text after front matter."""
    body = body.strip("\n")
    lines = body.splitlines()
    return {
        "name": name,
        "path": str(path),
        "body_lines": len(lines),
        "body_chars": len(body),
        # What the autonomy and worker prompts embed: the file, front matter and all.
        "file_chars": len(content),
        "over_cap": len(lines) > MAX_BODY_LINES,
        # The OTHER ceiling, and the one that freezes an authoring round: characters,
        # counted against the cap the automod gate refuses at, strictly-greater like the
        # gate's own comparison. Advisory here — counting, never refusing (#2334).
        "over_char_cap": len(body) > SKILL_BODY_CHAR_CAP,
        "siblings": sibling_md(path),
        "past_chat_cut": max(0, len(content) - CHAT_SKILL_CUT),
        "largest_block": _largest_block(lines),
    }


def _percentile(values: list[int], q: float) -> int:
    """Nearest-rank percentile; 0 for an empty list."""
    if not values:
        return 0
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * q // 100))  # ceil(n * q / 100)
    return ordered[int(rank) - 1]


def char_cap_census(rows: Sequence[dict], *, corpus: str = CHAR_CAP_CORPUS) -> dict:
    """The population frozen by `SKILL_BODY_CHAR_CAP`, counted from `skill_size` rows.

    One counting rule for the whole system (#4191). `size_summary` publishes it into
    the nightly report, and `scripts/automod/vault_round.py` calls
    `live_char_cap_census` — which is this function over the corpus it resolves itself —
    to put the same number into the refusal reason a round reads. Before this, a round
    told its skill was over the cap had no way to learn that 30 of 208 were, and four
    backlog items (#4086, #4139, #4186, #4190) each discovered it per-skill after an
    unattended implement attempt had been spent on the refusal.

    Advisory, and empty-of-teeth by ruling: nothing here refuses. #2334 settled on
    2026-10-08 that SIZE stays advisory library-wide, and #4186 ruled the ceiling is
    not a round's to raise (`prefetch.SKILL_BODY_MAX`, 6000, is the clip that makes it
    load-bearing). Rows are worst-first because the census doubles as a spill queue.
    """
    over = sorted((r for r in rows if r["over_char_cap"]),
                  key=lambda r: (-r["body_chars"], r["name"]))
    return {
        "cap": SKILL_BODY_CHAR_CAP,
        "corpus": corpus,
        "count": len(rows),
        "over": len(over),
        "skills": [{"name": r["name"], "body_chars": r["body_chars"],
                    "siblings": len(r["siblings"])} for r in over],
    }


def live_char_cap_census(skill_records: Optional[Sequence] = None,
                         vault: Optional[Path] = None) -> dict:
    """Count the frozen population NOW, over the corpus `iter_active_skills` owns.

    The automod gate calls this at refusal time rather than parsing
    `~/obsidian/autonomy/skill-lint-report.md`: that file regenerates on the nightly
    chain and was three days old on 2026-11-16, and a refusal quoting it would quote a
    number that has already moved. Same ruler as the published report —
    `parse_frontmatter` + `skill_size` + `char_cap_census` — and the same corpus OWNER,
    never a private filesystem walk (#2963). `skill_records` is in
    `iter_active_skills`' own shape so a test can point the census at a temp root.

    Never raises on a bad file: a skill it cannot read is a skill not counted, and a
    census that can throw would put an observability note in the way of a refusal
    `skill_contract_findings` has already justified.

    `vault` names the repo to read attribution from; by default the census asks git which
    repo owns each skill file, which is how the live call lands on `~/obsidian`. It is a
    parameter rather than a constant for the same reason `skill_records` is: a test that
    points the census at a temp root must not read the real vault's history and report it
    as what the fixture did.
    """
    records = (list(iter_active_skills()) if skill_records is None
               else list(skill_records))
    rows = []
    for record in records:
        skill_file = Path(record.skill_file)
        try:
            content = skill_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rows.append(skill_size(record.directory.name, skill_file, content,
                               parse_frontmatter(content)[1]))
    census = char_cap_census(rows)
    where = {r["name"]: Path(r["path"]) for r in rows}
    for row in census["skills"]:
        row.update(char_cap_attribution(
            where.get(row["name"], Path("/nonexistent")), vault))
    record_char_cap_crossings(census["skills"])
    return census


def size_summary(rows: list[dict]) -> dict:
    """The SIZE bucket: library percentiles, both over-cap counts, every row."""
    lines = [r["body_lines"] for r in rows]
    chars = [r["body_chars"] for r in rows]
    census = char_cap_census(rows)
    return {
        "max_body_lines": MAX_BODY_LINES,
        "chat_skill_cut": CHAT_SKILL_CUT,
        "count": len(rows),
        "over_cap": sum(1 for r in rows if r["over_cap"]),
        # The two caps, both counts, on one bucket: `over_cap` is the 100-LINE spill
        # target, `over_char_cap` is the 12,000-CHAR ceiling the gate enforces. They
        # disagree about real skills — system-health-check was over one and inside the
        # other — which is the whole reason both are published (#4191).
        "char_cap": census["cap"],
        "char_cap_corpus": census["corpus"],
        "over_char_cap": census["over"],
        "over_char_cap_skills": census["skills"],
        "p50_lines": _percentile(lines, 50),
        "p90_lines": _percentile(lines, 90),
        "max_lines": max(lines, default=0),
        "p50_chars": _percentile(chars, 50),
        "p90_chars": _percentile(chars, 90),
        "max_chars": max(chars, default=0),
        "skills": sorted(rows, key=lambda r: (-r["body_lines"], r["name"])),
    }


def _git_show(repo: Path, rev: str, rel: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{rel}"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def spill_delta(vault: Path, names: Sequence[str] = SPILL_SAMPLE,
                before: str = SPILL_BASELINE_BEFORE) -> dict:
    """Before/after size of the sampled skills as the autonomy prompt embeds them.

    "Before" is `skills/<name>/SKILL.md` at the last vault commit on or before
    `before`; "after" is the file on disk now. Read-only git. The delta is the
    saving #624 can actually claim — on the uncapped routes; on the capped chat
    route a shorter body changes what survives the cut, not what it costs. A
    delta of 0 means the spill has not been done, and the report says so.
    """
    base = None
    try:
        out = subprocess.run(["git", "-C", str(vault), "rev-list", "-1",
                              f"--before={before}", "HEAD"],
                             capture_output=True, text=True, timeout=30)
        if out.returncode == 0:
            base = out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        base = None
    rows = []
    for name in names:
        rel = f"skills/{name}/SKILL.md"
        then = _git_show(vault, base, rel) if base else None
        path = vault / rel
        try:
            now = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            now = None
        now_body = parse_frontmatter(now)[1].strip("\n") if now is not None else None
        then_body = parse_frontmatter(then)[1].strip("\n") if then is not None else None
        rows.append({
            "name": name,
            "before_chars": len(then) if then is not None else None,
            "after_chars": len(now) if now is not None else None,
            "delta_chars": (len(now) - len(then)) if now is not None and then is not None else None,
            "before_body_lines": len(then_body.splitlines()) if then_body is not None else None,
            "after_body_lines": len(now_body.splitlines()) if now_body is not None else None,
            "siblings": sorted(p.name for p in path.parent.glob("*.md")
                               if p.name != "SKILL.md") if path.parent.is_dir() else [],
        })
    measured = [r["delta_chars"] for r in rows if r["delta_chars"] is not None]
    return {"baseline_rev": base, "baseline_before": before, "skills": rows,
            "total_delta_chars": sum(measured) if measured else None}


def lint(skill_records: Optional[Sequence] = None,
         index_counts: Optional[dict] = None,
         quarantined_records: Optional[Sequence] = None) -> dict:
    """Lint every *live* skill — the set `agent_mcp.skills.iter_active_skills` owns.

    `index_counts` is the rank table handed to `rendered_index_descriptions`, the
    one thing that decides which over-cap descriptions the renderer shows at all.
    It is a parameter and not only an internal call because a reader recomputing
    the population outside this process — the way #4373's acceptance command does,
    and the way `tests/test_skill_lint_clip_ordering.py` proves the two agree —
    cannot otherwise make them match: the real 30-day telemetry counts are
    dominated by two skills, so a different table moves membership. `None` reads
    production telemetry, which is what the prompt itself uses.

    This used to be a sixth walk, over a `SKILLS_DIR` it hardcoded and with no
    quarantine rule at all: it linted retired-in-place skills as if they were live,
    so the weekly report's `total` (194 on 2026-09-20) was computed over a set no
    loader ever uses, and it never saw the second configured root.

    Narrowing the set is only admissible because every finding below is computed
    from the same walked records: DEAD, MISSING_DESC, DRIFT, DUPLICATE, STALE,
    PHANTOM_TOOL, MISSING_SCRIPT, DEAD_SYSTEMD_UNIT and INJECTION_PATTERN all still
    fire for a live skill that has them.
    What stops being reported is a defect in a skill the model can no longer reach —
    a retired skill cannot mislead anyone, and its findings would be permanently
    unactionable noise in a report a human reads.

    `skill_records` takes records in `iter_active_skills`' own shape, so a test can
    point the whole loop at a temp skills root and prove the injection gate can
    fail (#677 clause 4) without this function growing a second, private corpus
    walk — the sixth-walk bug the paragraph above is about. The live nightly path
    passes nothing and is unchanged.
    """
    if skill_records is None:
        active = list(iter_active_skills())
        roots_walked = skill_roots()
    else:
        # The `Scanned N live skills in <roots>` line is a measurement, so when a
        # caller brings its own records the roots printed are where those records
        # came from, not the configured pair this process would have walked.
        active = list(skill_records)
        roots_walked = sorted({r.directory.parent for r in active})

    dead: list[dict] = []
    missing_desc: list[dict] = []
    drift: list[dict] = []
    stale: list[dict] = []
    phantom: list[dict] = []
    missing_script: list[dict] = []
    dead_unit: list[dict] = []
    line_cite: list[dict] = []
    line_cite_stale: list[dict] = []
    # #4858: the cites sitting in the sibling `*.md` the ban deliberately does not grade.
    line_cite_siblings: list[dict] = []
    # #4875: the `path.<ext>:<line>` cites in the served SKILL.md, for the counted extensions,
    # which the graded ban is ruled to keep ignoring. `records` is the subset `RECORD_CITE_RES`
    # classifies as a run id or a dated record. Report-only, exactly as the two above it are.
    line_cite_other_ext: list[dict] = []
    bad_interp: list[dict] = []
    injection: list[dict] = []
    description: list[dict] = []
    index_clip = _skills_index_settings()["max_description_chars"]
    authors: Counter = Counter()
    unrecorded: list[str] = []
    sizes: list[dict] = []
    # #4925. One row per scanned skill, appended on every path that reaches `total`,
    # so the three capability states sum to `total` and an unreadable or unparseable
    # file cannot vanish out of the census.
    cap_rows: list[dict] = []
    # #4965. One row per skill that DECLARES an `ends_when`, malformed ones included:
    # a predicate that cannot be evaluated is the finding, and a skill that states no
    # end condition states nothing to run. Kept out of `cap_rows` because that census
    # must sum to `total` and this one deliberately does not.
    scoped: list[dict] = []
    skills: list[tuple[str, str]] = []
    total = 0
    # Accumulated for `stale_context`: the age of every scanned file read
    # REGARDLESS of the `status: active` exemption `check_stale` applies, the count
    # carrying that exemption, and every scanned name — the denominator the usage
    # block needs to say how many skills the telemetry never saw.
    stale_ages: list[int] = []
    marked_active = 0
    scanned_names: list[str] = []
    # #4374. Which skills the rendered index shows WITH a description, read through
    # the renderer once for the whole sweep: an empty value is names-only at budget,
    # which a length-only arm cannot tell from a visible clip. `rendered_clipped` is
    # the denominator the new count is a subset of; `buried` is the firing set.
    shown_descriptions = rendered_index_descriptions(active, counts=index_counts)
    # The same population as `index_described` below, as names rather than as a size.
    # Membership is what makes two runs comparable at all: on the live library the size
    # held at 69 across a gap in which twelve rows of the row list changed hands, so the
    # count alone could not report a change of any kind (#5294).
    granted_names = sorted(n for n, v in shown_descriptions.items() if v)
    buried: list[dict] = []
    rendered_clipped = 0

    for record in active:
        entry = record.directory
        skill_file = record.skill_file
        total += 1
        # description filled in below once frontmatter is parsed

        try:
            content = skill_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            dead.append({
                "name": entry.name,
                "path": str(skill_file),
                "reasons": [f"unreadable: {exc}"],
            })
            # Counted as undeclared, not skipped: a file whose front matter could
            # not be read declares nothing anyone can honour, and dropping the row
            # would break the sum that makes `undeclared` a real figure. DEAD above
            # is where the unreadable-ness is actually reported.
            cap_rows.append(skill_capability(entry.name, {}))
            continue

        fm, body, yaml_err = parse_frontmatter(content)

        scanned_names.append(entry.name)
        if (fm.get("status") or "").lower() == "active":
            marked_active += 1
        age_ignoring_exemption = skill_mtime_age_days(skill_file)
        if age_ignoring_exemption is not None:
            stale_ages.append(age_ignoring_exemption)

        # Counted before the dead check: a dead skill is still in the library,
        # and who wrote it is the first question when it has to be fixed.
        job = written_by_job(fm)
        if job:
            authors[job] += 1
        else:
            unrecorded.append(entry.name)

        # #4925, counted beside it and for the same reason: a dead skill is still
        # scanned, and every scanned skill has to land in one of the three states.
        # No finding here, only the reading of what the file declared — see
        # `skill_capability` for what each key is resolved through.
        cap_rows.append(skill_capability(entry.name, fm))

        # #4965, on the same parsed front matter: execute a declared end condition and
        # keep the row whatever it says. Nothing here writes back — see the block at
        # the tail of this module for why the retire decision stays a human's.
        end_condition = skill_end_condition(entry.name, fm)
        if end_condition is not None:
            end_condition["path"] = str(skill_file)
            scoped.append(end_condition)

        # Before the dead check: a dead skill is still in the prompt's index, and
        # the index shows it by name alone, which is this bucket's finding too.
        index_desc = skill_index_description(fm)
        if not index_desc or len(index_desc) > index_clip:
            description.append({
                "name": entry.name,
                "path": str(skill_file),
                "reason": "missing" if not index_desc else "clipped",
                "chars": len(index_desc),
                "index_text": clip_skill_description(index_desc, index_clip),
            })

        # #4374, immediately beside the arm it extends rather than folded into it:
        # the row above asks how long the description is, this one asks what the
        # clip leaves visible. Arms (a) and (b) are measurements; (c) is a word-list
        # scan over prose and `CATEGORY_TRUST[BURIED_TRIGGER_CATEGORY]` says so.
        # A falsy value here is over the cap but rendered name-only — 123 of the 191
        # on 2026-11-19 — and must not fire: the model never sees that cut text, so
        # its ordering is not yet a routing defect. `.get(...) and`, not `in`: every
        # scanned skill is a KEY of this dict, names-only ones with an empty value,
        # and testing membership alone would silently make arm (a) the length arm
        # again. The fixture `test_a_names_only_index_line_does_not_fire` is what
        # catches that regression, because its names-only description satisfies
        # arms (b) and (c) exactly as the firing one does.
        if shown_descriptions.get(entry.name) and len(index_desc) > index_clip:
            rendered_clipped += 1
            if not trigger_marker_in_window(index_desc, index_clip):
                marker = first_trigger_offset(index_desc)
                buried.append({
                    "name": entry.name,
                    "path": str(skill_file),
                    "chars": len(index_desc),
                    "window": index_desc[:index_clip],
                    # None means no marker anywhere, which no reorder can fix; an
                    # offset past the clip is the one #4373 can fix by moving text.
                    "first_marker_at": marker[0] if marker else None,
                    "first_marker": marker[1] if marker else None,
                })

        is_dead, dead_reasons = check_dead(fm, yaml_err)
        if is_dead:
            dead.append({
                "name": entry.name,
                "path": str(skill_file),
                "reasons": dead_reasons,
            })
            continue  # drift check is redundant when already dead

        desc = (fm.get("description") or "").strip()
        skills.append((entry.name, desc))
        sizes.append(skill_size(entry.name, skill_file, content, body))
        tags = fm.get("tags") or []
        if not desc and tags:
            # Has tags but no description → MISSING_DESC (fires via tag/name only,
            # loses the 2× description weight in the scorer)
            missing_desc.append({
                "name": entry.name,
                "path": str(skill_file),
                "tags": tags,
            })
        elif desc:
            is_drift, drift_reason = check_description_drift(desc)
            if is_drift:
                drift.append({
                    "name": entry.name,
                    "path": str(skill_file),
                    "description": desc[:200] + ("…" if len(desc) > 200 else ""),
                    "reason": drift_reason,
                })

        # The folder, not the file: detail spilled into a sibling is still text
        # the model reads (#624).
        folder = skill_folder_text(entry, content)
        bad_tools = check_phantom_tools(entry.name, folder)
        if bad_tools:
            phantom.append({
                "name": entry.name,
                "path": str(skill_file),
                "tools": bad_tools,
            })

        # Allow-listed hits are kept in the payload and the report: the permit is
        # on the gate, not on being seen. `unlisted_injection_findings` is what
        # `tests/test_skill_lint_gates.py` fails on.
        inj_hits = check_injection_patterns(entry.name, folder)
        if inj_hits:
            injection.append({
                "name": entry.name,
                "path": str(skill_file),
                "hits": inj_hits,
            })

        # #4718: the ban on `path.py:<line>` cites, on the SKILL.md the loader serves. Not
        # the folder: a sibling is reference text a reader follows up, while this file is the
        # procedure the model executes, and a false anchor inside it is followed into a wrong
        # file. Widening the scan to siblings is scope this item did not take (see its
        # (b) note), so `check_line_cites` gets the file and nothing else.
        bad_cites = check_line_cites(entry.name, content)
        if bad_cites:
            line_cite.append({
                "name": entry.name,
                "path": str(skill_file),
                "cites": bad_cites,
            })
        # #4718/#4858: the sibling `*.md` are NOT graded — #4718 ruled they are dated-witness
        # archives and #4858's ruling kept that out of both commit doors — but they are
        # COUNTED, per file, with this module's own matcher, because the count is what keeps a
        # clean scan of the served SKILL.md from being quoted as a clean corpus. Counted per
        # file rather than per skill so a cite repeated in two archives of one skill is two
        # cites, which is what a reader re-counting the files gets.
        sib_files: list[str] = []
        sib_cites: list[str] = []
        for sib_name in sibling_md(skill_file):
            try:
                sib_text = (skill_file.parent / sib_name).read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                continue
            found = _line_cites(sib_text)
            if found:
                sib_files.append(sib_name)
                sib_cites += found
        if sib_cites:
            line_cite_siblings.append({
                "name": entry.name,
                "path": str(skill_file),
                "files": sib_files,
                "cites": sib_cites,
            })

        # #4875: and the same treatment on the other axis. This is the file the ban DOES grade,
        # and its matcher is `.py`-only by #4776's ruling, so every `path.<ext>:<line>` cite
        # here is invisible to `line_cite` above — which is how `LINE_CITE 0` came to be quoted
        # as a corpus with no cites. Counted on the served SKILL.md only: a sibling's cites are
        # already in `line_cite_siblings`, and a cite counted in two buckets would be a figure
        # a reader cannot re-count from the report.
        other_cites = _non_py_line_cites(content)
        if other_cites:
            line_cite_other_ext.append({
                "name": entry.name,
                "path": str(skill_file),
                "cites": other_cites,
                "records": [c for c in other_cites if _record_cite_arms(c)],
            })

        # A keep whose cite is gone is a false claim in the exemption list itself.
        dead_keeps = check_stale_line_cite_exemptions(entry.name, content)
        if dead_keeps:
            line_cite_stale.append({
                "name": entry.name,
                "path": str(skill_file),
                "exemptions": dead_keeps,
            })

        bad_scripts = check_script_paths(folder, skill_dir=entry)
        live_scripts = [b for b in bad_scripts if not b["known_stale"]]
        if live_scripts:
            missing_script.append({
                "name": entry.name,
                "path": str(skill_file),
                "scripts": live_scripts,
            })

        # The folder again, not just SKILL.md: a spilled skill's command block can
        # live in a sibling, and the agent reads the sibling.
        bad_units = check_dead_units(folder)
        if bad_units:
            dead_unit.append({
                "name": entry.name,
                "path": str(skill_file),
                "units": bad_units,
            })

        # The folder again: #4270's broken filter lived in SKILL.md, and its
        # spilled twin in `step3b-wait-history.md` is the same command retyped, so
        # a check that read only the index file would pin half the library.
        bad_interps = check_bad_interpolations(folder)
        if bad_interps:
            bad_interp.append({
                "name": entry.name,
                "path": str(skill_file),
                "interpolations": bad_interps,
            })

        is_stale, age = check_stale(skill_file, fm)
        if is_stale:
            stale.append({
                "name": entry.name,
                "path": str(skill_file),
                "age_days": age,
                "status": fm.get("status", "(unset)"),
            })

    duplicates, duplicate_suppressed = find_duplicates(skills)

    # #4718: the skills this ban does NOT enforce, counted so their cites stay visible.
    # The loader does not serve them, so they cannot mislead the agent — but a cite in one
    # is still a cite, and the four `app/harness/protected_paths.py:1400` carriers are the
    # reason a scan of this corpus reads red for the wrong reason. Counted, never failed:
    # a retired skill's defect is permanently unactionable noise, the same ruling the top
    # of this function already applies to every other category.
    quarantined = (list(quarantined_records) if quarantined_records is not None
                   else iter_quarantined_skill_records(roots_walked))
    line_cite_excluded = []
    for rec in quarantined:
        skill_file = Path(rec.directory) / "SKILL.md"
        # `iter_active_skills`' own record shape carries no body, so a caller that brings
        # real `ActiveSkill`s (a test pointing the ban at a temp root) still works; the
        # records this module walks itself arrive with the text already read.
        text = getattr(rec, "content", None)
        if text is None:
            try:
                text = skill_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        cites = _line_cites(text)
        if cites:
            line_cite_excluded.append({
                "name": rec.name,
                "path": str(skill_file),
                "status": str(rec.frontmatter.get("status") or "").strip().lower(),
                "cites": cites,
            })

    return {
        # Aware UTC. This was `dt.datetime.now()`: naive local wall clock, so on
        # this UTC-7 box the 2026-10-08 run published `2026-10-08T18:44:36` in
        # `skill-lint-report.json` while its own mtime was `2026-10-09T01:44:41Z`,
        # and `skill-lint-report.md` repeated that value in `summary:`, `timestamp:`
        # and its heading. A naive local time in a machine-facing payload is read as
        # UTC by every later reader, so the report's age was wrong by the box's
        # offset — 7 h today, 8 h after the DST flip — against any UTC-stamped
        # neighbour (a git commit time, another report's `generated_at`). This is the
        # house convention (`step_conformance.py`, `service_health_check.py`,
        # `replay_run_state.py`, `app/skill_telemetry.py`) and what every sibling
        # note in `~/obsidian/autonomy/` already carries (#2452). The two naive
        # `dt.datetime.now()` calls in `check_stale`/`skill_mtime_age_days` stay
        # naive on purpose: each subtracts `dt.datetime.fromtimestamp(mtime)`, naive
        # local on that same box, so the difference is the real elapsed age and an
        # aware value on either side would shift every `max_age_days` by the offset.
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "total": total,
        # Which roots `total` was counted over. The report used to print a hardcoded
        # `~/obsidian/skills/`, which was a claim rather than a measurement now that
        # the walker follows `config.yaml skills.directories` and may scan two roots.
        "roots": [str(r) for r in roots_walked],
        # #624. Over the skills that parse (a DEAD skill has no body boundary to
        # measure from); a measurement, so it never enters the verdict.
        "size": size_summary(sizes),
        "dead": dead,
        "missing_desc": missing_desc,
        "drift": drift,
        "duplicates": duplicates,
        # #2451. The pairs the SECOND gate dropped on this very scan, with both
        # ratios. They are not findings and never enter the count or the verdict:
        # they are the reason the count can be 0 and still be wrong, which is what
        # the DUPLICATE trust cell now prints instead of a remembered example.
        DUPLICATE_SUPPRESSED_KEY: duplicate_suppressed,
        "stale": stale,
        # Why that count is 0, measured over the same walk: how many scanned skills
        # carry the `status: active` exemption that returns before the age check, and
        # the oldest file in the tree read regardless of it. Without these the line
        # reads "no skill is stale", which the check does not know.
        "stale_context": stale_context(stale_ages, marked_active, total),
        # The usage half, which IS measurable: per-skill offers/loaded/ignored read
        # through `app.skill_telemetry.skill_injection_counts`. Collected here rather
        # than in the renderer so a read failure is one event with a reason in the
        # artifact, and the report renders what was measured instead of a promise.
        "usage": collect_usage_counts(),
        # Every scanned skill name, so the usage block can name which of them the
        # telemetry never saw. `total` alone would let "93 unmeasured" and "93 of
        # 193" disagree with each other across a partial scan.
        "names": sorted(scanned_names),
        "phantom": phantom,
        "missing_script": missing_script,
        # #1580. A skill whose commands name a unit that is in neither unit root.
        "dead_unit": dead_unit,
        # #4419. A skill whose command re-opens a string inside its own `\(...)`,
        # the shape #4270 fixed in one file and nothing here kept.
        "bad_interpolation": bad_interp,
        "injection": injection,
        # #4718. The banned `path.py:<line>` cites that no exemption covers, the exemptions
        # whose cite has vanished from the file they name, the cites this ban does not enforce
        # because the loader will not serve the skill holding them, and (#4858) the cites in
        # the sibling `*.md` beside a served skill, which the ban does not grade at all. All
        # four are counts over the same walk; only the first two are findings — see
        # `unlisted_line_cite_findings`, which is what the CI gate fails on. The last two exist
        # so a 0 in the first is never quoted as "the corpus is clean".
        "line_cite": line_cite,
        "line_cite_stale": line_cite_stale,
        "line_cite_excluded": line_cite_excluded,
        "line_cite_siblings": line_cite_siblings,
        # #4875's count, and the same reason for existing: `line_cite` above is `.py`-only by
        # #4776's ruling, so a 0 there says nothing about a cite into a `.md`, a `.sh` or a
        # `.yaml`. Reaches no verdict and no door; see `unlisted_line_cite_findings`.
        "line_cite_other_ext": line_cite_other_ext,
        # P5. `missing` renders name-only in a descriptions-on index and is a
        # finding; `clipped` is cut at `index_clip` characters, reported so the
        # first sentence can be front-loaded, and does not enter the verdict.
        "description": description,
        "description_clip": index_clip,
        # #4374. Which rendered-clipped descriptions show no trigger marker inside
        # the clip. Not in the verdict, exactly like the `clipped` rows above it: it
        # names work, it does not mean a skill is broken.
        "buried_trigger": buried,
        "buried_trigger_context": {
            "clip": index_clip,
            # The renderer renders no description at all when this is false, so the
            # count above is 0 for a reason that is not health.
            "descriptions_on": bool(_skills_index_settings()["descriptions"]),
            # Every skill the renderer granted a description line, whether or not it
            # is over the cap: the difference between this and `rendered_clipped` is
            # "nothing was described", and the difference between that and
            # `descriptions_on` is "the budget ran out first". Both are needed to
            # read a 0, and neither is inferable from the count.
            "index_described": sum(1 for v in shown_descriptions.values() if v),
            # WHO those `index_described` skills are, alphabetical — the set whose size
            # the line above gives. `main()` adds `membership_delta` beside it before
            # rendering, naming who joined and who left since the report this run
            # overwrites (#5294). Together they let a reader tell a grant-boundary shift
            # from an edited description without walking git over the skill tree.
            "index_described_names": granted_names,
            # The population the model half-sees; `buried` is a subset of it.
            "rendered_clipped": rendered_clipped,
            # Firing rows with no marker anywhere: a reorder is not the fix for
            # those, and `scripts/automod/vault_round.py`'s contract check refuses to
            # let a worker lengthen an over-cap description to author one (#4373).
            "clause_free": sum(1 for b in buried if b["first_marker_at"] is None),
        },
        "authorship": {
            "by_job": dict(sorted(authors.items())),
            "machine_written": sum(n for j, n in authors.items()
                                   if j != INTERACTIVE_AUTHOR),
            "interactive": authors.get(INTERACTIVE_AUTHOR, 0),
            "unrecorded": sorted(unrecorded),
        },
        # #4925. The capability census, beside the other two measurements this report
        # publishes (#774, #624) and with the same standing: counted over the very walk
        # that produced `total`, so its three states sum to it, and reaching no category
        # row, no finding count and no verdict. `undeclared` is its headline figure and
        # is counted, never derived from the other two, because a skill that declared
        # nothing must not read as a skill that was checked and passed.
        "capability": capability_summary(cap_rows),
        # #4965. One row per declaring skill (`ends_when` present, malformed included),
        # each with the measured output beside the verdict. The context carries
        # `declared`, the denominator that tells a 0 in the category row apart from a
        # check that had nothing to read — and neither key reaches a skill file: this
        # bucket reports and retires nothing.
        "scoped_skill": scoped,
        "scoped_skill_context": scoped_summary(scoped, total),
        # #5036. A measurement over the same walked records; see the tail block.
        "incident_ref": incident_ref_census(active),
        # #5037. Staleness by use, report-only; see the tail block.
        "use_stale": collect_use_staleness(active),
    }


# ── Report writer ─────────────────────────────────────────────────────────────

#: Per-category answer to "is a 0 in this row trustworthy?", rendered as the
#: report table's fourth column and repeated in the verdict when nothing fired.
#:
#: Task #70's 2026-09-10 calibration instrumented every check and asked, per
#: category, *could this have flagged anything today?* Two could not: DRIFT
#: accepts 53% of the library through path 2 above without testing it, and
#: STALE returns before its age comparison for every skill (194/194 carry
#: `status: active`; no mtime in the library is older than a month either).
#: The qualified table was hand-written into the committed report (`218882b5`)
#: and lost on the next run, because `main` overwrites the file wholesale — so
#: the answer lives here, where the regeneration cannot drop it (#903).
#:
#: Keyed on the category name as the table prints it. Every row rendered by
#: `render_report` must have an entry, and every entry must be a row:
#: `tests/test_skill_lint_report_trust.py` asserts both, so a new category
#: cannot ship with an unqualified zero. `verdict` is one of TRUST_VERDICTS;
#: only `"no"` makes the category untrustworthy for the verdict below.
TRUST_VERDICTS = ("yes", "mostly", "no")

#: The DUPLICATE mechanism, written once. The table entry and the derived cell
#: (`duplicate_trust_cause`) both start from this sentence, so the explanation of
#: the double gate cannot drift from the double gate. It names no skill: in this
#: column a skill name appears only because the run's own scan produced it (#2451).
DUPLICATE_TRUST_MECHANISM = (
    "a pair is reported only when the names are close AND the descriptions are "
    "close, so a name-close pair whose descriptions differ is suppressed by that "
    "second gate and never counted — a judgment call this report cannot make")

#: Category name of the #4965 bucket. Payload key `scoped_skill`, context
#: `scoped_skill_context`.
SCOPED_CATEGORY = "SCOPED_SKILL"

#: How long one `ends_when.command` may run before it is called `unrunnable`. Bounded
#: because this runs inside the nightly lint over every declaring skill, serially, and
#: a predicate that hangs must not cost the job its whole report.
SCOPED_COMMAND_TIMEOUT_SECONDS = 20

#: How much of the measured output the report prints. The row exists so the retire
#: decision can be made from the report alone, and the output of a completed migration
#: check is a line or two; past this it is a log, and a log belongs in the run.
SCOPED_OUTPUT_HEAD_CHARS = 200

#: Where an `ends_when.command` runs: the checkout this script lives in, NOT the
#: skill's own directory. A scoped skill's predicate names the codebase it migrated
#: (`git grep -l <old-api>`), and the vault directory holds no such tree, so a
#: predicate that runs there passes for the wrong reason — the failure class this
#: item's own risk section names.
SCOPED_COMMAND_CWD = _REPO_ROOT


CATEGORY_TRUST: dict[str, tuple[str, str]] = {
    "DEAD": ("yes", "verified by independent recount over every scanned file"),
    "MISSING_DESC": ("yes", "same recount; every live skill parses and carries a description"),
    "DRIFT": ("no", "descriptions whose first token is ≤10 characters pass a "
                    "length heuristic, verb or not, and are never tested — "
                    "0 means 'the rest contain a trigger word', not 'none drift'"),
    # The mechanism, and nothing else. Until #2451 this entry closed by naming the
    # one pair the description gate had suppressed when the sentence was written,
    # and the report kept printing that pair after both members left the scanned
    # library — one body merged into another skill (#2287), the other marked
    # `status: archived` — so the column whose whole job is saying whether the 0 is
    # real was pointing at skills `iter_active_skills` does not yield. No skill name
    # belongs in this table entry: the live pairs are derived per run by
    # `duplicate_trust_cause` from the same scan that produces the count, and this
    # text is what the cell says when a run carries no such measurement.
    "DUPLICATE": ("mostly", DUPLICATE_TRUST_MECHANISM
                            + "; which name-close pairs the second gate suppressed "
                            "is read off the same scan as the count, and for this "
                            "run they were not measured"),
    # Both arms named, and the age verdict pointed at rather than recited. This
    # entry used to close by blaming the missing events, which stopped being
    # true the day #435 landed (`3774e27b`, 2026-09-24): the rows exist,
    # `app.skill_telemetry` reads them, and #1603
    # wired this report to them. It then asserted as fact that the oldest
    # scanned `SKILL.md` "has not reached the threshold" — a landed-state
    # sentence, falsified the moment one did, with no flag in the table to
    # contradict it (#4614, the 2026-11-27 run: `max_age_days` 95). The ceiling
    # is now stated where it is measured — the `oldest_could_trip` flag in
    # `stale_context` — and the row only says who holds the count unconditionally.
    "STALE": ("no", "two arms decide what this count can see: `check_stale` "
                    "returns (False, 0) before the age check for any skill marked "
                    "`status: active`, so no marked skill reaches the comparison; "
                    "and whether the oldest scanned `SKILL.md` has passed the "
                    "threshold is not asserted here — it is published per run as "
                    "the measured flag `oldest_could_trip` in `stale_context`, "
                    "which also carries the marked count and `max_age_days`. "
                    "Usage over the window IS measured — per-skill "
                    "offers/loaded/ignored from the `prefetch.skill_match` rows "
                    "#435 ships — and USE_STALE splits an unused skill by whether the "
                    "window holds a row for it at all: `stale_offered` (surfaced to a "
                    "turn, body never rendered) against `stale_no_row`, because only "
                    "the top `SKILL_REPORT_TOP_K = 8` skills emit an offer row, so the "
                    "no-row population bounds 'surfaced in a turn' rather than proving "
                    "it never was. `unmeasured` is a different absence again: the "
                    "window itself reaching back less than the threshold."),
    "PHANTOM_TOOL": ("yes", "positive controls fire and the count suppresses the "
                            "Clean verdict; the PHANTOM_EXEMPT skills are never scanned"),
    "MISSING_SCRIPT": ("yes", "the test suite asserts the corpus-wide count, so an "
                              "absent path has already turned the tests red"),
    DESCRIPTION_CATEGORY: ("yes", "measured over every live skill's parsed description "
                           "with the index's own rule and clip (prompt_builder)"),
    # The two solid arms and the advisory one are named separately because the
    # count is only as honest as its weakest arm, and #4374's own triage is what
    # settled which is which.
    BURIED_TRIGGER_CATEGORY: (
        "mostly",
        "membership and length are measured — the skills the renderer itself "
        "grants a description line (through `_skills_index_lines`, not a length "
        "proxy: 191 over-cap descriptions on 2026-11-19 were only 68 rendered "
        "lines) at the renderer's own clip. The trigger arm is advisory: "
        "TRIGGER_WORDS is a word list matched over prose, never a parse of where "
        "the when-to-use clause sits, so a firing row means 'no marker inside the "
        "clip' and a 0 means 'no row lacked a marker in its window', never 'every "
        "description leads with its trigger'. `buried_trigger_context` carries the "
        "two numbers that separate a check that worked from one that never could: "
        "`rendered_clipped`, the population this count is a subset of, and "
        "`clause_free`, the firing rows with no marker anywhere — those need an "
        "authored clause, not a reorder, and #4373's clause for that is blocked."),
    INJECTION_CATEGORY: ("yes", "every line of every skill is matched, but a match is a "
                                "shape, not a risk — a regex misses paraphrase, so 0 "
                                "means 'no match', never 'no risk'"),
    # #4718. The zero is trustworthy for the corpus it was written against and CARRIED for
    # the corpus it has not repaired: the pre-existing cites in `LINE_CITE_GRANDFATHERED` are
    # interpolated from the table below rather than typed here (#4858 — the literal that stood
    # here said 138 while the table held 135), so this row's 0 says "no NEW line-number cite",
    # not "this library cites symbols". The named list is what makes the distinction checkable
    # rather than remembered — remove a cite from the file and its entry has to come out, or
    # `line_cite_stale` reports the keep. The sibling `*.md` are NOT counted in that figure:
    # the ban does not grade them at all, and `line_cite_siblings` is where they surface.
    LINE_CITE_CATEGORY: ("mostly", f"every served SKILL.md is matched whole-file, so a "
                                   f"wrapped cite counts; but a named "
                                   f"{LINE_CITE_CARRIED_CITES}-entry carry list means a 0 is "
                                   "'no new cite', never 'no line cite remains' — and cites in "
                                   "the quarantined skills this ban does not enforce are "
                                   "counted, not failed"),
    LINE_CITE_STALE_CATEGORY: ("yes", "every exemption in the ban's two lists is "
                                    "re-checked against the file it names, so a keep "
                                    "that outlived its cite is a 0 rather than a "
                                    "silently standing permit — but only for the lists' "
                                    "own skills; an exemption for a skill nobody walks is "
                                    "never read"),
    DEAD_UNIT_CATEGORY: ("yes", "every command context of every skill is resolved "
                               "against both unit roots, and only a context running "
                               "systemctl is a claim — a skill naming a retired unit "
                               "in prose or in backticks stays clean, which is what "
                               "lets this be ON"),
    # #4419. The mechanism is a parse, not a word list, and the trust claim is that
    # the enclosing string's own quotes cannot fire it — which is the property that
    # keeps the four interpolated format lines in `queue-health-check` clean while
    # the shape #4270 fixed still fires. No corpus count belongs in this cell: the
    # number of interpolations the library carries moves with the library, and
    # #2451 already showed what a remembered measurement does to this column.
    BAD_INTERPOLATION_CATEGORY: (
        "yes",
        "every backslash-open-paren in a command context is read forward to its "
        "own balanced close paren and only a double quote inside that body is a "
        "finding, so the quotes of the string the interpolation sits in are outside "
        "the span and cannot fire it — which is why an interpolated format string is "
        "clean and a re-opened literal is not. The scope price is named, not hidden: "
        "the read is per command line, so a filter whose interpolation closes on a "
        "later line is not seen, and neither is an opening with no balancing paren "
        "on its own line, which is a regex capture group rather than this claim. So "
        "0 means 'no command line re-opens a string inside its own interpolation', "
        "never 'every command in these skills parses'"),
    # #4965. The denominator is the whole story here, so it is named as a per-run field
    # rather than as a figure: the check runs against every scanned file, but it can only
    # ever fire on a skill that declares an end condition, and a library where nobody has
    # written one prints the same 0 as a library where every migration finished.
    SCOPED_CATEGORY: (
        "mostly",
        "every scanned skill's front matter is read for `ends_when` and every declared "
        "predicate is executed in a bounded subprocess, so a 0 means no declared "
        "condition passed and none was malformed — but the population is only the skills "
        "that declare one, and that denominator is published per run as "
        "`scoped_skill_context.declared`, never asserted here. `met` is decided on the "
        "command's own stdout, so a predicate whose answer goes to stderr or to a file "
        "reads `unmet` while its job is in fact finished"),
}

TRUST_MARK = {"yes": "✅ yes", "mostly": "⚠️ mostly", "no": "❌ no"}


def untrustworthy_categories() -> list[str]:
    """Categories whose 0 says nothing, in table order."""
    return [c for c, (verdict, _) in CATEGORY_TRUST.items() if verdict == "no"]


def duplicate_trust_cause(result: dict | None) -> str:
    """Why the DUPLICATE count is what it is, from THIS run's scan (#2451).

    Three states, and they must not print the same sentence:

    * no measurement (no `duplicate_suppressed` key — the shape every result and
      fixture predating #2451 has): the mechanism, and that nothing measured it.
      Names no skill, because there is no measurement to name.
    * measured, nothing suppressed: that is a finding, and it says so.
    * measured, something suppressed: every named pair, with the two ratios that
      put it on the right side of the name gate and the wrong side of the
      description gate, so a reader can disagree with the call.

    Backticks in this cell mean a skill name and nothing else — that is what makes
    `tests/test_skill_lint_report_trust.py` able to assert that every name the cell
    cites is a name the same walk produced, which is the property the old
    remembered sentence failed. Pairs past `DUPLICATE_TRUST_NAMED_MAX` are named by
    count and pointed at the JSON payload instead.
    """
    base = CATEGORY_TRUST["DUPLICATE"][1]
    if not isinstance(result, dict) or DUPLICATE_SUPPRESSED_KEY not in result:
        return base
    suppressed = result[DUPLICATE_SUPPRESSED_KEY]
    if not isinstance(suppressed, list):
        return base
    if not suppressed:
        return (DUPLICATE_TRUST_MECHANISM
                + ". This run's scan suppressed none: no name-close pair failed "
                "the description gate, so the 0 beside this cell held nothing back")
    named = suppressed[:DUPLICATE_TRUST_NAMED_MAX]
    listed = "; ".join(f"`{p['a']}`/`{p['b']}` "
                       f"(names {p['name_ratio']}, descriptions {p['desc_ratio']})"
                       for p in named)
    extra = len(suppressed) - len(named)
    tail = (f", and {extra} more in the run's {DUPLICATE_SUPPRESSED_KEY} payload"
            if extra else "")
    n = len(suppressed)
    return (DUPLICATE_TRUST_MECHANISM
            + f". This run's scan suppressed {n} name-close "
            + f"{'pair' if n == 1 else 'pairs'}: {listed}{tail} — the 0 beside "
            "this cell is those pairs being judged not-duplicate, a call this "
            "report cannot make alone")


def trust_cell(category: str, result: dict | None = None) -> str:
    """The table's fourth column.

    `result` is optional because most categories are static prose; DUPLICATE is
    the one row whose justification is a measurement, so `render_report` passes the
    run's own result and a caller that cannot (an older test, a bare lookup) gets
    the measured-nothing sentence rather than a stale example.
    """
    verdict, cause = CATEGORY_TRUST[category]
    if category == "DUPLICATE":
        cause = duplicate_trust_cause(result)
    return f"{TRUST_MARK[verdict]} — {cause}"


def render_size(result: dict) -> list[str]:
    """The SIZE section (#624): summary, the sampled spill delta, every skill.

    Beside the category table, never a row in it: over half the library is over
    the cap, so as a finding it would read the same every night and hide the
    categories that can fail. Every skill gets a row so the per-skill number is
    in the report, not only the JSON.
    """
    size = result.get("size")
    if not size:
        return []
    # The heading string is what `tests/test_skill_lint_size.py` finds this section by,
    # so it stays byte-exact; the char ceiling rides on the summary line under it.
    out = [f"### SIZE — body length (advisory; cap {size['max_body_lines']} lines)", ""]
    out.append(f"Over the cap: **{size['over_cap']}** of {size['count']} lines "
               f"(> {size['max_body_lines']}, the spill target) · "
               f"**{size['over_char_cap']}** of {size['count']} {size['char_cap_corpus']} "
               f"skills past the {size['char_cap']:,}-char ceiling the automod gate "
               f"enforces — an arm binding only a landing that GROWS a body, so a byte-neutral one passes · "
               f"body lines p50 **{size['p50_lines']}**, p90 **{size['p90_lines']}**, "
               f"max **{size['max_lines']}** · body chars p50 {size['p50_chars']}, "
               f"p90 {size['p90_chars']}, max {size['max_chars']}.")
    out.append("")
    frozen = size.get("over_char_cap_skills") or []
    if frozen:
        worst = frozen[0]
        spilled = sum(1 for s in frozen if s["siblings"])
        out.append(f"Frozen by the char cap ({len(frozen)} of {size['count']}, "
                   f"{size['char_cap_corpus']} corpus), worst first: "
                   + ", ".join(f"`{s['name']}` {s['body_chars']:,}"
                               + (f" ({s['siblings']} siblings)" if s["siblings"] else "")
                               for s in frozen[:10])
                   + (f" … +{len(frozen) - 10} more" if len(frozen) > 10 else "")
                   + f". {worst['name']} is the largest at {worst['body_chars']:,} chars; "
                     f"{spilled} of the {len(frozen)} already have sibling files, which is "
                     "not the fix — the cap counts SKILL.md's own body, and the arm binds "
                     "growth, not size, so a byte-neutral landing passes at any length. "
                     "Splitting one further is a ruled item each; this publishes the queue.")
        out.append("")
    out.append(f"The chat injector keeps the first {size['chat_skill_cut']} chars of a "
               "skill, so there a long body loses its tail rather than costing more; "
               "the autonomy and worker prompts embed the whole file for the run.")
    out.append("")
    delta = size.get("spill_delta")
    if delta:
        total = delta.get("total_delta_chars")
        out.append(f"Sampled spill (#624), embedded chars vs vault `{(delta.get('baseline_rev') or 'no baseline')[:10]}` "
                   f"(last commit before {delta.get('baseline_before')}): "
                   f"**{total if total is not None else 'not measured'}**"
                   + (" — the spill has not been done yet." if total == 0 else "."))
        out.append("")
        out.append("| skill | chars before | chars now | delta | body lines before → now | sibling files |")
        out.append("|---|---|---|---|---|---|")
        for r in delta.get("skills", []):
            sib = ", ".join(f"`{n}`" for n in r.get("siblings") or []) or "—"
            out.append(f"| `{r['name']}` | {r['before_chars']} | {r['after_chars']} | "
                       f"{r['delta_chars']} | {r['before_body_lines']} → {r['after_body_lines']} | {sib} |")
        out.append("")
    # Two flag columns, each named by the ceiling it counts against. Collapsing them
    # into one `over cap` column is how a LINE count came to be read as the CHAR count,
    # and the pair `yes` + a non-zero sibling count is the row this report exists to
    # surface: the skill whose spill is already done and whose body is still frozen
    # (#4191 — `system-health-check`, 98 lines, 20,078 chars, four siblings).
    out.append("| skill | body lines | body chars | over line cap | over char cap | "
               "sibling files | chars past chat cut | largest block |")
    out.append("|---|---|---|---|---|---|---|---|")
    for r in size.get("skills", []):
        block = r.get("largest_block") or {}
        heading = str(block.get("heading", "")).replace("|", "\\|")
        out.append(f"| `{r['name']}` | {r['body_lines']} | {r['body_chars']} | "
                   f"{'yes' if r['over_cap'] else ''} | "
                   f"{'yes' if r.get('over_char_cap') else ''} | "
                   f"{len(r.get('siblings') or [])} | "
                   f"{r['past_chat_cut'] or ''} | "
                   f"{heading} ({block.get('lines', 0)} lines) |")
    out.append("")
    return out


#: The window the STALE bucket reports usage over. Thirty days because that is the
#: span `app.skill_telemetry.skill_injection_counts` is written to take and the
#: span a "has this skill stopped being offered?" claim needs.
#:
#: It is NOT a retirement threshold, and no depth of rows makes it one. The reason
#: is the reporting ceiling, not this store's shallowness: `prefetch.skill_match`
#: is written only for the skills the scorer ranked into
#: `SKILL_REPORT_TOP_K = 8` (`app/prefetch.py`), so a skill below rank 8
#: contributes no rows to ANY window and the table cannot separate an unused skill
#: from an unranked one at any depth — #1815 ruled that no cutoff follows from it.
#:
#: The depth note below is about this window alone, not about that ruling: the
#: rows begin 2026-09-25, so thirty days of them do not exist until ~2026-10-24
#: (#1603, owed), which bounds the span the printed counts cover and nothing more.
#: `USAGE_SPAN_NOTICE_SLACK_DAYS` is what turns THAT into a printed sentence.
USAGE_WINDOW_DAYS = 30


#: How much shallower than the asked-for window the measured span has to be before
#: the section says so in words. One day: a window missing its own oldest row by a
#: few hours is the window working as asked, and crying wolf every run would train a
#: reader past the notice. NOT a staleness or retirement threshold — #1815 clause 6
#: forbids adding one, and what this gates is a sentence about the report's own
#: depth, never a verdict about a skill.
USAGE_SPAN_NOTICE_SLACK_DAYS = 1.0


def measured_span_days(usage: dict):
    """How many days the counted rows actually reach back, or None if unmeasurable.

    `until - first_event` off the reader's own fields (#1815). `first_event` is the
    oldest row that was COUNTED, so rows excluded as out-of-window or defective
    cannot deepen the answer, and the number is a measurement of the store rather
    than a restatement of the window that was asked for. It deliberately contains no
    date: the depth comes from the rows, and a literal in here would be a second,
    staler answer to the same question — which is how the heading came to claim
    thirty days over a four-day store. `None` when either end is missing: an empty
    window, or a hand-built dict from a caller that never asked the reader.
    """
    first, until = usage.get("first_event"), usage.get("until")
    if not first or not until:
        return None
    try:
        span = (dt.datetime.fromisoformat(str(until))
                - dt.datetime.fromisoformat(str(first))).total_seconds() / 86400.0
    except ValueError:
        return None
    return span if span >= 0 else None


def _span_text(span) -> str:
    """The measured span as report prose, with the shallow case named in words."""
    if span is None:
        return "span unmeasured (the reader reported no oldest counted row)"
    return f"measured span {span:.1f} days"


def is_shallow_window(days, span) -> bool:
    """True when the counted rows fall more than the slack short of `days`."""
    return span is not None and (float(days) - span) > USAGE_SPAN_NOTICE_SLACK_DAYS


def usage_heading(days, span) -> str:
    """The heading's span claim, and only the span the section can stand behind.

    Three states, because the section makes three different claims (#1815): the rows
    reach back as far as was asked, so the declared window is honest; they do not, so
    the heading states the measured span instead, since a heading is the one line a
    reader carries away and "over the last 30 days" over a four-day store held 123
    `loaded share` percentages reading as 30-day rates; or the reader gave no oldest
    counted row to measure against, and the heading says so rather than quietly
    reprinting the ask as if it had been met.
    """
    if span is None:
        label = f"last {days} days (span unconfirmed)"
    elif is_shallow_window(days, span):
        label = f"{span:.1f} measured days"
    else:
        label = f"last {days} days"
    return f"### Usage over the {label} — `prefetch.skill_match`"


def collect_usage_counts(days: int = USAGE_WINDOW_DAYS, root=None) -> dict:
    """Per-skill offers / loaded / ignored over the last `days`, from the real rows.

    The report used to print this measurement as future work instead of measuring
    it — "see #334 follow-ups" — on the grounds that the events did not exist. That
    has been false since #435 landed on 2026-09-24 as `3774e27b`:
    `prefetch._emit_skill_match_events`
    writes one `prefetch.skill_match` row per offered skill per turn, and
    `app.skill_telemetry` is the reader. So this collects it, and the STALE section
    prints it instead of the promise.

    Failures are returned, not raised: this is an advisory sweep whose exit code
    must stay 0, but a swallowed exception would print an empty usage block, and
    an empty usage block is exactly what a reader cannot distinguish from "no skill
    is being offered". The error string therefore travels in the dict and the
    renderer prints it.
    """
    try:
        if str(Path(__file__).resolve().parent.parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from app.paths import EVENT_LOGS_DIR
        from app.skill_telemetry import skill_injection_counts
    except Exception as exc:                       # noqa: BLE001 — see docstring
        return {"error": f"import failed: {type(exc).__name__}: {exc}",
                "skills": {}, "events": 0, "sessions": 0, "days": days,
                "no_telemetry": True}
    try:
        out = skill_injection_counts(root or EVENT_LOGS_DIR, days)
    except Exception as exc:                       # noqa: BLE001
        return {"error": f"read failed: {type(exc).__name__}: {exc}",
                "skills": {}, "events": 0, "sessions": 0, "days": days,
                "no_telemetry": True}
    out["days"] = days
    return out


#: The word a no-row skill gets, and the reason it is not called zero. Kept as a
#: constant because a reader of the report and a test of it must not disagree about
#: whether "no rows" was ever allowed to mean "not used".
USAGE_UNMEASURED_LABEL = "unmeasured"


def usage_lines(usage: dict, known_names: list[str]) -> list[str]:
    """The measured usage half of the STALE bucket, as report lines.

    Two claims have to stay separate or the section lies. An offer row is written
    per skill per turn that reached it, so `offers` counts *ranked* skills — and
    `SKILL_REPORT_TOP_K = 8` in `app/prefetch.py` caps that at eight a turn. A
    skill with no rows in the window is therefore NOT a skill with zero offers: it
    is a skill the telemetry could not see, and 93 of the 193 library skills were
    in that state on 2026-09-28 while scoring below rank 8. So no-row skills go in a
    separate list under `USAGE_UNMEASURED_LABEL`, and the sentence naming them
    names the ceiling that produces them.

    An absent `usage` is its own case and is not silently empty either: a run that
    could not read the event log says so here, in words, rather than printing a
    table with nothing in it.

    And the span every count below is over is the span the rows actually cover
    (#1815), not the span that was requested: the store began when it began, so a
    section headed "the last 30 days" printed a hundred-odd `loaded share`
    percentages as 30-day rates while the rows reached back four days. `usage_heading`
    states the measured span when the two disagree, `_span_text` repeats it on the
    line carrying the counts, and the notice below says which of the two is being
    measured — because a rate is only a rate over a stated span.

    And the population every figure in here is over is `known_names`, the skills this
    scan read (#3173), not every skill the telemetry has ever seen. The window is wider
    than the corpus: it carries rows for skills the loader quarantines and for a name that
    is no longer a skill directory at all, emitted while those skills were live. Their
    counts are true and stay in the artifact; they are not scanned skills, so they are in
    neither the count nor the table, and the line that says how many names are left out
    names them. A count over the wider set cannot be read against the "Scanned N live
    skills" the report header prints, which is how one report came to state 186 with a row
    and 20 unmeasured under a declared corpus of 201.
    """
    days = usage.get("days", USAGE_WINDOW_DAYS)
    span = measured_span_days(usage)
    head = [usage_heading(days, span), ""]
    if usage.get("error"):
        return head + [f"NOT MEASURED: reading the injection telemetry failed — "
                       f"`{usage['error']}`. The absence above is a failure to read, "
                       f"not a window with no offers in it.", ""]
    if usage.get("no_telemetry") or not usage.get("events"):
        return head + ["NOT MEASURED: no `prefetch.skill_match` rows in the window. The",
                       "emitter ships (`app/prefetch.py`, #435, and #1603 wired the report to it),",
                       "so this is a window with no logged turns — not evidence that nothing was",
                       "offered, and not the old claim that the telemetry does not exist.", ""]

    counts = usage.get("skills") or {}
    # #3173: the population this count and this table are over is `known_names` — the
    # skills the scan actually read — and the telemetry dict is wider than that. It names
    # skills the loader quarantines (four carrying `status: archived`) and one name that is
    # not a skill directory on any root, whose `prefetch.skill_match` rows were emitted
    # while they were live. Those rows are real history and stay in the artifact, but
    # counting them against a corpus labelled with the scanned set made one report print
    # "Scanned **201** live skills", then "186 skills with at least one row", then "20 of
    # 201 … carry no row" — 206 against a stated 201, and the reconciling 181 nowhere. So
    # the count and the table read the intersection, and the names left out get a line of
    # their own instead of vanishing. `len(known_names)` is the same figure the report
    # header prints: `result["total"]` is the length of the sorted set that
    # `result["names"]` is, and this is the only line that reconciles the two.
    scanned = set(known_names)
    # `if known_names` rather than an unconditional intersection: the call site passes
    # `result.get("names", [])`, and that key is absent from the dict `check_stale`
    # returns on a tree with no skill directories at all. Intersecting against that empty
    # set is not "nothing is in scope" — it makes every table row an exclusion, and the
    # line below would read "not among the 0 scanned skills" directly above a line that
    # calls those same names unmeasured.
    # `tests/test_skill_lint_usage_staleness.py::test_a_scan_with_no_names_at_all_prints_its_table_and_adds_no_exclusion_line`
    # holds an empty scanned set apart from a non-empty one that excludes everything, so a
    # future "simplify" that drops the guard trips it.
    rows = ({name: n for name, n in counts.items() if name in scanned}
            if known_names else dict(counts))
    outside = sorted(set(counts) - scanned) if known_names else []
    head.append(f"Read through `app.skill_telemetry.skill_injection_counts`: "
                f"{usage.get('events', 0)} rows over {usage.get('sessions', 0)} sessions, "
                f"{len(rows)} skills with at least one row (of the {len(scanned)} scanned "
                f"skills), {_span_text(span)}.")
    if outside:                 # empty whenever the scan read no skill names (#3173)
        one = len(outside) == 1
        head.append(
            f"- {len(outside)} name{' ' if one else 's'} with a row in this window "
            f"{'is' if one else 'are'} not among the {len(scanned)} scanned skills "
            f"({', '.join(f'`{n}`' for n in outside)}): {'it was' if one else 'they were'} "
            "archived or stopped being a skill directory, and the rows predate that. "
            "Excluded from the count and the table above; the usage artifact still holds "
            "them.")
    if is_shallow_window(days, span):
        head.append("")
        head.append(f"**The window asked for is shallower than it sounds: the store holds "
                    f"{span:.1f} days of `prefetch.skill_match` rows, not the last {days} "
                    f"days**, and every count, share and offer rate in this section is over "
                    f"those {span:.1f} measured days. The oldest counted row is "
                    f"`{usage.get('first_event')}`; the depth is measured from the rows on "
                    f"each run, so this sentence goes quiet by itself once the store is "
                    f"deep enough — it is not a date anyone has to remember to update.")
    head.append("")
    head.append("| skill | offers | loaded | ignored | loaded share |")
    head.append("|---|---|---|---|---|")
    for name, c in sorted(rows.items(), key=lambda kv: -kv[1].get("loaded", 0)):
        offers = c.get("offers", 0)
        loaded = c.get("loaded", 0)
        share = f"{loaded / offers:.0%}" if offers else "n/a"
        head.append(f"| `{name}` | {offers} | {loaded} | {c.get('ignored', 0)} | {share} |")
    # Over the filtered set on purpose (#3173): a scanned skill with no row is what
    # "unmeasured" means, and a name outside the scan can never be unmeasured — it is
    # not in the corpus the sentence counts.
    seen = set(rows)
    unmeasured = sorted(scanned - seen)
    head.append("")
    head.append(f"**{len(unmeasured)} of {len(known_names)} scanned skills carry no row in the "
                f"window and are {USAGE_UNMEASURED_LABEL}, not zero-offer.**")
    head.append("`prefetch.skill_match` is written only for skills the scorer ranked into "
                "`SKILL_REPORT_TOP_K = 8`")
    head.append("(`app/prefetch.py`), so a skill scoring below rank 8 emits nothing however often "
                "it")
    head.append("would have applied. Absence here cannot separate an unused skill from an "
                "unranked")
    head.append("one. The reporting ceiling is the reason, not the depth of this window: "
                "`SKILL_REPORT_TOP_K = 8` bounds what these rows can ever say about a skill, "
                "so no retirement threshold follows from this table at any window depth.")
    if unmeasured:
        head.append("")
        head.append(f"{USAGE_UNMEASURED_LABEL}: " + ", ".join(f"`{n}`" for n in unmeasured))
    return head


def render_report(result: dict) -> str:
    lines: list[str] = []
    ts = result["generated_at"]
    total = result["total"]
    n_dead = len(result["dead"])
    n_missing = len(result.get("missing_desc", []))
    n_drift = len(result["drift"])
    n_dup = len(result["duplicates"])
    n_stale = len(result["stale"])
    n_phantom = len(result.get("phantom", []))
    n_scripts = len(result.get("missing_script", []))
    n_dead_unit = len(result.get("dead_unit", []))
    n_bad_interp = len(result.get("bad_interpolation", []))
    line_cite = result.get("line_cite", [])
    n_line_cite = len(line_cite)
    n_line_cite_stale = len(result.get("line_cite_stale", []))
    line_cite_excluded = result.get("line_cite_excluded", [])
    n_excluded_cites = sum(len(e.get("cites") or []) for e in line_cite_excluded)
    line_cite_siblings = result.get("line_cite_siblings", [])
    n_sibling_cites = sum(len(r.get("cites") or []) for r in line_cite_siblings)
    n_sibling_files = sum(len(r.get("files") or []) for r in line_cite_siblings)
    # #4875: the non-`.py` count and the exempt-of-it, computed here rather than stored beside
    # the rows, so the figure the LINE_CITE row publishes is the same arithmetic a reader would
    # do over the rows they can see. The exempt figure is NOT subtracted from the cite figure:
    # N is cites found and K is how many of them are records, and a reader who disagrees with
    # the record rule can subtract themself.
    line_cite_other_ext = result.get("line_cite_other_ext", [])
    n_other_cites = sum(len(r.get("cites") or []) for r in line_cite_other_ext)
    n_other_skills = len(line_cite_other_ext)
    n_other_records = sum(len(r.get("records") or []) for r in line_cite_other_ext)
    # The carry table is keyed skill -> path -> [lines], so its PATH count is not its CITE
    # count: `app/autonomy.py: [31, 39]` is one path and two cites. The figure this section
    # publishes is how many citations are carried, so it is the assembled count, which is the
    # number `tests/test_skill_lint_gates.py` pins — printing `sum(len(v))` here understated
    # it by 49 (89 against 138) until #4858.
    n_carried_cites = sum(len(lines) for by_path in LINE_CITE_GRANDFATHERED.values()
                          for lines in by_path.values())
    injection = result.get("injection", [])
    n_inj = len(injection)
    # #4965: the declaring rows and their findings, re-derived from the rows rather
    # than read out of `scoped_skill_context`, so the table's count and the section's
    # table below it can never disagree — the same reason the injection per-rule counts
    # are computed here.
    scoped_rows = result.get("scoped_skill") or []
    n_scoped = len(scoped_findings(scoped_rows))
    desc_rows = result.get("description", [])
    desc_missing = [d for d in desc_rows if d.get("reason") == "missing"]
    desc_clipped = [d for d in desc_rows if d.get("reason") == "clipped"]
    desc_clip = result.get("description_clip", "?")
    # Per-rule counts, computed from the findings rather than stored beside them,
    # so a rule that ran and found nothing and a rule that never ran both read as
    # 0 and neither can be silently dropped from the table below.
    inj_lines = Counter(hit["rule"]
                        for finding in injection for hit in finding["hits"])
    inj_skills: Counter = Counter()
    for finding in injection:
        for rule_name in {hit["rule"] for hit in finding["hits"]}:
            inj_skills[rule_name] += 1

    lines.append(f"# Skill Lint Report — {ts}")
    lines.append("")
    roots = result.get("roots") or []
    where = ", ".join(f"`{r}`" for r in roots) if roots else "`~/obsidian/skills/`"
    lines.append(f"Scanned **{total}** live skills in {where}.")
    lines.append("")
    # (category, gloss, count, action). The fourth column is looked up by the
    # category name, so a row added here without a CATEGORY_TRUST entry raises
    # KeyError on the first render rather than printing an unqualified zero.
    rows = [
        ("DEAD", "never fires", n_dead, "fix frontmatter or remove"),
        ("MISSING_DESC", "tags only, no description", n_missing, "add trigger-condition description"),
        ("DRIFT", "output-framed description", n_drift, "rewrite first sentence in trigger-condition form"),
        ("DUPLICATE", "near-duplicate names", n_dup, "resolve ownership, merge, or rename"),
        ("STALE", f">{STALE_DAYS}d mtime, status ≠ active", n_stale, "review for removal"),
        ("PHANTOM_TOOL", "names a tool that does not exist", n_phantom, "replace with the real tool name"),
        ("MISSING_SCRIPT", "names a file absent from the tree", n_scripts, "land the file or repoint the citation"),
        (DESCRIPTION_CATEGORY, f"skill index shows it name-only ({len(desc_missing)}) "
         f"or cut at {desc_clip} chars ({len(desc_clipped)})", len(desc_rows),
         f"write a description; front-load its trigger in the first {desc_clip} chars"),
        # #4374. Deliberately a row of its own and not a third clause of the
        # DESCRIPTION gloss: DESCRIPTION's denominator is every parsed description,
        # this one's is the rendered-clipped population in `buried_trigger_context`,
        # and putting the smaller number beside the bigger gloss is how a count gets
        # read as a subset of the wrong set.
        (BURIED_TRIGGER_CATEGORY,
         f"rendered with a description, cut at {desc_clip} chars, and no trigger "
         f"marker inside what the cut shows",
         len(result.get("buried_trigger") or []),
         f"move the when-to-use clause into the first {desc_clip} chars — a reorder, "
         f"not a rewrite; a row with `first_marker: null` needs a clause authored"),
        # #4875: the non-`.py` figure rides on THIS row, computed here rather than typed into
        # the `#: CARRY TODAY` preamble above the carry table. A figure in prose rots the minute
        # a nightly writes a cite; a figure computed at render time is the same number the
        # section below prints, which is what lets `test_the_preamble_publishes_the_numbers_the_
        # table_actually_holds` re-derive it instead of trusting a literal.
        (LINE_CITE_CATEGORY, f"cites a source file by a line number, a shape that rots on the "
                             f"next commit; {n_excluded_cites} further cites sit in the "
                             "quarantined skills this ban counts but does not enforce; "
                             f"{n_other_cites:,} non-.py line cites in {n_other_skills:,} "
                             f"served SKILL.md ({n_other_records:,} records exempt)",
         n_line_cite,
         "cite the symbol instead: `path.py::symbol_name`, which survives the next commit"),
        (LINE_CITE_STALE_CATEGORY, "an exemption names a cite its file no longer holds, so "
                                   "the keep became a false claim in the ban's own list",
         n_line_cite_stale,
         "delete the entry from LINE_CITE_GRANDFATHERED; re-add it only if the cite returns"),
        (INJECTION_CATEGORY, "instructs acting on remote instructions/config, or pipes remote content into a shell",
         n_inj, "rewrite to name a local/pinned step, or list in INJECTION_ALLOWLIST with a reason"),
        (DEAD_UNIT_CATEGORY, "runs systemctl against a unit in neither unit root",
         n_dead_unit, "restart the real supervisor (supervisorctl) or install the unit"),
        # #4419. Its own row rather than a clause of MISSING_SCRIPT: that bucket's
        # claim is a path that is not on disk, this one's is a command whose literal
        # does not close, and the two repairs are different files.
        (BAD_INTERPOLATION_CATEGORY,
         "re-opens a string literal inside its own \\(...) interpolation",
         n_bad_interp,
         "bind the default above the filter as a jq variable and name that variable "
         "inside the interpolation"),
        # #4965. The count is findings only — a skill whose `ends_when` now passes, plus
        # a predicate that cannot be evaluated — because an `unmet` condition is the
        # healthy state of a scoped job still running and counting it would make every
        # in-flight migration read as a defect. `scoped_skill_context.declared` says how
        # many skills could be seen at all, which is the number this row cannot carry.
        (SCOPED_CATEGORY, "an `ends_when` end condition that already passes, or one "
                          "that cannot be run",
         n_scoped,
         "archive the skill in one revertable commit naming the measured output, or "
         "repair the predicate so the end condition can be evaluated"),
    ]
    lines.append("| category | count | action | is this count trustworthy? |")
    lines.append("|---|---|---|---|")
    for category, gloss, count, action in rows:
        # `result` goes in because DUPLICATE's justification is a measurement, not
        # prose: the cell prints the pairs THIS scan's description gate dropped.
        # Every other category ignores the argument.
        lines.append(f"| {category} ({gloss}) | **{count}** | {action} | "
                     f"{trust_cell(category, result)} |")
    lines.append("")
    # One row per rule in the table, always, including the rules that matched
    # nothing. `n_phantom` is the precedent for why: until 2026-09-11 the count
    # printed while the section did not, and a reader could not tell "no findings"
    # from "the check is not wired up". #677's remote-instruction rule matches zero
    # live skills today, so without these rows its zero would be exactly that
    # ambiguity — and the whole point of shipping it is that the number gets
    # re-measured weekly instead of being asserted once at implementation time.
    lines.extend(render_size(result))
    lines.append(f"### {INJECTION_CATEGORY} — per-rule counts")
    lines.append("")
    lines.append("| rule | matched lines | skills |")
    lines.append("|---|---|---|")
    for rule_name in sorted(INJECTION_RULES):
        lines.append(f"| `{rule_name}` | {inj_lines.get(rule_name, 0)} "
                     f"| {inj_skills.get(rule_name, 0)} |")
    lines.append("")
    # A measurement beside the table, never a row in it: 0 of 194 skills carried
    # `written_by` when the key was introduced, so as a finding it would have
    # read 194 on every run and hidden the categories that can fail.
    authorship = result.get("authorship") or {}
    n_unrecorded = len(authorship.get("unrecorded", []))
    lines.append("### Authorship (`written_by`)")
    lines.append("")
    lines.append(f"Machine-written live skills: **{authorship.get('machine_written', 0)}** · "
                 f"interactive: **{authorship.get('interactive', 0)}** · "
                 f"no `written_by`: **{n_unrecorded}** of {total}.")
    by_job = authorship.get("by_job") or {}
    if by_job:
        lines.append("")
        lines.append("| job | skills |")
        lines.append("|---|---|")
        for job, n in by_job.items():
            lines.append(f"| `{job}` | {n} |")
    lines.append("")
    # #4925. The same standing as the measurement above it, and its own reason for
    # needing it: the overwhelming majority of the library declares no capability at
    # all, so as a category this would fire on nearly every skill every night and be a
    # gate that quarantines the library rather than a number that informs one. The
    # undeclared figure gets its own count because the defect this closes is precisely
    # that an unread declaration read as a passing one.
    cap = result.get("capability") or {}
    cap_skills = cap.get("skills") or []
    n_cap_undeclared = cap.get("undeclared", 0)
    lines.append("### Capability (`prerequisites` / `platforms`)")
    lines.append("")
    lines.append(f"Satisfied: **{cap.get('satisfied', 0)}** · "
                 f"unmet: **{cap.get('unmet', 0)}** · "
                 f"undeclared: **{n_cap_undeclared}** of {total}.")
    lines.append("")
    lines.append(f"`undeclared` is the count of skills naming no requirement, not a pass: "
                 f"{n_cap_undeclared} of {total} were never checkable, and only the "
                 f"{len(cap_skills)} that declared something are listed below. Commands "
                 "resolve through `shutil.which` and must ALL be present, environment "
                 "variables against `os.environ` (an empty value counts as unmet) and must "
                 "ALL be set, and `platforms:` is the list of systems a skill supports, so "
                 "ANY entry matching the running OS honours it. A measurement, like the "
                 "section above: in no category row, no finding count and no verdict.")
    if cap_skills:
        lines.append("")
        lines.append("| skill | state | unmet because |")
        lines.append("|---|---|---|")
        for row in cap_skills:
            lines.append(f"| `{row['name']}` | {row['state']} | "
                         f"{', '.join(row['missing']) or '—'} |")
    lines.append("")
    # #4965. The same standing as the two sections above it and the same reason for
    # needing it: the category row counts only findings, so a skill whose migration is
    # still running is deliberately not one, and the population it can see is only the
    # skills that wrote an end condition down. Rendered unconditionally, because the
    # library declares no `ends_when` today and a section that appeared only on a finding
    # would make "nothing is due to retire" and "nothing was ever declared" one page.
    lines.extend(render_scoped(result))
    lines.extend(render_incident_refs(result))
    lines.append("This report is **advisory**. No automatic changes.")
    lines.append("")

    if result.get("error"):
        lines.append(f"⚠️ Error: {result['error']}")
        return "\n".join(lines) + "\n"

    # DEAD
    if n_dead:
        lines.append(f"## DEAD — {n_dead} skills that never score > 0")
        lines.append("")
        lines.append("These skills have missing or unparseable metadata. The live scorer")
        lines.append("(`agent_mcp.skills._score_skill` with `require_metadata_hit=True`)")
        lines.append("returns 0.0 for any query, so they can never be auto-injected.")
        lines.append("")
        for item in result["dead"]:
            lines.append(f"- **{item['name']}**")
            for r in item["reasons"]:
                lines.append(f"  - {r}")
            lines.append(f"  - path: `{item['path']}`")
        lines.append("")

    # MISSING_DESC
    if n_missing:
        lines.append(f"## MISSING_DESC — {n_missing} skills with tags but no description")
        lines.append("")
        lines.append("Description field is missing or empty. The live scorer still matches via")
        lines.append("name and tags, but loses the 2× weight on description hits. In practice")
        lines.append("these fire only when the user's query directly mentions the skill name")
        lines.append("or an exact tag — which is most of the time not what the skill is for.")
        lines.append("")
        lines.append("| name | tags |")
        lines.append("|---|---|")
        for item in result["missing_desc"]:
            tag_str = ", ".join(f"`{t}`" for t in item["tags"][:5])
            if len(item["tags"]) > 5:
                tag_str += f" (+{len(item['tags']) - 5} more)"
            lines.append(f"| `{item['name']}` | {tag_str} |")
        lines.append("")

    # PHANTOM_TOOL
    if n_phantom:
        lines.append(f"## PHANTOM_TOOL — {n_phantom} skills naming tools that do not exist")
        lines.append("")
        lines.append("These skills instruct the model to call a tool the aggregator does not")
        lines.append("advertise. The call fails with an unknown-tool error and the model takes")
        lines.append("whatever fallback the skill documents — which is how the archived")
        lines.append("`websearch` skill (`web_search`, `web_fetch`) taught Lloyd to shell out to")
        lines.append("`curl` for every web lookup. Replace with the real name:")
        lines.append("`http_search` / `http_fetch` / `http_request` for the web, `Read` /")
        lines.append("`Write` / `Edit` / `Grep` / `Glob` for files, `skills_read` for skills,")
        lines.append("`Task` for subagents, `memory_read` / `memory_add` for memory.")
        lines.append("")
        lines.append("| name | phantom tools |")
        lines.append("|---|---|")
        for item in result["phantom"]:
            lines.append(f"| `{item['name']}` | {', '.join(f'`{t}`' for t in item['tools'])} |")
        lines.append("")

    # DRIFT
    if n_drift:
        lines.append(f"## DRIFT — {n_drift} skills with output-form descriptions")
        lines.append("")
        lines.append("First sentence of the description neither starts with a short imperative")
        lines.append(f"verb nor contains a trigger word ({', '.join(sorted(TRIGGER_WORDS))}).")
        lines.append("These still fire but fire less often than they should — the description")
        lines.append("describes *what the skill is* rather than *when to use it*.")
        lines.append("")
        lines.append("**Good form:** `Use this skill to configure X when Y.`")
        lines.append("**Bad form:** `X subsystem that does Y.`")
        lines.append("")
        for item in result["drift"]:
            lines.append(f"- **{item['name']}** — {item['reason']}")
            lines.append(f"  - current: `{item['description']}`")
        lines.append("")

    # DUPLICATES
    if n_dup:
        lines.append(f"## DUPLICATE — {n_dup} near-duplicate name pairs")
        lines.append("")
        lines.append("Similarity ≥ {:.0%} on the raw name string. Resolve by merging,".format(DUPLICATE_EDIT_RATIO_THRESHOLD))
        lines.append("renaming one, or establishing a clear scope boundary.")
        lines.append("")
        for a, b, ratio in result["duplicates"]:
            lines.append(f"- `{a}` ↔ `{b}` — similarity {ratio}")
        lines.append("")

    # STALE — renders on the usage half alone, not only on the mtime half.
    #
    # The gate used to be `if n_stale:`, and `n_stale` is 0 by construction (see
    # `check_stale`), so the whole section was unreachable: the one place that
    # could say what staleness measurement exists was only printed when the check
    # that cannot fire happened to fire. Usage data is what is measurable now, so
    # the section leads with the inert half and prints the live half regardless.
    usage = result.get("usage") or {}
    staled = result.get("stale_context") or {}
    if n_stale or usage or staled:
        lines.append(f"## STALE — {n_stale} skills > {STALE_DAYS} days since last edit")
        lines.append("")
        if staled:
            # #4614: both the intro and the age bullet are BRANCHED on the
            # measured flag. They used to print the below-threshold framing
            # unconditionally beside the flag's own value, so once the oldest
            # scanned file crossed `STALE_DAYS` the section asserted the
            # ceiling and its failure in one sentence. Neither arm recites a
            # comparison the other arm would falsify.
            if staled["oldest_could_trip"]:
                lines.append("This 0 is not a measurement of staleness. The age ceiling has")
                lines.append("moved on this library, so the count rests on the exemption half")
                lines.append("alone:")
            else:
                lines.append("This 0 is not a measurement of staleness. Two halves of the check are")
                lines.append("inert on this library, and both would have to move before the count meant")
                lines.append("anything:")
            lines.append("")
            lines.append("- `check_stale` returns `(False, 0)` **before reading the age** for any")
            lines.append(f"  skill marked `status: active` — {staled['marked_active']} of "
                         f"{staled['total']} scanned skills carry that mark, and")
            lines.append("  the age of those files is never read, so `age_days` is 0 rather than old.")
            lines.append(f"- The oldest `SKILL.md` in the scanned roots is {staled['max_age_days']} days old,")
            if staled["oldest_could_trip"]:
                lines.append(f"  past the {STALE_DAYS}-day threshold: `max_age_days` exceeds the")
                lines.append("  threshold is true, so an un-marked file that age would trip the")
                lines.append("  count today. The 0 rests on the arm above — `check_stale`'s early")
                lines.append(f"  return on `status: active`, marked on {staled['marked_active']} of "
                             f"{staled['total']} scanned skills.")
            else:
                lines.append(f"  below the {STALE_DAYS}-day threshold, so the "
                             f"{staled['unmarked']} skills without the mark cannot")
                lines.append("  reach it either: `max_age_days` exceeds the threshold is false.")
            lines.append("")
            lines.append("Re-marking the library, or retiring the mtime/status check outright, is a")
            lines.append("governance call rather than a lint one (#1603). What the lint can measure is")
            lines.append("usage, and it is measured below.")
        else:
            lines.append("Not marked `status: active`. Review for removal or promotion.")
        if n_stale:
            lines.append("")
            lines.append("| name | age (days) | status |")
            lines.append("|---|---|---|")
            for item in sorted(result["stale"], key=lambda x: -x["age_days"]):
                lines.append(f"| `{item['name']}` | {item['age_days']} | {item['status']} |")
        lines.append("")
        lines.extend(usage_lines(usage, result.get("names", [])))
        lines.append("")
        lines.extend(render_use_stale(result))

    # `n_phantom` belongs in this condition and was missing from it until
    # 2026-09-11. It is computed above, printed in the table, and rendered as
    # its own section — so a night whose ONLY defect was skills naming tools
    # that do not exist produced a report reading `| PHANTOM_TOOL … | **1** |`
    # in the table and `## ✅ Clean — All skills pass lint` in the body, which
    # is the one category a reader most needs to not miss: a skill naming a
    # tool that does not exist is actively harmful, because the model calls it,
    # gets an unknown-tool error, and takes whatever fallback the skill listed.
    # That is how `web_search`/`WebSearch` taught it to shell out to `curl` for
    # every web lookup on 2026-09-04. Found by task #70's own calibration pass
    # (2026-09-10, finding A1), which proved it by calling `render_report()`
    # with a phantom-only result.
    # MISSING_SCRIPT — #874. The corpus-wide assertion lives in the test suite
    # (`test_no_shipped_skill_names_an_absent_repo_script`), so a row whose path is
    # not listed in `KNOWN_ABSENT_SCRIPTS` has already turned the suite red; this
    # section is where a reader sees WHICH skill and WHICH path, which a non-empty
    # dict in an assert message says only once.
    if n_scripts:
        lines.append(f"## MISSING_SCRIPT — {n_scripts} skill(s) naming a file absent from the tree")
        lines.append("")
        lines.append("This is the gap that let a skill ship a day pointing at a script its")
        lines.append("round never committed, and since #4367 the gap that let one tell the")
        lines.append("reader to `ls` a store the box moved out from under it. Land the file,")
        lines.append("or repoint the citation — and when the row names a line, the repair is")
        lines.append("that line, not the skill.")
        lines.append("")
        lines.append("| skill | absent path(s) |")
        lines.append("|---|---|")
        for item in result["missing_script"]:
            cells = []
            for s in item["scripts"]:
                if s.get("kind") == "command-operand":
                    # The repair is a one-line edit, so the row names the line and
                    # the command that authored it (#4367) — a bare path would make
                    # the reader grep the skill for it.
                    cells.append(f"`{s['path']}` at :{s['line_no']} — "
                                 f"`{s['command']}`")
                else:
                    cells.append(f"`{s['path']}`")
            lines.append(f"| `{item['name']}` | {', '.join(cells)} |")
        lines.append("")

    # LINE_CITE — #4718. The corpus-wide assertion lives in
    # `tests/test_skill_lint_gates.py`, so an unexempted cite has already turned the suite
    # red before this prints; the section is the audit surface that names WHICH skill cites
    # WHICH line, plus the three figures a reader needs to disagree with the count: how many
    # cites the carry table assembles, the cites this ban does not enforce because the loader
    # will not serve the skill holding them, and (#4858) the cites in the sibling `*.md` the
    # ban does not grade. The last of those three is why the section prints on an otherwise
    # clean graded scan: a heading that can only appear beside a finding disappears with the
    # finding, and takes its caveat about what the 0 does not cover along with it.
    if (n_line_cite or n_line_cite_stale or line_cite_excluded
            or n_sibling_cites or n_other_cites):
        lines.append(f"## {LINE_CITE_CATEGORY} — {n_line_cite} skill(s) cite a source file "
                     "by a line number")
        lines.append("")
        lines.append(f"A `path.py:<line>` cite rots on the next commit; the durable form is "
                     f"`path.py::symbol`. {n_carried_cites} pre-existing cites are carried by "
                     "name in `LINE_CITE_GRANDFATHERED`, so a 0 here means no NEW line cite, "
                     "never no line cite.")
        if n_sibling_cites:
            lines.append(f"{n_sibling_cites} further cites sit in {n_sibling_files} sibling "
                         f"`*.md` beside {len(line_cite_siblings)} served skill(s). This ban "
                         "does not grade those files (#4718: they are dated-witness archives; "
                         "#4858: no refusal at either commit door either), so the 0 in the "
                         "heading above says nothing about them — a green served-SKILL.md scan "
                         "is never a clean corpus.")
        # #4875: the extension axis, and the reason this line is not inside an `if n_line_cite:`
        # — the run a reader quotes the scan from is the one with nothing to report.
        if n_other_cites:
            lines.append(
                f"{n_other_cites:,} non-.py line cites in {n_other_skills:,} served SKILL.md "
                f"({n_other_records:,} records exempt). Those K are classified from the cite's "
                "own text by `RECORD_CITE_RES` — a run id or a dated record, never a list of "
                "skills — and the sentence that made this line necessary is the one above: the "
                "matcher is `.py`-only by #4776's ruling, so a 0 in this heading counts none of "
                "them. None of them fails this run or refuses a land at either door either.")
        if line_cite_excluded:
            lines.append(f"{n_excluded_cites} further cites sit in "
                         f"{len(line_cite_excluded)} quarantined skill(s): counted, not "
                         "failed, because the loader will not serve them to the agent.")
        lines.append("")
        if n_line_cite:
            lines.append("| skill | cites | fix |")
            lines.append("|---|---|---|")
            for finding in line_cite:
                cites = ", ".join(f"`{c}`" for c in finding["cites"])
                lines.append(f"| `{finding['name']}` | {cites} | re-point each to the "
                             "symbol it names |")
            lines.append("")
        if n_line_cite_stale:
            lines.append(f"### {LINE_CITE_STALE_CATEGORY} — {n_line_cite_stale} skill(s) "
                         "hold an exemption whose cite is gone")
            lines.append("")
            lines.append("| skill | gone cite | the reason it was kept |")
            lines.append("|---|---|---|")
            for finding in result.get("line_cite_stale", []):
                for ex in finding["exemptions"]:
                    why = ex["reason"][:160].replace("|", "\\|")
                    lines.append(f"| `{finding['name']}` | `{ex['cite']}` | {why} |")
            lines.append("")
        if line_cite_excluded:
            lines.append(f"### {LINE_CITE_CATEGORY}: excluded by the loader, counted here")
            lines.append("")
            lines.append("| skill | status | cites |")
            lines.append("|---|---|---|")
            for row in line_cite_excluded:
                cites = ", ".join(f"`{c}`" for c in row["cites"])
                lines.append(f"| `{row['name']}` | {row['status']} | {cites} |")
            lines.append("")

    # INJECTION_PATTERN — #677. The corpus-wide assertion lives in
    # `tests/test_skill_lint_gates.py`, so a hit that is not in INJECTION_ALLOWLIST
    # has already turned the suite red; this section is the audit surface that shows
    # WHICH line of WHICH skill matched WHICH rule, quoted, plus the reason each
    # permitted hit carries. Allow-listed hits print too: the permit is on the gate,
    # not on being seen, so an entry cannot outlive the line it was written for
    # without someone reading the line out of the report.
    if n_inj:
        lines.append(f"## {INJECTION_CATEGORY} — {n_inj} skill(s) whose body matches an injection-shaped rule")
        lines.append("")
        lines.append("This is a review queue, not a detector: a regex over English misses")
        lines.append("paraphrase, so zero here means 'no match', never 'no risk'. The runtime")
        lines.append("measurement stays backlog #590.")
        lines.append("")
        lines.append("| skill | rule | line | quoted match | allow-list reason |")
        lines.append("|---|---|---|---|---|")
        for finding in injection:
            for hit in finding["hits"]:
                quoted = hit["line"].strip().replace("|", "\\|")
                reason = hit["allow_reason"].replace("|", "\\|") or "*(not allowed: the gate fails on this line)*"
                lines.append(f"| `{finding['name']}` | `{hit['rule']}` "
                             f"| {hit['line_no']} | `{quoted[:160]}` | {reason} |")
        lines.append("")

    if desc_rows:
        lines.append(f"## {DESCRIPTION_CATEGORY} — what the skill index can say "
                     f"(clip {desc_clip} chars)")
        lines.append("")
        lines.append("A skill with no description is advertised by name alone when "
                     "`skills.index.descriptions` is on; a clipped one shows its "
                     "first characters only. Clipped rows are advisory.")
        lines.append("")
        lines.append("| skill | reason | chars | index shows |")
        lines.append("|---|---|---|---|")
        ordered = desc_missing + sorted(desc_clipped, key=lambda d: -int(d.get("chars", 0)))
        for d in ordered[:40]:
            shown = (d.get("index_text") or "*(name only)*").replace("|", "\\|")
            lines.append(f"| `{d['name']}` | {d['reason']} | {d.get('chars', 0)} | {shown} |")
        if len(ordered) > 40:
            lines.append(f"| … | {len(ordered) - 40} more | | |")
        lines.append("")

    # BURIED_TRIGGER — #4374. Prints on its context block, not on its count, which
    # is the module's own precedent (STALE renders on the usage half alone): the
    # section is the only place that can say WHY the count is what it is, and a
    # gate on `if n_buried:` would hide the two cases where a 0 is not health —
    # descriptions switched off, and a run that measured nothing at all.
    bt_rows = result.get("buried_trigger")
    bt_ctx = result.get("buried_trigger_context")
    if bt_rows or bt_ctx:
        n_bt = len(bt_rows or [])
        lines.append(f"## {BURIED_TRIGGER_CATEGORY} — {n_bt} rendered description(s) "
                     f"cut before their trigger (window {desc_clip} chars)")
        lines.append("")
        if bt_ctx:
            lines.append(f"Measured over {bt_ctx['rendered_clipped']} of the "
                         f"{bt_ctx['index_described']} skills the index renders with any "
                         f"description at all — those {bt_ctx['rendered_clipped']} are the "
                         f"ones whose line carries a description longer than the "
                         f"{bt_ctx['clip']}-char clip, and they are the population the "
                         "model half-sees. Skills cut at the clip but rendered name-only "
                         "(the description budget ran out first) are NOT counted: their "
                         "text is never shown, so their ordering is not yet a routing "
                         "defect. The membership and length arms are measurements; the "
                         "marker arm is TRIGGER_WORDS matched over prose, so this count "
                         "is advisory.")
            if not bt_ctx["descriptions_on"]:
                lines.append("")
                lines.append("`skills.index.descriptions` is off, so the index renders no "
                             "description at all and the count above is 0 for that reason, "
                             "not because every trigger is front-loaded.")
            if bt_ctx["clause_free"]:
                lines.append("")
                lines.append(f"{bt_ctx['clause_free']} of the {n_bt} rows below have no "
                             "TRIGGER_WORDS marker anywhere in the description, not just "
                             "outside the window: those need a when-to-use clause authored, "
                             "and #4373 records that adding one to an already over-cap "
                             "description is refused by the automod contract check, so that "
                             "half is a human ruling, not a worker task.")
            # #5294. The section must carry its own reading, because the count above is
            # grant arithmetic and nothing else on the page says so. Measured on the live
            # library: the 2026-12-14 → 12-18 gap moved the count 21 → 25 with ZERO
            # commits to any of the twelve `SKILL.md` files whose rows appeared or
            # disappeared, while `index_described` sat at 69 in both runs — so the five
            # sizes this block used to publish could not show a 12-row change, and a
            # reader comparing the numbers went looking for an edit nobody had made.
            lines.append("")
            lines.append(
                "Who sits in that population is granted, not earned: "
                "`_skills_index_lines` fills one whole-index character budget in "
                "daily-rank order, so the description budget and the daily rank table "
                "together decide which skills get a description line at all. One added "
                "skill, or one day of telemetry, moves several across that line at "
                "once — so a change in the count above, or in the row list, between "
                "two runs is NOT evidence that any `SKILL.md` description was edited.")
            names = (bt_ctx.get("index_described_names")
                     if isinstance(bt_ctx.get("index_described_names"), list) else None)
            if names:
                lines.append(f"Membership: the {len(names)} skill(s) granted a "
                             f"description line, alphabetical: "
                             f"{', '.join(str(n) for n in names)}")
            elif names is not None:
                lines.append("Membership: the index granted no description line this "
                             "run, so the measured population is empty.")
            delta = (bt_ctx.get("membership_delta")
                     if isinstance(bt_ctx.get("membership_delta"), dict) else None)
            if delta and delta.get("baseline") == "previous-run":
                joined = delta.get("added") or []
                left = delta.get("removed") or []
                lines.append(
                    f"Membership diff vs the report stamped "
                    f"`{delta.get('baseline_generated_at')}`: "
                    f"+{len(joined)} granted since "
                    f"({', '.join(f'`{n}`' for n in joined) or 'none'}), "
                    f"-{len(left)} no longer granted "
                    f"({', '.join(f'`{n}`' for n in left) or 'none'}), "
                    f"{delta.get('unchanged', 0)} unchanged — grant arithmetic, not "
                    "a corpus edit.")
            else:
                reason = ((delta or {}).get("reason")
                          or "no written report was read before this render")
                lines.append(f"Membership diff: no baseline ({reason}); the membership "
                             "above has nothing to compare against, which is not the "
                             "same as membership having not moved.")
        # A payload with NEITHER key — one stored before this category existed —
        # gets the table row and no section, the way every other category's missing
        # key does: the renderer does not describe a measurement it does not have,
        # and a section asserting a population it never counted would be the one way
        # for this row to print an unqualified zero.
        lines.append("")
        if n_bt:
            lines.append("`first marker` is where the first TRIGGER_WORDS word actually sits "
                         "— past the clip means a reorder fixes it, `none` means there is no "
                         "clause to move. The window is what the index line shows, cut the "
                         "way the renderer cuts it.")
            lines.append("")
            lines.append("| skill | chars | first marker | what the index shows |")
            lines.append("|---|---|---|---|")
            for item in sorted(bt_rows, key=lambda b: -int(b.get("chars", 0)))[:40]:
                marker = ("none" if item.get("first_marker_at") is None
                          else f"`{item['first_marker']}` at {item['first_marker_at']}")
                window = (item.get("window") or "").replace("|", "\\|")
                lines.append(f"| `{item['name']}` | {item.get('chars', 0)} | {marker} "
                             f"| {window} |")
            if n_bt > 40:
                lines.append(f"| … | {n_bt - 40} more | | |")
        else:
            lines.append("Nothing fired: no rendered-clipped description has a marker-free "
                         "window. Read that as 'every skill the model half-sees shows a "
                         "marker inside its clip', which is narrower than 'no buried trigger' "
                         "— the marker scan is a word list, and a 0 here says nothing at all "
                         "about the skills cut to a name-only line.")
        lines.append("")

    # DEAD_SYSTEMD_UNIT — #1580. A command block that names a unit neither unit
    # root has is a step that cannot work on this box: the agent runs it, reads
    # `could not be found`, and has been taught by the skill's own prose to call
    # that a stale-queue/incident symptom. The section prints the line, because the
    # fix is a rewrite of that step and not of a count.
    if n_dead_unit:
        lines.append(f"## {DEAD_UNIT_CATEGORY} — {n_dead_unit} skill(s) running "
                     "systemctl against a unit that is not installed")
        lines.append("")
        lines.append("Neither `agent-services/systemd/` (the units the repo installs) nor")
        lines.append("~/.config/systemd/user/ has these names, so no `systemctl` on this")
        lines.append("box can start or stop them. Some name programs that moved to")
        lines.append("supervisord, where `supervisorctl` is the route; others name a")
        lines.append("unit this machine never had. Read each row before acting: rewrite")
        lines.append("the step, or land the unit file.")
        lines.append("")
        lines.append("| skill | unit | line | command |")
        lines.append("|---|---|---|---|")
        for item in result["dead_unit"]:
            for hit in item["units"]:
                cmd = hit["line"].replace("|", "\\|")
                lines.append(f"| `{item['name']}` | `{hit['unit']}` | {hit['line_no']} "
                             f"| `{cmd}` |")
        lines.append("")

    # BAD_INTERPOLATION — #4419. The line, not the count, because the defect is one
    # token in one step: #4270's reader could not tell a broken literal from a wrong
    # endpoint and filed the endpoint as the bug (#4261). The command cell escapes
    # pipes for the same reason the section above does — every jq filter in this
    # corpus is a chain of them.
    if n_bad_interp:
        lines.append(f"## {BAD_INTERPOLATION_CATEGORY} — {n_bad_interp} skill(s) with a "
                     "command that re-opens its own string")
        lines.append("")
        lines.append("A `\\(...)` inside a quoted command is evaluated inside that")
        lines.append("string, so a `\"` in its own body closes the string early and the")
        lines.append("program never parses. What the reader of such a skill sees is the")
        lines.append("command failing, not the quote: #4270's `jq` filter read as a dead")
        lines.append("endpoint and got a defect filed against the endpoint. Bind the")
        lines.append("default once above the filter (`(\"n/a\") as $na`) and name the")
        lines.append("variable inside the interpolation.")
        lines.append("")
        lines.append("| skill | interpolation | line | command |")
        lines.append("|---|---|---|---|")
        for item in result["bad_interpolation"]:
            for hit in item["interpolations"]:
                cmd = hit["line"].replace("|", "\\|")
                lines.append(f"| `{item['name']}` | `{hit['interpolation']}` "
                             f"| {hit['line_no']} | `{cmd}` |")
        lines.append("")

    if not (n_dead or n_missing or n_drift or n_dup or n_stale or n_phantom
            or n_scripts or n_inj or n_dead_unit or n_bad_interp or desc_missing):
        blind = untrustworthy_categories()
        if blind:
            # Every count is 0 and some of them could not have been anything
            # else. "All skills pass lint" was what the report said on
            # 2026-09-18 with DRIFT blind to 103 of 194 descriptions, so the
            # verdict names the categories whose zero is not a finding.
            lines.append("## No findings on the checks that can fail")
            lines.append("")
            lines.append("Every count is 0, but this is not a clean bill: "
                         f"{', '.join(blind)} cannot detect anything today, so "
                         "their zeros are not findings. Read them as:")
            lines.append("")
            for category in blind:
                lines.append(f"- **{category}** — 0 is not trustworthy: {CATEGORY_TRUST[category][1]}")
            lines.append("")
        else:
            lines.append("## ✅ Clean")
            lines.append("")
            lines.append("All skills pass lint. No advisories.")
            lines.append("")

    return "\n".join(lines) + "\n"


#: The OKF header this script declares for the file it owns (#1826).
#:
#: `validate_okf.py` grades the file on disk, so a report written without a
#: frontmatter block is a standing violation row no backfill can clear: the vault
#: maintenance step that types missing frontmatter stamped this file twice (vault
#: `8b064ccb` 09-18, `87d8f7db` 09-19) and the next lint firing overwrote both. The
#: writer of an overwritten file owns its frontmatter, so the declaration lives with
#: the write. `type` is the key the gate fails on; `segment` and `tags` are
#: convention, pinned to the values the item and #1692's owed entry agree on.
REPORT_FRONTMATTER_TYPE = "note"
REPORT_FRONTMATTER_SEGMENT = "autonomy"
REPORT_FRONTMATTER_TAGS = ["autonomy", "skill-lint"]


def render_frontmatter(result: dict) -> str:
    """The one `---` block that opens `REPORT_PATH`'s bytes.

    `timestamp` is `result["generated_at"]` — the same value `render_report` puts in
    the heading below it — and not a fresh `now()`: two sources would let a stale
    header sit above a fresh body. `yaml.safe_dump` rather than hand-joined strings,
    because the reader is `yaml.safe_load` and a scalar the emitter had to quote
    (`timestamp`, which plain YAML resolves as a date) has to come back as the string
    that was written. `default_flow_style=None` keeps `tags` on one line, the shape
    the item names.
    """
    ts = str(result["generated_at"])
    fields = {
        "type": REPORT_FRONTMATTER_TYPE,
        "segment": REPORT_FRONTMATTER_SEGMENT,
        "tags": list(REPORT_FRONTMATTER_TAGS),
        "summary": f"Skill-lint advisory report; {result['total']} live "
                   f"skills scanned, generated {ts}.",
        "timestamp": ts,
    }
    body = yaml.safe_dump(fields, sort_keys=False, allow_unicode=True,
                          default_flow_style=None, width=1_000_000)
    return f"---\n{body}---\n"


def main() -> int:
    result = lint()
    # Guarded like the `spill_delta` line below, for the same reason: a scan that found
    # no skills root returns the empty shape, which deliberately omits this context — an
    # absent key is an unanswered question, and a delta computed over a population that
    # was never measured would be the artifact asserting something it never checked.
    if isinstance(result.get("buried_trigger_context"), dict):
        # Read here, before anything is written, and off the JSON rather than the
        # markdown: this function is about to overwrite that file, and the membership the
        # previous run published is the only baseline that names the run a reader will
        # compare this one to. A git baseline would name the wrong run — the last vault
        # commit touching the report was four days and three runs before the previous
        # report, which is why #5294 reads the artifact instead (`spill_delta` below can
        # afford git because its subject is the corpus, not the last published set).
        result["buried_trigger_context"]["membership_delta"] = (
            rendered_membership_delta(
                result["buried_trigger_context"].get("index_described_names"),
                REPORT_PATH.with_suffix(".json")))
    # Git, so here and not in `lint()`: a test points `lint` at a temp root with
    # no history. The sample lives in the vault root the report is written into.
    vault = REPORT_PATH.parent.parent
    if (vault / ".git").exists() and "size" in result:
        result["size"]["spill_delta"] = spill_delta(vault)
    # Header here, not inside `render_report`: that function returns the report BODY
    # for anyone who wants the prose, and the OKF block is a property of the file
    # this function writes. Prepending, never replacing — the body's bytes are
    # unchanged, they only start further down.
    report = render_frontmatter(result) + render_report(result)
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(report, encoding="utf-8")
    # Also emit a compact JSON alongside for tooling consumers.
    json_path = REPORT_PATH.with_suffix(".json")
    json_path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")

    # Counted here, not read out of `render_report`: that is a different
    # function's local, and until this line was fixed the totals line raised
    # NameError on every run that got this far — the one signal the new rule
    # emits was the one that could not print.
    n_scripts = len(result.get("missing_script", []))

    print(f"Wrote {REPORT_PATH}")
    print(f"Wrote {json_path}")
    # .get, like every count on the Totals line below: a caller that hands
    # `lint` a stub result must still get its totals printed.
    size = result.get("size")
    if size:
        print(f"Size: over_cap={size['over_cap']}/{size['count']} (>{MAX_BODY_LINES} lines), "
              f"over_char_cap={size['over_char_cap']}/{size['count']} "
              f"(>{size['char_cap']} chars, {size['char_cap_corpus']} corpus), "
              f"p50={size['p50_lines']} p90={size['p90_lines']} max={size['max_lines']}")
    # `phantom` was absent from this line as well, same class of gap one category
    # earlier: the count reached the report and not the stdout the nightly job's
    # log keeps, so `web_search`-shaped breakage had no line to grep.
    # #4965: `due/unmet/unrunnable`, printed unconditionally like the capability figures
    # below it. `scoped_skill=0/0/0` is the truthful state of a library that declares no
    # end condition, and it has to be greppable in the run log to tell that apart from a
    # bucket that never ran — the one printout this report's own numbers reach.
    scoped_ctx = result.get("scoped_skill_context") or {}
    print(f"Totals: total={result['total']}, dead={len(result.get('dead', []))}, "
          f"missing_desc={len(result.get('missing_desc', []))}, "
          f"drift={len(result.get('drift', []))}, dup={len(result.get('duplicates', []))}, "
          f"stale={len(result.get('stale', []))}, "
          f"phantom={len(result.get('phantom', []))}, "
          f"missing_script={n_scripts}, "
          f"dead_unit={len(result.get('dead_unit', []))}, "
          f"bad_interpolation={len(result.get('bad_interpolation', []))}, "
          f"injection={len(result.get('injection', []))}, "
          f"description={len(result.get('description', []))}, "
          f"machine_written={(result.get('authorship') or {}).get('machine_written', 0)}, "
          f"unrecorded_author={len((result.get('authorship') or {}).get('unrecorded', []))}, "
          f"scoped_skill={scoped_ctx.get('due_to_retire', 0)}/"
          f"{scoped_ctx.get('unmet', 0)}/{scoped_ctx.get('unrunnable', 0)}")
    refs = result.get("incident_ref") or {}
    if refs:
        print(f"Incident refs: issues={refs['issues']} dates={refs['dates']} "
              f"total={refs['total']} in {refs['with_refs']}/{refs['skills']} skills")
    use = (result.get("use_stale") or {}).get("counts")
    if use:
        _off, _nor = use.get("stale_offered", 0), use.get("stale_no_row", 0)
        print(f"Use-stale: stale={_off + _nor} (offered={_off} no_row={_nor}) "
              f"used={use.get('used', 0)} pinned={use.get('pinned', 0)} "
              f"grace={use.get('grace', 0)} unmeasured={use.get('unmeasured', 0)}")
    return 0


# ── #4336: who moved a body past the cap, and a durable record of the crossing ──────
#
# This block is at the TAIL of the module and `live_char_cap_census` forward-references it
# for the reason #4332 wrote into `app/harness/protected_paths.py`: this file is cited by
# line number from places a code round cannot edit — `architecture/skills.md:35` and
# `:529` and `architecture/autonomy-jobs.md:793` cite `skill_lint.py:372` and `:392`, and
# `tests/test_autonomy_jobs_doc_claims.py:6668` grades that one — so new code is appended
# and never inserted above a cited line.
#
# What it is for: the census could say THAT 30 of 208 bodies sit past
# `SKILL_BODY_CHAR_CAP` and how big each is; it could not say who put it there.
# `nightly-reflection-signals` went 156,329 -> 167,502 body chars in 48 hours across vault
# commits 78357539e..f775c602b, authored `lloyd-nightly-reflection-config` and
# `lloyd-nightly-reflection-knowledge-write`, and 0 of the promotions ledger's 85,295 rows
# recorded it: the growth arm at `scripts/automod/vault_round.py:3091` binds only
# `vault_land`, and the other commit door, `scripts/util/vault-commit.sh`, never reads the
# cap at all. So the spill question was argued instead of measured. Attribution comes from
# the vault's own history, and a crossing is appended to a FILE, because stdout dies with
# the run and `~/obsidian/autonomy/skill-lint-report.md` was three days stale on
# 2026-11-16 — the same reason `live_char_cap_census` refuses to quote that report.
#
# Two claims this block deliberately does NOT make. An AUTHOR does not name the route:
# `_land` — not the `land()` wrapper — commits with the ambient identity (`vault_round.py:2580`),
# authored `alansrobotlab` like 3,040 other vault commits, which is why the row carries the
# commit SUBJECT as well and a reader classifies from both. And this writes no ceiling:
# `SKILL_BODY_CHAR_CAP` and `SKILL_CONTRACT_ENFORCE` are untouched, the growth arm is
# untouched, and the 30 bodies frozen on 2026-11-16 stay a backlog that #4191 ruled each
# spill settles as its own item.

#: Row keys `live_char_cap_census` adds to an over-cap skill, beside #4191's
#: `name`/`body_chars`/`siblings`. None-valued when the skill is not inside a git repo, or
#: the repo cannot be read: an unknown author is reported as unknown, never blamed.
ATTRIBUTION_KEYS = ("last_commit_sha", "last_commit_author", "last_commit_subject",
                    "body_char_delta", "prev_body_chars", "crossed")

#: Where a crossing is recorded, under `$LLOYD_DATA` — not into
#: `~/obsidian/autonomy/skill-lint-report.md`, which regenerates nightly and was three
#: days old on 2026-11-16, and not into `promotions.jsonl`, which is the land route's own
#: ledger and would then be read as the record of routes it does not cover.
CHAR_CAP_CROSSINGS_REL = ("skill-lint", "char-cap-crossings.jsonl")

#: The new store's own horizon, applied on append. The retention sweep's rule is that a
#: store missing from its table is a store nothing bounds, and this store is not in that
#: table: self-bounding here is what keeps #4336 a single-surface code change instead of a
#: vault skill edit too. Age is measured against the ROW's own ISO stamp, never the file's
#: mtime — a file appended to every day is forever young by mtime and would never trim.
CROSSING_MAX_AGE_DAYS = 90
CROSSING_MAX_ROWS = 500


def _git_vault(vault: Path, *args: str) -> str:
    """`git -C vault ...` on stdout, "" on any failure. A skill outside any repo, a repo
    with no commits, and a path git has never seen are one answer here: unknown. Attribution
    is observability, and observability that can throw is a refusal in the way.
    """
    try:
        return subprocess.run(["git", "-C", str(vault), *args], capture_output=True,
                              text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _repo_owner(skill_file: Path, vault: Optional[Path]) -> tuple[Path, str] | None:
    """The repo owning `skill_file`, and that file's path relative to it; None if neither.

    `--show-toplevel` rather than a configured vault path, so the census attributes a
    skill wherever the corpus owner puts it, and the relative path it returns is the one
    to ask git about — `skills/<name>/SKILL.md` in the real vault, which is what makes the
    answer this skill's own history rather than the repo's last commit.
    """
    root = vault
    if root is None:
        out = _git_vault(skill_file.parent, "rev-parse", "--show-toplevel").strip()
        root = Path(out) if out else None
    if root is None:
        return None
    try:
        return root, skill_file.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _body_history(vault: Path, rel: str) -> list[dict]:
    """The last TWO commits touching `rel`, newest first, each with its body's char count.

    `_git_show` (#2158) is the module's one git body reader and `spill_delta` already
    consumes it — but over five frozen `SPILL_SAMPLE` names against one frozen baseline of
    2026-09-24T13:30:00, which answers "how far has the baseline drifted" and not "what did
    the last writer do". `nightly-reflection-signals` is not in that sample, so the
    library's largest body had no delta anywhere. This reuses `_git_show` over the last two
    commits of the file being censused; a one-commit file yields one entry, and that is not
    a transition.
    """
    hist = []
    for line in _git_vault(vault, "log", "-2", "--format=%H%x09%an%x09%s",
                           "--", rel).splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        sha, author, subject = parts
        text = _git_show(vault, sha, rel)
        if text is None:
            continue
        hist.append({"sha": sha, "author": author, "subject": subject,
                     "body_chars": len(parse_frontmatter(text)[1].strip("\n"))})
    return hist


def char_cap_attribution(skill_file: Path, vault: Optional[Path] = None) -> dict:
    """Who last changed this skill's own `SKILL.md`, and by how much.

    `body_char_delta` is the body chars at the LAST commit touching that path less the body
    chars at the commit before it — the named commit's own move — both counted with
    `skill_size`'s ruler (front matter out, edge newlines off), not the file's byte length,
    because front matter moves independently of a body. `crossed` is the event worth
    recording between those two commits: at or under the cap at the earlier one, past it at
    the later one. A skill past the cap at both commits is one of the 30 frozen on
    2026-11-16, and logging those every run would bury the signal in the count that made the
    record worth opening; a file with one commit has no earlier body to cross from, so its
    delta is absent rather than counted from zero.

    `skill_file` locates the path in the repo and measures nothing: the census's own
    working-tree count stays on its row as `body_chars`, and nothing here is computed from
    it, which is what keeps a dirty tree from charging uncommitted growth to the last
    committer.
    """
    blank = dict.fromkeys(ATTRIBUTION_KEYS, None)
    blank["crossed"] = False
    owner = _repo_owner(skill_file, vault)
    if owner is None:
        return blank
    root, rel = owner
    hist = _body_history(root, rel)
    if not hist:
        return blank
    latest, prev = hist[0], (hist[1] if len(hist) > 1 else None)
    # `body_chars` on the CENSUS row is the working tree, because that is what the census
    # counts; the three numbers here are COMMIT facts, read off the two commits named. That
    # split is deliberate and is the whole safety property: between two commits a nightly
    # writer can have the tree dirty, and a delta or a crossing computed against the on-disk
    # body would charge whoever committed last with growth that has not been committed by
    # anyone yet. The census's on-disk count is therefore reported beside them, never mixed
    # into them; on a clean tree — the normal nightly state — the two bodies are equal.
    return {"last_commit_sha": latest["sha"],
            "last_commit_author": latest["author"],
            "last_commit_subject": latest["subject"],
            "body_char_delta": (latest["body_chars"] - prev["body_chars"] if prev else None),
            "prev_body_chars": prev["body_chars"] if prev else None,
            "crossed": bool(prev and latest["body_chars"] > SKILL_BODY_CHAR_CAP
                             and prev["body_chars"] <= SKILL_BODY_CHAR_CAP)}


def char_cap_crossings_path() -> Path:
    """`$LLOYD_DATA/skill-lint/char-cap-crossings.jsonl`, the env var honoured like every
    other store path on this box so a test can point the writer at a temp directory."""
    try:
        data_root = resolve_data_root_for_tree()
    except DataRootMissing:
        data_root = Path.home() / "lloyd-data"
    return data_root.joinpath(*CHAR_CAP_CROSSINGS_REL)


def record_char_cap_crossings(skill_rows: Sequence[dict]) -> int:
    """Append one dated row per crossing; return how many rows were appended.

    One row per (skill, commit), not one per census run: the lint runs nightly AND the gate
    calls the census at every refusal, so a per-run append would re-write one event dozens
    of times and the file's length would stop meaning anything. A run with nothing new
    writes nothing — no empty file, no timestamp churn. On an append the store trims itself
    to `CROSSING_MAX_AGE_DAYS` and `CROSSING_MAX_ROWS`; a row whose stamp cannot be parsed
    is KEPT rather than destroyed and still counts against the row bound, because the bound
    is what stops unbounded growth and a format bug must not eat the history.
    """
    fresh = [row for row in skill_rows if row.get("crossed")]
    # A crossing row is only meaningful with both of its commit facts, and `crossed` is
    # computed from them, so a row missing either is a bug rather than a case: drop it.
    fresh = [row for row in fresh
             if row.get("prev_body_chars") is not None
             and row.get("body_char_delta") is not None]
    if not fresh:
        return 0
    path = char_cap_crossings_path()
    kept: list[dict] = []
    seen: set[tuple[str, str]] = set()
    if path.is_file():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if not line.strip():
                continue
            try:
                prior = json.loads(line)
            except ValueError:
                continue
            if not isinstance(prior, dict):
                continue
            seen.add((str(prior.get("skill")), str(prior.get("sha"))))
            try:
                age = (dt.datetime.now(dt.timezone.utc)
                       - dt.datetime.fromisoformat(str(prior.get("at"))))
            except (TypeError, ValueError):
                kept.append(prior)
                continue
            if age.days <= CROSSING_MAX_AGE_DAYS and age.total_seconds() >= 0:
                kept.append(prior)
    stamped = dt.datetime.now(dt.timezone.utc).isoformat()
    appended = 0
    for row in fresh:
        key = (row["name"], str(row["last_commit_sha"]))
        if key in seen:
            continue
        seen.add(key)
        # `body_chars` here is the COMMITTED body at the sha the row names — prev plus the
        # delta, both commit facts — not the census row's on-disk count. A reader holding
        # one row reconciles it against `git show <sha>`, and a number that only matched the
        # working tree at the instant of the read is the narration this store exists to
        # replace. On a clean tree the two are equal; they differ only when the census ran
        # with the tree dirty, which is when an on-disk number would be the wrong one.
        kept.append({"at": stamped, "skill": row["name"], "sha": row["last_commit_sha"],
                     "author": row["last_commit_author"],
                     "subject": row["last_commit_subject"],
                     "body_chars": row["prev_body_chars"] + row["body_char_delta"],
                     "body_char_delta": row["body_char_delta"]})
        appended += 1
    if not appended:
        return 0
    kept = kept[-CROSSING_MAX_ROWS:]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / (path.name + ".tmp")
        tmp.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in kept),
                       encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return 0
    return appended




# ── #4925: the capability declaration the corpus already carries ────────────
#
# 11 live skills declare `prerequisites:` and 5 declare `platforms:` — apple-notes,
# apple-reminders, blogwatcher, codebase-inspection, gif-search, linear, mcporter,
# notion, openhue, songsee, xitter, plus findmy and the archived
# research-paper-writing on the platform side. They are fossils of a loader gate the
# predecessor harness had: `knowledge/software/openclaw-skills-catalog.md` documents
# `metadata.openclaw.requires.bins` as "binary must exist on PATH (host-side check)".
# Lloyd inherited the file format and not the gate — `git grep -c prerequisites`
# returned a setup script, an architecture note and two eval corpora, and no code
# read any of them off a parsed front matter. The cost was visible the whole time:
# `memo`, `remindctl` and `blogwatcher` are all absent from this box, and the skills
# that need them were still offered inside the report's own 30-day window.
#
# This block reads the declaration and publishes what it says. It is a measurement
# beside `authorship` (#774) and `size` (#624), not a category: 199 of the 211 skills
# lint counts today declare nothing, so a gate over this would quarantine the library
# rather than inform anyone, and item #4925 rules that out for exactly that reason.
#
# Appended here at the TAIL for the reason #4336 wrote above: `architecture/skills.md`
# and `architecture/autonomy-jobs.md` cite `skill_lint.py:372` and `:392` by number
# and `tests/test_autonomy_jobs_doc_claims.py` grades the second, so nothing new may
# land above line 392 — including the `import os / platform / shutil` this block
# needs, which are therefore function-local, the pattern the sibling scripts already
# use (`scripts/step_conformance.py:2408`, `scripts/automod/round.py:1149`).

#: The states a scanned skill resolves to. Exactly one each, and `undeclared` is a
#: state rather than the absence of one — see `skill_capability`.
CAPABILITY_STATES = ("satisfied", "unmet", "undeclared")

#: How `platform.system()` answers versus how a SKILL.md spells the same OS. Left is
#: what this box says, right is what may be declared: the corpus says `macos`, and a
#: matcher keyed on `Darwin` alone would call apple-notes satisfied on Linux and
#: unmet on the only machine where `memo` exists.
OS_PLATFORM_ALIASES = {
    "linux": {"linux"},
    "darwin": {"darwin", "macos", "osx"},
    "windows": {"windows", "win32"},
}


def os_platform_tokens(sysname: Optional[str] = None) -> set[str]:
    """The names the running OS answers to, in the spelling the corpus uses."""
    import platform  # function-local: see the block header above
    name = (sysname or platform.system()).strip().lower()
    return set(OS_PLATFORM_ALIASES.get(name, {name}))


def _declared_items(value) -> tuple[list[str], list[str]]:
    """Split one declared key's value into names to check and names that are unreadable.

    Accepts a YAML list (block or flow), a bare scalar and a hand-written comma
    string: a hand edit uses any of those, and each of them names something the
    reader then has to check. An item that is not a string comes back unread rather
    than dropped, because a declaration that fails to parse must not become an empty
    one and then a `satisfied` — the absent-versus-empty defect again, one level down
    inside a single key.
    """
    if value is None:
        return [], []
    items = value if isinstance(value, (list, tuple)) else [value]
    named: list[str] = []
    unreadable: list[str] = []
    for item in items:
        if isinstance(item, str):
            named.extend(part.strip() for part in item.split(",") if part.strip())
        elif item is None:
            unreadable.append("null")
        elif isinstance(item, (dict, list, tuple)):
            unreadable.append(type(item).__name__)
        else:
            named.append(str(item))
    return named, unreadable


def skill_capability(name: str, fm: dict, *, which=None,
                     environ: Optional[dict] = None,
                     sysname: Optional[str] = None) -> dict:
    """Resolve one skill's declared capability to `satisfied`, `unmet` or `undeclared`.

    Three keys are read, each through the instrument that can answer for it:
    `prerequisites.commands` through `shutil.which` — the openclaw loader's "binary
    must exist on PATH (host-side check)" — `prerequisites.env_vars` through
    `os.environ`, and `platforms:` through `platform.system()`. A skill declaring
    several keys is `unmet` when ANY one of them fails, and `missing` names which, so
    the report carries the reason and not only the verdict. An environment variable
    set to the empty string counts as unmet: a skill whose `LINEAR_API_KEY=` exists
    gets an auth error, not a working tool.

    The two kinds of key compose differently, on purpose. Commands and environment
    variables are a conjunction — every one is needed — while `platforms:` is the set
    of systems the skill SUPPORTS, so any single entry matching the running OS honours
    it. xitter declares `[linux, macos]` and runs on this box; treating the list as an
    ALL would report it unmet on the OS it works on, and a measurement that invents
    failures is one people learn to ignore.

    Declaring neither key is its own state and never a pass. `notion` declares
    `env_vars` and no `commands:` (4 of the 11 do), so a reader scoped to `commands`
    alone would call it satisfied with the key unset. `requires:` is read as an alias
    of `prerequisites:` because that is the name #547 asked the corpus for while
    `prerequisites:` is the one the fossils already carry — so neither spelling can
    arrive later as a key nothing reads.

    `which`, `environ` and `sysname` are injectable so a test can name each key's
    failure on its own. Left alone they are this host's PATH, environment and OS, and
    `test_production_defaults_are_the_real_host_instruments` is the node pinning the
    wiring rather than the reading.
    """
    import os  # function-local: see the block header
    import shutil

    prereq = fm.get("prerequisites")
    if prereq is None:
        prereq = fm.get("requires")
    platforms = fm.get("platforms")
    if prereq is None and platforms is None:
        # No lookup happened, so nothing may be claimed. Note the asymmetry this
        # states: `prerequisites: {}` is an explicit declaration that nothing is
        # required and resolves `satisfied`, where a bare `prerequisites:` with
        # nothing under it is a stub and resolves `undeclared`.
        return {"name": name, "state": "undeclared", "missing": []}

    lookup = which or shutil.which
    env = os.environ if environ is None else environ
    here = os_platform_tokens(sysname)
    missing: list[str] = []

    def check(value, kind: str, honoured) -> None:
        named, unreadable = _declared_items(value)
        for item in named:
            if not honoured(item):
                missing.append(f"{kind}:{item}")
        for item in unreadable:
            missing.append(f"{kind}:?{item}")

    if isinstance(prereq, dict):
        check(prereq.get("commands"), "command", lambda n: lookup(n) is not None)
        check(prereq.get("env_vars"), "env", lambda n: bool(env.get(n)))
    else:
        # `prerequisites: [curl, jq]` is a hand-edit shape, and the only thing a
        # bare prerequisite list can mean here is commands.
        check(prereq, "command", lambda n: lookup(n) is not None)

    # `platforms:` is a DISJUNCTION where the two prerequisite keys are a
    # conjunction, and reading it the other way round is a real misjudgement rather
    # than a nuance: xitter declares `[linux, macos]` and runs here, so an ALL rule
    # would report it unmet on the OS it works on — which is the false-red this
    # measurement exists to avoid, since a wrong `unmet` is what makes the number
    # ignorable. The reason names the whole declared set, because the set is what
    # failed.
    named_platforms, unreadable_platforms = _declared_items(platforms)
    if named_platforms and not any(n in here for n in named_platforms):
        missing.append(f"platform:{','.join(named_platforms)}")
    for item in unreadable_platforms:
        missing.append(f"platform:?{item}")

    return {"name": name,
            "state": "satisfied" if not missing else "unmet",
            "missing": missing}


def capability_summary(rows: Sequence[dict]) -> dict:
    """The capability bucket: the three counts over the walk that produced `total`.

    The invariant the renderer and the tests both lean on is that the three states
    sum to `scanned`, and `scanned` is `total` — so an undeclared skill is a number in
    its own column and cannot be reached by shrinking the other two. Only the skills
    that declared something are listed: membership of the undeclared set is `names`
    minus that list, which is one of the reasons `names` is published at all.
    """
    states = Counter(r["state"] for r in rows)
    return {
        "satisfied": states.get("satisfied", 0),
        "unmet": states.get("unmet", 0),
        "undeclared": states.get("undeclared", 0),
        "scanned": len(rows),
        "skills": sorted(
            ({"name": r["name"], "state": r["state"], "missing": r["missing"]}
             for r in rows if r["state"] != "undeclared"),
            key=lambda r: r["name"]),
    }


# ── #4965: the scoped-skill end condition, executed and reported ────────────────────
#
# A migration-scoped skill states a before-state, an end-state and the transition, and
# it is supposed to die when the end-state is reached. Nothing in the skill surface
# could say when: the loader's entire lifecycle policy is one string test
# (`agent_mcp.skills._QUARANTINE_STATUSES`, read by `is_quarantined_skill_file`), and
# `git grep -l ends_when` over the library returned 0 of 223 `SKILL.md` on 2026-12-07.
# So the instruction that was only ever needed for one job stays loaded — the failure
# the source talk names is Zod still naming Zod three weeks after the switch to Effect
# Schema, and the instance on this box is #1580, where a skill outlived its own
# retirement banner.
#
# This block is the READ half only. It executes every `ends_when: {command, expect}`
# the corpus declares, publishes exactly one verdict per declaring skill, and names an
# `active` skill whose condition already passes as due to retire. It changes nothing:
# no status is written, no file is touched, no loader is consulted, and the archive
# decision stays a human's. The item's own Risk 1 is why — a nightly that can flip
# `status: archived` is a second vault writer that can delete a good skill's text, and
# `tests/test_archived_skill_artifacts.py` already proves a bench can REQUIRE a stale
# skill to stay loaded. #1603's 2026-10-20 ruling likewise keeps `check_stale`'s
# `status: active` exemption in place, and this block does not go near it: `STALE` is
# untouched, so a scoped skill is reported here and aged nowhere else.
#
# What is deliberately NOT here, because the item rules each out: the ast-grep-style
# static-rule half (#2574, parked), an anti-shortcut catalogue (#662, rejected by hand
# 2026-09-24), and the paired-arm cost benchmark (its owning item #4376 was closed
# `rejected`, and the harness it names does not exist).
def run_scoped_command(command: str, *, cwd: Optional[Path] = None,
                       timeout: int = SCOPED_COMMAND_TIMEOUT_SECONDS) -> dict:
    """Execute one scoped-skill predicate and return what it printed.

    `shell=True`, because the predicates a migration author writes are pipelines over
    `git grep`. That makes a skill's front matter a code-execution surface on this box,
    which is the price of a machine-checkable end condition and is the reason this
    function only reads a command and never a skill's body, never runs as a different
    user, and bounds the run by `timeout`. It writes nothing: no `cwd` escape, no
    cleanup, no retry.

    `failure` is "" for a command that ran, whatever its exit code. It is non-empty only
    for the two states that are NOT a verdict about the job — the timeout and an
    exec-level failure — so a caller can tell "the migration is not finished" apart from
    "the predicate could not be asked".
    """
    try:
        proc = subprocess.run(
            command, shell=True, cwd=str(cwd if cwd is not None else SCOPED_COMMAND_CWD),
            capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout if isinstance(exc.stdout, str) else ""
        return {"exit_code": None, "stdout": partial, "stderr": "",
                "failure": f"timed out after {timeout}s"}
    except OSError as exc:
        return {"exit_code": None, "stdout": "", "stderr": "",
                "failure": f"exec failed: {exc}"}
    return {"exit_code": proc.returncode, "stdout": proc.stdout,
            "stderr": proc.stderr, "failure": ""}


def skill_end_condition(name: str, fm: dict, *, run=None,
                        cwd: Optional[Path] = None,
                        timeout: int = SCOPED_COMMAND_TIMEOUT_SECONDS) -> Optional[dict]:
    """Execute one skill's `ends_when` predicate, or `None` if it declares none.

    `None` is returned ONLY when the `ends_when` key is absent, which is what keeps
    "no scoped skills here" from becoming a finding. A key that is present and unusable
    is a declaration that broke, and that is a row: `verdict: "unrunnable"` with the
    reason. The three malformed shapes named in #4965's clause 2 are all `unrunnable`
    and none of them can be `met`:

    * a scalar (or list) where `{command, expect}` is expected — the author's intent was
      a lifecycle and nothing can evaluate a sentence;
    * a missing or empty `command` — nothing was asked;
    * a missing, empty or non-string `expect` — an empty `expect` is the worst of the
      lot, because every string contains it, so it would report EVERY scoped skill as
      finished on the night it was authored.

    Verdicts, exactly one per declaring skill:

    * `met` — the expect string is in what the command printed on stdout;
    * `unmet` — the command ran and did not print it (the healthy state for a scoped
      job still in progress);
    * `unrunnable` — malformed predicate, or the command could not be run at all.

    `met` is decided on **stdout alone**. A non-zero exit does not change it and does
    not excuse it either: the exit code is published in the same row, so a `grep -c`
    that answers `0` while exiting 1 reads as met with its exit visible, and a crash
    that happens to print the magic word can be argued with from the row. Stderr is a
    diagnostic, not evidence — when the string is on stderr and not on stdout the row
    says so rather than quietly calling it met.

    `due_to_retire` is `met` AND `status: active`. A met skill already marked
    `draft`/`retired` is a job someone already closed, and naming it due to retire
    again would be noise in the one column a human reads.

    `run` and `cwd` are injectable so a node can name each verdict without spawning a
    shell; `test_production_defaults_really_execute_the_command` is the node pinning
    the wiring, in the same way `tests/test_skill_lint_capability.py` pins its
    resolver's.
    """
    do_run = run or run_scoped_command
    if "ends_when" not in fm:
        return None

    status = str(fm.get("status") or "").strip().lower()
    spec = fm.get("ends_when")
    base = {"name": name, "status": str(fm.get("status") or "(unset)")}

    def broken(reason: str) -> dict:
        return {**base, "verdict": "unrunnable", "command": None, "expect": None,
                "exit_code": None, "stdout": "", "stderr": "",
                "due_to_retire": False, "reasons": [reason]}

    if isinstance(spec, dict):
        if not spec:
            return broken("`ends_when:` is empty, so no end condition is stated")
        command = spec.get("command")
        expect = spec.get("expect")
    else:
        shape = "null" if spec is None else type(spec).__name__
        return broken(f"`ends_when` is a {shape}, not a `{{command, expect}}` mapping "
                      f"— a lifecycle written as prose is never evaluated")

    reasons: list[str] = []
    if not isinstance(command, str) or not command.strip():
        reasons.append("`command` is missing or empty, so nothing was asked")
    if not isinstance(expect, str) or not expect:
        reasons.append("`expect` is missing, empty or not a string; an empty "
                       "`expect` matches any output, so it can never be treated as met")
    if reasons:
        return {**base, "verdict": "unrunnable",
                "command": command if isinstance(command, str) else None,
                "expect": expect if isinstance(expect, str) else None,
                "exit_code": None, "stdout": "", "stderr": "",
                "due_to_retire": False, "reasons": reasons}

    outcome = do_run(command, cwd=cwd, timeout=timeout)
    stdout = outcome.get("stdout") or ""
    stderr = outcome.get("stderr") or ""
    exit_code = outcome.get("exit_code")
    if outcome.get("failure"):
        return {**base, "verdict": "unrunnable", "command": command, "expect": expect,
                "exit_code": exit_code, "stdout": stdout, "stderr": stderr,
                "due_to_retire": False, "reasons": [outcome["failure"]]}

    met = expect in stdout
    if not met and expect in stderr:
        reasons.append(f"`{expect}` appears on stderr but not on stdout, and the "
                       "verdict reads stdout only: move the check's own output there")
    if met and exit_code not in (0, None):
        reasons.append(f"the command exited {exit_code} — `met` is decided on stdout, "
                       "so the exit is published here rather than changing the verdict")
    return {**base, "verdict": "met" if met else "unmet",
            "command": command, "expect": expect, "exit_code": exit_code,
            "stdout": stdout, "stderr": stderr,
            "due_to_retire": bool(met and status == "active"), "reasons": reasons}


def scoped_summary(rows: Sequence[dict], scanned: int) -> dict:
    """The scoped-skill context: the denominator a 0 in the category row needs.

    The category counts findings (`due_to_retire` plus `unrunnable`), so its 0 is
    ambiguous on its own: it is the same number whether 0 of 211 skills declared a
    predicate or 12 declared one and every job is unfinished. `declared` is what tells
    those apart, and it is published per run rather than remembered — the #2451 rule
    that a measurement in this file is printed by the scan that made it or not at all.
    `unmet` is counted and never counted as a finding: a scoped job in progress is the
    state a scoped skill is for.
    """
    verdicts = Counter(r["verdict"] for r in rows)
    due = sum(1 for r in rows if r.get("due_to_retire"))
    return {
        "declared": len(rows),
        "scanned": scanned,
        "met": verdicts.get("met", 0),
        "unmet": verdicts.get("unmet", 0),
        "unrunnable": verdicts.get("unrunnable", 0),
        "due_to_retire": due,
        # What the category row's count is: a met-and-active skill (retire it) or a
        # predicate that cannot be evaluated (fix it). Nothing else is a finding.
        "findings": due + verdicts.get("unrunnable", 0),
    }


def scoped_findings(rows: Sequence[dict]) -> list[dict]:
    """The rows that make the category fire: due to retire, or unrunnable.

    Computed from the rows every time rather than stored beside them, so the count in
    the table and the rows in the section cannot disagree — the same reason
    `render_report` re-derives the per-rule injection counts.
    """
    return [r for r in rows
            if r.get("due_to_retire") or r.get("verdict") == "unrunnable"]


def _one_line(text: str, limit: int = SCOPED_OUTPUT_HEAD_CHARS) -> str:
    """Measured output as one table cell: whitespace flattened, pipes escaped.

    Pipe becomes `\\|` because every cell of this table sits in a markdown row, and a
    backtick becomes `'` because the cell is rendered inside backticks — an unescaped
    one closes the span and the rest of the line stops being code.
    """
    flat = " ⏎ ".join(s.strip() for s in text.splitlines() if s.strip())
    clipped = flat[:limit] + ("…" if len(flat) > limit else "")
    return clipped.replace("|", "\\|").replace("`", "'")


def _code_cell(value, limit: int) -> str:
    """One `command`/`expect` cell, with a non-string value marked as one.

    A malformed predicate often carries `expect: 0` or no key at all. Printing the
    Python repr of a non-string is the difference between "the author wrote the integer
    0" and "the author wrote the two-character string `0`", and the repair differs: one
    is a quoting mistake, the other is a predicate that will match every grep count.
    """
    if value is None:
        return "_(absent)_"
    if not isinstance(value, str):
        return f"`{value!r}` _(not a string)_"
    return f"`{_one_line(value, limit)}`"


def _output_cell(row: dict) -> str:
    """The `measured output` cell, and the two states where there is none.

    An unrun command has no output at all, and an `unmet` run that printed nothing to
    stdout but complained on stderr gets its stderr quoted here rather than an empty
    cell, because "it printed nothing" and "it printed an error" are the two readings a
    retire decision turns on.
    """
    if row.get("exit_code") is None and not (row.get("stdout") or row.get("stderr")):
        return "not run — the predicate never reached a shell"
    stdout = row.get("stdout") or ""
    if stdout.strip():
        return _one_line(stdout)
    stderr = row.get("stderr") or ""
    if stderr.strip():
        return "stdout empty; stderr: " + _one_line(stderr)
    return "(no output)"


def render_scoped(result: dict) -> list[str]:
    """The SCOPED_SKILL section: one line per declaring skill, always rendered.

    Rendered unconditionally, like the capability section and the per-rule injection
    rows, because the corpus declares no `ends_when` today: a section that appeared only
    on a finding would make "nothing is due to retire" and "the check never had anything
    to read" the same page.
    """
    rows = result.get("scoped_skill") or []
    ctx = result.get("scoped_skill_context") or scoped_summary(rows, result.get("total", 0))
    lines: list[str] = []
    lines.append(f"### {SCOPED_CATEGORY} (`ends_when` end conditions)")
    lines.append("")
    lines.append(f"Declared: **{ctx.get('declared', 0)}** of {ctx.get('scanned', 0)} "
                 f"scanned · met: **{ctx.get('met', 0)}** · "
                 f"unmet: **{ctx.get('unmet', 0)}** · "
                 f"unrunnable: **{ctx.get('unrunnable', 0)}** · "
                 f"due to retire: **{ctx.get('due_to_retire', 0)}**.")
    lines.append("")
    lines.append(f"A scoped skill's front matter states `ends_when: {{command, expect}}`;"
                 " each one is executed here (timeout "
                 f"{SCOPED_COMMAND_TIMEOUT_SECONDS}s, cwd `{SCOPED_COMMAND_CWD}`) and "
                 "verdicts are decided on **stdout**: `met` when the output contains "
                 "`expect`, `unmet` when it does not, `unrunnable` when the predicate is "
                 "malformed (a scalar, or a missing/empty `command`, or a missing/empty "
                 "`expect`) or the command could not run. A met condition on a "
                 "`status: active` skill is **due to retire** — an empty `expect` is "
                 "`unrunnable` rather than met, because every string contains it.")
    lines.append("")
    if not rows:
        lines.append("Nothing in the scanned library declares an `ends_when`, so every "
                     "count above is 0 because there was no predicate to run. Read that "
                     "as 'no scoped skill is due', never as 'every scoped job is "
                     "finished' — the check cannot see a job whose end state was never "
                     "written down.")
        lines.append("")
        return lines
    lines.append("This is **report-only**: no status is written, no skill file is "
                 "touched, and nothing here retires anything. Archiving one is a "
                 "human edit in one revertable commit naming the output below.")
    lines.append("")
    lines.append("| skill | status | verdict | command | expect | exit | measured output |")
    lines.append("|---|---|---|---|---|---|---|")
    for row in sorted(rows, key=lambda r: r["name"]):
        verdict = row["verdict"]
        if row.get("due_to_retire"):
            verdict = "met — **DUE TO RETIRE** (`ends_when` now passes)"
        elif verdict == "met":
            verdict = "met (status is not `active`, so not named as due to retire)"
        elif verdict == "unrunnable":
            verdict = "unrunnable — " + "; ".join(row["reasons"])
        exit_cell = ("—" if row.get("exit_code") is None
                     else f"`{row['exit_code']}`")
        lines.append(f"| `{row['name']}` | {row['status']} | {verdict} | "
                     f"{_code_cell(row.get('command'), 80)} | "
                     f"{_code_cell(row.get('expect'), 60)} | "
                     f"{exit_cell} | {_output_cell(row)} |")
    lines.append("")
    return lines



# ── #5036: incident references in a served skill body (advisory) ────────────
#
# A skill is a procedure the model executes; an issue number or an incident date
# inside it is history the model pays prefill for on every load and cannot act on.
# The writer contract the nightly skill writers now carry (procedure first, a
# pitfall as a rule plus one clause of why, no issue numbers or dates, depth in
# `references/<topic>.md`) is adapted from hermes-agent agent/background_review.py
# (MIT); this count is how its effect is measured. Counted on the served SKILL.md
# only — a sibling is reference text, which is where the contract sends history.
# A measurement beside the table like SIZE: no category row, no finding, no
# verdict, and nothing here edits a skill.

INCIDENT_REF_CATEGORY = "INCIDENT_REF"

#: `#1234`-shaped issue references, 3-5 digits. Not an HTML entity (`&#8212;`),
#: not a URL fragment (`/#123`), not a longer run of digits or a hex colour.
_ISSUE_REF_RE = re.compile(r"(?<![\w&/#])#\d{3,5}(?![\w])")

#: ISO calendar dates (`2026-09-14`, also as the head of a timestamp). A date in a
#: filename template is not one: those are spelled `YYYY-MM-DD` and do not match.
_ISO_DATE_RE = re.compile(r"(?<![\w-])20\d\d-[01]\d-[0-3]\d(?!\d)")

#: How many skills the census names, largest first.
INCIDENT_REF_TOP = 10


def incident_refs(text: str) -> dict:
    """Issue references and ISO dates in one text, and their sum."""
    issues = len(_ISSUE_REF_RE.findall(text))
    dates = len(_ISO_DATE_RE.findall(text))
    return {"issues": issues, "dates": dates, "total": issues + dates}


def incident_ref_census(records: Sequence) -> dict:
    """Per-skill INCIDENT_REF counts over the served SKILL.md bodies, plus totals.

    `records` is `iter_active_skills`' shape (`.name`, `.skill_file`). An unreadable
    file is skipped and counted in `unreadable`, never read as zero references.
    """
    rows: list[dict] = []
    unreadable = 0
    for rec in records:
        try:
            content = Path(rec.skill_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            unreadable += 1
            continue
        _fm, body, _err = parse_frontmatter(content)
        # The body: front matter carries `updated:`/`written_by.date` stamps, which
        # are metadata the loader reads, not prose the model is asked to follow.
        refs = incident_refs(body or "")
        rows.append({"name": rec.name, "path": str(rec.skill_file),
                     "file_chars": len(content), "body_chars": len((body or "").strip("\n")),
                     **refs})
    by_refs = sorted(rows, key=lambda r: (-r["total"], r["name"]))
    by_size = sorted(rows, key=lambda r: (-r["file_chars"], r["name"]))
    return {
        "skills": len(rows),
        "unreadable": unreadable,
        "with_refs": sum(1 for r in rows if r["total"]),
        "issues": sum(r["issues"] for r in rows),
        "dates": sum(r["dates"] for r in rows),
        "total": sum(r["total"] for r in rows),
        "file_chars": sum(r["file_chars"] for r in rows),
        "top_by_refs": by_refs[:INCIDENT_REF_TOP],
        "largest": by_size[:INCIDENT_REF_TOP],
        "rows": rows,
    }


def render_incident_refs(result: dict) -> list[str]:
    """The INCIDENT_REF section: totals, the most-referenced and the largest skills."""
    census = result.get("incident_ref")
    if not census:
        return []
    lines = [f"### {INCIDENT_REF_CATEGORY} — issue numbers and dates in served skill bodies",
             "",
             f"Issue references: **{census['issues']:,}** · ISO dates: "
             f"**{census['dates']:,}** · total **{census['total']:,}** in "
             f"{census['with_refs']} of {census['skills']} served `SKILL.md` files "
             f"({census['file_chars']:,} chars in all).",
             "",
             "Advisory, never a finding: the writer contract says a skill states the "
             "procedure and the rule, and history (issue numbers, incident dates) goes "
             "in `references/<topic>.md` or nowhere. This count is how that contract is "
             "measured; nothing here edits a skill.",
             "",
             "| skill | file chars | issue refs | dates |",
             "|---|---|---|---|"]
    for r in census["largest"]:
        lines.append(f"| `{r['name']}` | {r['file_chars']:,} | {r['issues']} | {r['dates']} |")
    lines.append("")
    lines.append("Most-referenced:")
    lines.append("")
    lines.append("| skill | total | issue refs | dates |")
    lines.append("|---|---|---|---|")
    for r in census["top_by_refs"]:
        lines.append(f"| `{r['name']}` | {r['total']} | {r['issues']} | {r['dates']} |")
    lines.append("")
    return lines



# ── #5037: staleness by use, not by file age (report-only) ──────────────────
#
# `check_stale` reads mtime and returns early on `status: active`, so STALE has
# reported 0 on every run. What the library can measure is use: the telemetry
# store records every offer, every landed load (`prefetch.skill_match` with
# `landed: true`, and `skill.embedded` for the routes that splice a body in) and
# every `skills_read` pull. This bucket names the skills with no load and no read
# inside `USE_STALE_DAYS`, minus two kinds of absence of evidence: a skill younger
# than `USE_STALE_GRACE_DAYS` (dated by its first commit in the skills repo) has
# not had the chance to be used, and a skill an autonomy task names is used when
# that task fires, however rarely. Shape adapted from hermes-agent agent/curator.py
# (MIT), which ages by last activity with a creation-date grace and pins
# cron-referenced skills. Report-only: nothing here archives, moves or edits a
# skill, and the bucket is a measurement beside the table, never a category row.

#: No load or read for this many days makes a skill use-stale. The telemetry
#: reader's own default window, so the report and the counts share one span.
USE_STALE_DAYS = 30

#: A skill first committed within this many days is in grace, not stale.
USE_STALE_GRACE_DAYS = 30

#: How far the second pass reads to measure what the store actually reaches. Not a
#: tuning knob and not a window: `skill_last_activity` counts a row's time only when
#: `since` holds it (app/skill_telemetry.py:413), and skips a file whose mtime
#: predates the window outright, so the measuring pass can never report a depth past
#: `USE_STALE_DAYS` however deep the store is (#5091 published 29.9 against 79.3
#: measured). Any horizon at or past the store's age gives the same number; 400 days
#: covers the retained corpus (4.6 GB / 31,920 files at filing, oldest skill row
#: 2026-09-22) for ~8.5 s of a nightly sweep. A result landing ON the horizon is a
#: floor, and the section names which number is which.
USE_STALE_HISTORY_PROBE_DAYS = 400

USE_STALE_CATEGORY = "USE_STALE"


def autonomy_referenced_skills(names: Sequence[str],
                               autonomy_dir: Optional[Path] = None) -> dict[str, list[str]]:
    """Skill name -> the autonomy task files that name it.

    A task names a skill through `skill_name:` or anywhere in its text as a whole
    token (a skill name is a kebab-case slug, so `-` counts as part of the token).
    Over-pinning is the safe error: a pinned skill is reported as pinned, never
    as stale. Only task files (`<id>-<slug>.md`) are read: the directory also
    holds reports, and this module's own report names every skill.
    """
    root = Path(autonomy_dir) if autonomy_dir is not None else vault_root() / "autonomy"
    texts: list[tuple[str, str]] = []
    try:
        files = sorted(f for f in root.glob("*.md") if re.match(r"\d+[-_]", f.name))
    except OSError:
        files = []
    for f in files:
        try:
            texts.append((f.name, f.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    out: dict[str, list[str]] = {}
    for name in names:
        pat = re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])")
        hits = [fname for fname, text in texts if pat.search(text)]
        if hits:
            out[name] = hits
    return out


def skill_first_commit_dates(skill_files: Sequence[Path]) -> dict[str, dt.datetime]:
    """str(skill_file) -> the author date of the commit that first added it.

    One `git log --diff-filter=A` per skills root, not one per skill. A file the
    log does not show (no repo, untracked, renamed in) is absent from the map, and
    the caller treats an unknown creation date as grace, not as old.
    """
    by_root: dict[Path, list[Path]] = {}
    for f in skill_files:
        f = Path(f)
        by_root.setdefault(f.parent.parent, []).append(f)
    out: dict[str, dt.datetime] = {}
    for root, files in by_root.items():
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "log", "--diff-filter=A", "--relative",
                 "--format=@%aI", "--name-only", "--", "."],
                capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0:
            continue
        added: dict[str, dt.datetime] = {}
        stamp: dt.datetime | None = None
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("@"):
                try:
                    stamp = dt.datetime.fromisoformat(line[1:])
                except ValueError:
                    stamp = None
                continue
            if stamp is not None:
                # Newest first, so the last stamp seen for a path is its first add.
                added[line] = stamp
        for f in files:
            rel = f"{f.parent.name}/{f.name}"
            if rel in added:
                out[str(f)] = added[rel]
    return out


def _days_before_now(iso: Optional[str], now: dt.datetime) -> float | None:
    """Days from an ISO stamp to `now`, or None when there is no stamp to measure.

    None and not 0.0: a missing stamp means the pass saw no row at all, and 0.0 would
    read as "the store reaches back to today", which is the opposite claim.
    """
    if not iso:
        return None
    try:
        return (now - dt.datetime.fromisoformat(iso)).total_seconds() / 86400
    except ValueError:
        return None


def use_stale_bucket(names_files: Sequence[tuple[str, str]], activity: dict, *,
                     created: dict, pinned: dict, now: dt.datetime,
                     days: int = USE_STALE_DAYS,
                     grace_days: int = USE_STALE_GRACE_DAYS,
                     history: Optional[dict] = None) -> dict:
    """Classify every skill as used / pinned / grace / stale, from measured inputs.

    `names_files` is `[(name, skill_file)]`; `activity` is
    `app.skill_telemetry.skill_last_activity`'s return over the measurement window;
    `history` is the same call over `USE_STALE_HISTORY_PROBE_DAYS` and travels only as
    a published second number; `created` maps skill_file to its first-commit datetime;
    `pinned` maps name to the autonomy files naming it. The order of the tests is the
    order of the evidence: used beats pinned beats grace. When the telemetry window
    measured nothing, or reaches back less than `days`, no skill can be called stale
    and every unused one is `unmeasured`.

    An unused skill that CAN be called stale splits by whether the window holds a row
    for it at all, because the two rest on different evidence (#5091: the first
    published bucket printed one number, 106, over both). `stale_offered` means the
    skill was ranked into a turn and its body never rendered; `stale_no_row` means the
    store holds nothing that could read as an offer. For a skill with no use the only
    window row it can have is an offer, so a non-empty `seen` is the test. The second
    population is a BOUND, not a proof: `app/prefetch.py` emits an offer row only for
    the top `SKILL_REPORT_TOP_K = 8` skills, so no row cannot be told apart from
    ranked-9th-every-turn, and 46 of the 2026-12-11 run's 106 were no-row.

    `measurable` is decided on the WINDOW and stays there. `a5fd6e437` (2026-10-05)
    added it so a shallow store could not certify a stale verdict over a span it does
    not reach; deciding it from `history` instead would weaken that gate — one row 79
    days ago and a 20-day hole in the middle gives the deeper number and would let the
    store certify itself. So `history` is published beside `measurable`, never used by
    it, and the clamped field keeps a name that says so.
    """
    skills = (activity or {}).get("skills") or {}
    first = (activity or {}).get("first_event")
    oldest_counted = _days_before_now(first, now)
    measurable = (not (activity or {}).get("no_telemetry", True)
                  and oldest_counted is not None and oldest_counted >= days - 1)
    hist_first = (history or {}).get("first_event")
    history_days = _days_before_now(hist_first, now)
    rows: dict[str, list[dict]] = {"used": [], "pinned": [], "grace": [],
                                   "stale_offered": [], "stale_no_row": [],
                                   "unmeasured": []}
    for name, skill_file in names_files:
        seen = skills.get(name) or {}
        uses = [v for v in (seen.get("last_loaded"), seen.get("last_read")) if v]
        row = {"name": name, "path": str(skill_file),
               "last_use": max(uses) if uses else None,
               "last_offer": seen.get("last_offer")}
        born = created.get(str(skill_file))
        row["created"] = born.isoformat(timespec="seconds") if born else None
        if uses:
            rows["used"].append(row)
        elif name in pinned:
            row["pinned_by"] = pinned[name]
            rows["pinned"].append(row)
        elif born is None or (now - born).days < grace_days:
            rows["grace"].append(row)
        elif not measurable:
            rows["unmeasured"].append(row)
        elif seen:
            rows["stale_offered"].append(row)
        else:
            rows["stale_no_row"].append(row)
    return {
        "threshold_days": days,
        "grace_days": grace_days,
        "measurable": measurable,
        "window_since": (activity or {}).get("since"),
        "first_event": first,
        # The window's own reach, which is what `measurable` needs and is bounded by
        # `days` by construction. Renamed from `depth_days`, which read as the store's
        # depth and was the window's clamp instead (#5091).
        "oldest_counted_in_window_days": (round(oldest_counted, 1)
                                          if oldest_counted is not None else None),
        # A separately-labelled second number, from the probe pass: how far back the
        # rows of either kind really go. None when no probe was taken, never 0.
        "history_days": round(history_days, 1) if history_days is not None else None,
        "history_first_event": hist_first,
        "history_probe_days": (history or {}).get("window_days"),
        "history_rows": (history or {}).get("events"),
        "window_rows": (activity or {}).get("events"),
        "counts": {k: len(v) for k, v in rows.items()},
        **{k: sorted(v, key=lambda r: r["name"]) for k, v in rows.items() if k != "used"},
    }


def collect_use_staleness(records: Sequence, *, events_root=None,
                          autonomy_dir: Optional[Path] = None,
                          now: Optional[dt.datetime] = None) -> dict:
    """The USE_STALE bucket over `records` (`iter_active_skills`' shape).

    Errors are returned in the dict, never raised: this is an advisory sweep and an
    empty bucket must not be mistaken for a library in which every skill is used.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    names_files = [(r.name, str(r.skill_file)) for r in records]
    try:
        if str(Path(__file__).resolve().parent.parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from app.skill_telemetry import skill_last_activity
        if events_root is None:
            from app.paths import EVENT_LOGS_DIR as events_root
        activity = skill_last_activity(events_root, USE_STALE_DAYS)
        # A second pass over the same files for the one number the windowed pass
        # cannot produce, because it skips files whose mtime predates its own window.
        # Its failure is not the window's: an unreadable probe publishes no reach
        # rather than erroring the bucket, which would silently drop the section.
        try:
            history: Optional[dict] = skill_last_activity(
                events_root, USE_STALE_HISTORY_PROBE_DAYS)
        except Exception:                          # noqa: BLE001 — advisory only
            history = None
    except Exception as exc:                       # noqa: BLE001 — see docstring
        return {"error": f"telemetry read failed: {type(exc).__name__}: {exc}",
                "measurable": False, "counts": {}}
    created = skill_first_commit_dates([Path(f) for _, f in names_files])
    pinned = autonomy_referenced_skills([n for n, _ in names_files], autonomy_dir)
    return use_stale_bucket(names_files, activity, created=created, pinned=pinned,
                            now=now, history=history)


def render_use_stale(result: dict) -> list[str]:
    """The USE_STALE section: counts, then the stale skills with what was measured."""
    bucket = result.get("use_stale")
    if not bucket:
        return []
    lines = [f"### {USE_STALE_CATEGORY} — no load or read in {USE_STALE_DAYS} days", ""]
    if bucket.get("error"):
        lines += [f"Not measured: {bucket['error']}.", ""]
        return lines
    c = bucket.get("counts") or {}
    offered, no_row = c.get("stale_offered", 0), c.get("stale_no_row", 0)
    lines.append(f"Stale by use: **{offered + no_row}** · offered-in-window: {offered} · "
                 f"no row in window: {no_row} · used: {c.get('used', 0)} · pinned by an "
                 f"autonomy task: {c.get('pinned', 0)} · in grace "
                 f"(first committed < {bucket['grace_days']} d ago, or undated): "
                 f"{c.get('grace', 0)} · unmeasured: {c.get('unmeasured', 0)}.")
    lines.append("")
    if bucket.get("history_days") is None:
        reach = "the store's real reach was not probed this run"
    else:
        rows_note = ""
        if (bucket.get("history_rows") is not None
                and bucket.get("window_rows") is not None):
            rows_note = (f", {bucket['history_rows']} rows against the window's "
                         f"{bucket['window_rows']}")
        reach = (f"a {bucket['history_probe_days']}-day probe over the same files "
                 f"reaches {bucket['history_days']} d (oldest row "
                 f"{bucket['history_first_event']}{rows_note})")
    lines.append(f"A use is a landed load (prefetch, autonomy task, worker prompt) or a "
                 f"`skills_read` call; an offer alone is ranking, not use. The "
                 f"measurement window holds its oldest counted row "
                 f"{bucket.get('oldest_counted_in_window_days')} d back (row "
                 f"{bucket.get('first_event')}); {reach}. Only the window decides a "
                 f"stale verdict, and it needs `days - 1` of reach to do so, so a use "
                 f"inside the window's first day is not counted: an unobserved strip up "
                 f"to 1 day wide at its left edge. `no row in window` is a BOUND, not a "
                 f"proof of absence — an offer row is written only for the top "
                 f"`SKILL_REPORT_TOP_K = 8` skills the scorer ranked, so it cannot "
                 f"separate a skill nobody offered from one ranked 9th every turn. "
                 f"**Report-only**: nothing is archived "
                 "or moved.")
    if not bucket.get("measurable"):
        lines.append("")
        lines.append(f"The window reaches back less than {bucket['threshold_days']} days "
                     "or measured nothing, so no skill is called stale.")
    stale = sorted((bucket.get("stale_offered") or []) + (bucket.get("stale_no_row") or []),
                   key=lambda r: r["name"])
    if stale:
        lines.append("")
        lines.append("| skill | first committed | last offer "
                     "(`none in window` = no row at all) |")
        lines.append("|---|---|---|")
        for r in stale:
            offer = r.get("last_offer")
            lines.append(f"| `{r['name']}` | {(r.get('created') or '—')[:10]} | "
                         f"{offer[:10] if offer else 'none in window'} |")
    lines.append("")
    return lines


def rendered_membership_delta(shown_names, previous_report) -> dict:
    """How the rendered-set membership moved since the report this run overwrites.

    Exists because the count is not the measurement. Which skills the renderer grants a
    description line is `_skills_index_lines`' greedy fill of one whole-index character
    budget in daily-rank order, so the membership moves when the library grows AND when
    the daily telemetry table reorders — neither of which is a description edit. The
    live 2026-12-14 → 12-18 gap is the case this answers: count 21 → 25, twelve rows
    changed hands, `index_described` unchanged at 69, and zero commits to any of the
    twelve `skills/<name>/SKILL.md`. Only the two sets side by side separate that from a
    corpus edit, and only this function can build the pair: it is the sole place that
    holds this run's set and the previous run's artifact at the same time.

    Three states, deliberately not reducible to an empty diff, because "the membership
    did not move" and "there was nothing to compare against" are different answers and
    a reader who cannot tell them will read the first into the second:

    * a readable predecessor carrying a set — ``{"baseline": "previous-run", ...}```
      with ``added`` / ``removed`` / ``unchanged`` and the predecessor's ``generated_at``
      so the pairing is auditable;
    * an empty ``added`` and ``removed`` — only ever produced by the branch above, so it
      can only mean no churn;
    * no readable predecessor at all — ``{"baseline": "no-baseline", "reason": ...}``
      naming WHICH state (absent, unreadable, or a report from before the set was
      published), and no ``added``/``removed`` key for a caller to mistake for no churn.

    Reads the JSON artifact, never git: the last commit touching the report is not the
    last run that wrote it.
    """
    now = sorted(str(n) for n in (shown_names or ()))
    path = Path(previous_report) if previous_report is not None else None
    if path is None or not path.is_file():
        return {"baseline": "no-baseline",
                "reason": "no report was published at this path before"}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"baseline": "no-baseline",
                "reason": "the previous report was unreadable as JSON"}
    context = raw.get("buried_trigger_context") if isinstance(raw, dict) else None
    previous = (context.get("index_described_names")
                if isinstance(context, dict) else None)
    if not isinstance(previous, list):
        return {"baseline": "no-baseline",
                "reason": "the previous report predates the published membership set"}
    before = {str(n) for n in previous}
    return {
        "baseline": "previous-run",
        # The predecessor's own stamp, so a reader can tell which two runs were paired.
        "baseline_generated_at": (raw.get("generated_at") if isinstance(raw, dict)
                                  else None),
        "previous_index_described": len(before),
        "added": [n for n in now if n not in before],
        "removed": sorted(before - {n for n in now}),
        "unchanged": len(before & {n for n in now}),
    }


if __name__ == "__main__":
    sys.exit(main())
