"""Every `.md` beside a `SKILL.md` is reachable from it, and one skill proves why that
matters (#4307).

A skill is a folder: `agent_mcp/skills.py` loads `SKILL.md` alone, so a sibling exists in a
prompt only if the body points at it. #624 established the spill ("your skill is really a
folder") and `tests/test_skill_spill_624.py` polices the five sampled skills; this module is
the same invariant across the whole live library, which is what a run that mints a new
sibling per cycle needs — `kg-mention-classifier` writes `run-log-<date>.md` every cycle, and
the day its hand-maintained list stops covering the newest file, that run-log is invisible to
the next run and to every reader, with nothing red anywhere.

What counts as reachable, in the order checked:

* the sibling's **stem** (its name without `.md`) appears in the body — the basename itself
  qualifies, and so does the other spelling in use today: `skills/queue-health-check/SKILL.md`
  lists `step1-fleet-line, step2-run-records, … (each `.md`)`, seven stems on one line with
  the suffix stated once;
* a **stated range** covers it: two backticked `.md` names sharing a stem and separated by an
  ellipsis or a dash (`run-log-2026-10-27.md` … `run-log-2026-11-09.md`), the sibling's stem
  sitting between the two endpoints at the first position where they differ. This is how a
  dated run log is made reachable without editing the body every cycle — the literal-naming
  rule alone would either fail the fleet or force a `SKILL.md` commit per run. An endpoint may
  carry a same-day repeat marker (`run-log-2026-11-24b.md` is the second cycle written on
  11-24): the bracket is then taken over the stems the two endpoints have once that marker is
  read off, because that is the comparison the line's reader makes.

Anchored and not a substring soup: both endpoints must be backticked, the two endpoints and
the sibling must all be the same length once any endpoint's repeat marker is read off, and
share the sibling's stem, so a range cannot cover a name it was not written over.

The corpus leg reads the live vault and stays unmarked, the ruling
`tests/test_yaml_fix_skill_claims.py`'s module docstring records: the gate runs
`-m "not live_vault and not fault_injection"`, so a `live_vault` marker here would deselect
the one node that tells a fold round its sibling is unreachable. The synthetic leg carries
the failure half, so the invariant can be seen to fail without editing a live skill —
including the two directions a naive matcher gets wrong: an unnamed sibling, and a dated log
that falls OUTSIDE the range its body states.

Three of these nodes are also #4307's own contract pins, one per clause they name in their
docstring: `test_the_fleet_leg_reports_the_sibling_a_run_would_lose` (clause 4 — the fleet
guard's own walk, run over a tree where the invariant is false, so its green on the live
library is known to be a result and not an absence), `test_the_fold_left_every_spilled_section_heading_in_skill_md`
(clause 2 — the fold's headings graded against `SKILL.md`, never against the spliced union,
which tail-appends a stranded section whole and so could not report being stranded), and
`test_the_twelve_thousand_ceiling_and_the_uncapped_splice_are_both_intact` (clause 5 — the
12,000 ceiling in both its modules and the uncapped #624 dispatch route, none of which this
fold was authorized to change).
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The ruler, not a copy of it: #4880's non-probe ceiling is counted in the same characters
# `scripts.skill_lint` scores a body with, so a fold and this node cannot disagree about what a
# character is. Imported after the path insert above — ROOT is what makes it importable at all.
from scripts.skill_lint import parse_frontmatter  # noqa: E402

# Never app.paths.VAULT_ROOT: that re-anchors to a round's worktree, and the skills tree
# lives in the account's vault, which no round has.
VAULT = Path.home() / "obsidian"
SKILLS_DIR = VAULT / "skills"
PIPELINE_SLUG = "autonomy-data-pipeline"

#: `_skill_desc_and_body`'s target for the folded `skills/autonomy-data-pipeline/SKILL.md`,
#: and the number a ~1,500-char probe edit has to fit under:
#: `scripts/automod/vault_round.SKILL_BODY_CHAR_CAP` is 12_000 and its row fires on
#: `new_body > CAP and new_body > old_body`, so a body at 11,000 would still be refused the
#: moment someone added 1,500 chars to it. 10,500 is what leaves the probe room.
PIPELINE_BODY_TARGET = 10_500
PROBE_CHARS = 1_500

#: Two denominators, so an empty or narrowed walk can never read as a clean library.
#: Measured 2026-11-21 over `skills/*/` (dot-dirs excluded, which is `.archived`'s 142
#: archived `SKILL.md` files out of scope: an archived skill is never dispatched into a
#: prompt, so nothing a run of it writes needs to be reachable): 75 sibling `.md` files
#: across 20 skills.
MIN_SIBLINGS = 60
MIN_SKILLS_WITH_SIBLINGS = 15

#: The stems the fold moved out of `autonomy-data-pipeline/SKILL.md` on 2026-11-22 UTC. Each has
#: to stay reachable by name, which is what makes the fold's index the thing under test
#: rather than the sibling count.
PIPELINE_SPILL_STEMS = (
    "step0-kg-health-snapshot",
    "step1-fact-extraction",
    "step2-index-rebuild",
    "step2-5-denominators",
    "step3-kg-health-readback",
    "step4-run-log",
    "step4-guardrails",
    "step5-vault-tasks",
    "post-flight",
)

#: Siblings the rule does not apply to, and the reason, in full.
#:
#: `README.md` and `DESCRIPTION.md` are the companion documents that skill importer leaves
#: beside an imported skill: `skills/ascii-video/` and `skills/ocr-and-documents/` arrived from
#: `NousResearch/hermes-agent` with theirs already in the directory. No run of either skill
#: writes them, and `agent_mcp/skills.py` loads `SKILL.md` alone, so there is no section in
#: them for a run or a reader to reach. The class is what the rule is about, so the exemption
#: covers both names rather than the one the ceiling refuses.
#:
#: Naming them is refused by the ceiling this round must not touch. `skills/ascii-video/SKILL.md`
#: measures 12,266 body chars against `vault_round.SKILL_BODY_CHAR_CAP = 12_000`, and
#: `skill_contract_findings` refuses a landing that grows an over-cap body — measured directly:
#: `automod_vault_land` on 2026-11-22 answered `skill body size: the body is 12,266 chars, past
#: 12,000, and this landing grows it` and reverted the whole commit. The only way to name
#: `README.md` is to fold that skill, which #4307 does not authorize.
#:
#: The exemption is pinned to these two basenames, counted on the live library by
#: `test_the_provenance_exemption_stays_two_vendored_files`, and can never cover a dated run
#: log or a fold sibling — the node asserts that.
UPSTREAM_PROVENANCE = ("README.md", "DESCRIPTION.md")

_STEM_SUFFIX = ".md"
#: An ellipsis or a dash between two backticked names. `-{1,2}` so a hyphenated stem inside
#: one pair of backticks (`run-log-2026-11-11.md`) is never read as a range separator.
_RANGE = re.compile(r"`([^`\n]*?\.md)`\s*(?:…|\.\.\.|–|—|–|-{1,2}|\bto\b)\s*`([^`\n]*?\.md)`")

#: A same-day repeat of a dated sibling is spelled with a letter suffix on the later file:
#: `run-log-2026-11-24b.md` is the second cycle written on 11-24. The marker makes a pair of
#: backticked endpoints UNEQUAL in length, and the length test used to answer that by ignoring
#: the pair whole — so when the 11-24b cycle did what its own skill file tells every cycle to
#: do and pointed the range at the newest file, `run-log-2026-11-11.md` …
#: `run-log-2026-11-24b.md` in `skills/kg-mention-classifier/SKILL.md` covered nothing, nine
#: dated run logs (11-15 through 11-22, plus 11-24) fell out of a range the body still claimed,
#: and both corpus nodes went red with no line of the report naming the marker as the cause
#: (#4550, from vault commit `62d186ffb`, 2026-11-24 11:21 -0800). A reader sees one range
#: either way, so the marker is read off the endpoint before the bracket is taken. The base has
#: to end in a digit, which is what keeps this a repeat marker on a dated name and not a
#: licence to ignore any length mismatch: `run-log-2026-11-24xyz` matches nothing here.
_REPEAT_MARKER = re.compile(r"^(?P<base>.*[0-9])(?P<marker>[a-z]{1,2})$")

#: The shape a cycle's own output has, used to prove the provenance exemption below can never
#: cover a file a run writes.
_DATED = re.compile(r"run-log-\d{4}-\d{2}-\d{2}")
_H2 = re.compile(r"^## ", re.MULTILINE)


def _bracket_stem(endpoint_stem: str) -> str:
    """An endpoint's stem with a same-day repeat marker read off it — see `_REPEAT_MARKER`.

    Returns the stem unchanged when it is not a dated name with a 1-2 letter tail. The marker
    arm is a narrowing of the length test, not an opening, and two nodes hold it there:
    `test_a_range_whose_length_difference_no_marker_explains_is_still_ignored` for the shapes
    that are not a marker, and `test_the_repeat_marker_arm_reads_at_most_one_live_range`, which
    counts the live ranges this arm decides and measured exactly one as shipped — `kg-mention-
    classifier`'s `run-log-2026-11-11.md` … `run-log-2026-11-24b.md`.
    """
    marked = _REPEAT_MARKER.match(endpoint_stem)
    return marked["base"] if marked else endpoint_stem


def _covered_by_range(main: str, stem: str) -> str | None:
    """The range line whose endpoints bracket `stem`, or None.

    Endpoints must be the same length as each other and as the sibling — once any endpoint's
    same-day repeat marker is read off, which is the only thing `_bracket_stem` changes — and
    must share the stem's prefix up to the first position where they differ, so
    `run-log-2026-10-27.md … run-log-2026-11-09.md` brackets `run-log-2026-11-03` and brackets
    nothing else: a comparison is only taken over the suffix after the endpoints' common
    prefix, which is the only part of a range a reader understood as a range. A sibling that
    carries a marker of its own is not the shape the range was written over and is reachable
    only if the body names it — which naming an endpoint does anyway, so the marked file the
    range points at is never the one left behind.
    """
    for line in main.splitlines():
        for low, high in _RANGE.findall(line):
            low_stem = _bracket_stem(low[: -len(_STEM_SUFFIX)])
            high_stem = _bracket_stem(high[: -len(_STEM_SUFFIX)])
            if len(low_stem) != len(high_stem) or len(stem) != len(low_stem):
                continue
            shared = 0
            while (shared < len(low_stem)
                   and low_stem[shared] == high_stem[shared]):
                shared += 1
            if low_stem[:shared] != stem[:shared]:
                continue
            if low_stem[shared:] <= stem[shared:] <= high_stem[shared:]:
                return line.strip()
    return None


def unreachable_reason(main: str, sibling: str) -> str | None:
    """Why `sibling` is not reachable from `main`, or None when it is.

    Returned as a sentence rather than a bool because the corpus assertion's job is to tell a
    round which line to write, not just that one is missing.
    """
    if sibling in UPSTREAM_PROVENANCE:
        return None                 # vendored import artifact — see the comment on the tuple
    stem = sibling[: -len(_STEM_SUFFIX)] if sibling.endswith(_STEM_SUFFIX) else sibling
    if _names_stem(main, stem):
        return None
    if _covered_by_range(main, stem):
        return None
    return (f"no line of SKILL.md names `{sibling}` (or its stem `{stem}`) and no stated "
            f"range covers it")


def _names_stem(main: str, stem: str) -> bool:
    """Does some line name this stem AS A NAME, rather than containing its letters?

    The arm was `stem in main` — the substring soup this module's docstring warns about: a
    short sibling (`run.md`, `notes.md`) reads as reachable from any prose holding those
    letters, `run` inside "the run completes" and `notes` inside "release notes below", and
    the guard's job is to report an unreachable sibling. A name is a token, so the stem must
    be delimited by something that is neither a word character nor a hyphen:
    `run-log-2026-11-16.md`, a backticked `step2-5-denominators`, "watermark-write-history:"
    all name it; "running" does not. The range arm is unchanged, which keeps the advisory's
    finding true as written: it was the range arm alone that the "not a substring soup" claim
    was made of, and now the stem arm is too.
    """
    return re.search(rf"(?<![\w-]){re.escape(stem)}(?![\w-])", main) is not None


def folders_with_siblings(skills: Path) -> list[tuple[Path, list[str]]]:
    """`(folder, sibling names)` for every live skill that has siblings.

    Top-level directories only, and dot-directories are skipped: `skills/.archived/` holds
    142 archived `SKILL.md` files whose siblings nothing dispatches.
    """
    out: list[tuple[Path, list[str]]] = []
    for folder in sorted(p for p in skills.iterdir()
                         if p.is_dir() and not p.name.startswith(".")):
        if not (folder / "SKILL.md").is_file():
            continue
        siblings = sorted(p.name for p in folder.glob("*.md")
                          if p.name != "SKILL.md")
        if siblings:
            out.append((folder, siblings))
    return out


# ── the synthetic leg: the rule has to be able to fail ─────────────────────────


def _folder(root: Path, slug: str, body: str, *siblings: str) -> Path:
    folder = root / slug
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(body, encoding="utf-8")
    for name in siblings:
        (folder / name).write_text(f"# {name}\n\ndetail that a run reads.\n",
                                   encoding="utf-8")
    return folder


def test_a_sibling_the_body_never_points_at_is_reported(tmp_path):
    """The rule can fail. A folder whose body says nothing about its one sibling is exactly
    the state #4307 was filed about, and a matcher that only ever returns None would let it
    through green."""
    folder = _folder(tmp_path, "quiet", "## Step 1\n\nDo the thing.\n", "detail.md")
    main = (folder / "SKILL.md").read_text(encoding="utf-8")
    reason = unreachable_reason(main, "detail.md")
    assert reason is not None and "detail.md" in reason, reason
    assert folders_with_siblings(tmp_path) == [(folder, ["detail.md"])]


def test_a_dated_log_outside_the_stated_range_is_reported(tmp_path):
    """The range arm is a bracket, not a licence.

    The body names `run-log-2026-10-27.md` … `run-log-2026-11-09.md`; a `run-log-2026-11-20.md`
    sits past the high endpoint, and that is the state a per-cycle writer falls into the day
    after its last body edit. A matcher that called any line containing two `.md` names a
    range would pass it.
    """
    body = ("- `run-log-2026-10-27.md` … `run-log-2026-11-09.md` — one file per cycle\n")
    folder = _folder(tmp_path, "late", body, "run-log-2026-11-20.md")
    assert unreachable_reason(body, "run-log-2026-11-20.md") is not None
    assert _covered_by_range(body, "run-log-2026-11-20") is None
    assert folders_with_siblings(tmp_path) == [(folder, ["run-log-2026-11-20.md"])]


def test_a_dated_log_inside_the_stated_range_is_reachable(tmp_path):
    """The other half of the same line: the file the range was written over is reachable
    without naming it, which is the whole reason a per-cycle skill can hold this invariant
    at all."""
    body = ("- `run-log-2026-10-27.md` … `run-log-2026-11-09.md` — one file per cycle\n")
    _folder(tmp_path, "on-time", body, "run-log-2026-11-03.md")
    assert unreachable_reason(body, "run-log-2026-11-03.md") is None


def test_a_stem_listed_with_the_suffix_stated_once_is_reachable(tmp_path):
    """`skills/queue-health-check/SKILL.md` states seven stems and `(each `.md`)` once, and
    matches today; the basename is not the only spelling of a name."""
    body = ("detail: step1-fleet-line, step2-run-records (each `.md`),\n"
            "plus fleet_health.py.\n")
    _folder(tmp_path, "stems", body, "step1-fleet-line.md")
    assert unreachable_reason(body, "step1-fleet-line.md") is None


def test_a_hyphenated_name_is_not_read_as_a_range(tmp_path):
    """`run-log-2026-11-11.md` alone on a line must not become a range whose endpoints are
    `run` and `2026-11-11.md`: `-{1,2}` is surrounded by the backtick requirement, so a
    hyphen inside one name is part of the name."""
    body = "- `run-log-2026-11-11.md` — the newest cycle\n"
    _folder(tmp_path, "single", body, "run-log-2099-01-01.md")
    assert _covered_by_range(body, "run-log-2099-01-01") is None
    assert unreachable_reason(body, "run-log-2099-01-01.md") is not None


def test_a_range_endpoint_carrying_a_same_day_repeat_marker_still_brackets(tmp_path):
    """#4550's own bug, pinned: the range a repeat cycle wrote, and the nine logs it blinded.

    `skills/kg-mention-classifier/SKILL.md` carries "- `run-log-2026-11-11.md` …
    `run-log-2026-11-24b.md`", because its own rule tells every cycle to point the range at the
    newest file and the newest file that day was the SECOND cycle written on 11-24 (vault commit
    `62d186ffb`, 2026-11-24 11:21 -0800). The `b` makes the two endpoints unequal in length, the
    length test answered that by dropping the pair, and nine dated run logs — 11-15 through
    11-22 plus 11-24 — stopped being reachable from a body that plainly brackets them. That is
    what put both corpus nodes red at `1758eab8`.

    Four arms, because the fix narrows the length test rather than dropping it. The interior log
    the marker blinded is reachable, and so is the endpoint's own day. The NEXT cycle's log is
    not: a marker extends the bracket by nothing, so a per-cycle writer still has to move the
    pointer, which is the invariant
    `test_a_dated_log_outside_the_stated_range_is_reported` holds and this arm keeps. And a
    sibling carrying a marker of its own is not the shape the range was written over, so it
    stays reachable only by name.
    """
    body = ("- `run-log-2026-11-11.md` … `run-log-2026-11-24b.md` — every cycle "
            "since the fold\n")
    folder = _folder(tmp_path, "repeat-endpoint", body,
                     "run-log-2026-11-15.md", "run-log-2026-11-24.md",
                     "run-log-2026-11-25.md", "run-log-2026-11-24c.md")
    assert _covered_by_range(body, "run-log-2026-11-15") == body.strip()
    assert unreachable_reason(body, "run-log-2026-11-15.md") is None
    assert unreachable_reason(body, "run-log-2026-11-24.md") is None
    assert unreachable_reason(body, "run-log-2026-11-25.md") is not None
    assert unreachable_reason(body, "run-log-2026-11-24c.md") is not None
    assert sorted(name for _slug, name, _why in corpus_offenders(tmp_path)) == [
        "run-log-2026-11-24c.md", "run-log-2026-11-25.md"]
    assert (folder / "SKILL.md").is_file()


def test_a_range_whose_length_difference_no_marker_explains_is_still_ignored(tmp_path):
    """The arm is a named shape, not a general relaxation of the length test.

    Two spellings that differ in length and are NOT a repeat marker, both still read as no
    range at all exactly as they were before #4550: a three-letter tail, which `_REPEAT_MARKER`
    refuses because `[a-z]{1,2}` is one or two letters and the base before it has to end in a
    digit; and a prose tail, whose last letters sit after letters rather than after a digit.
    Without these arms the fix would be "ignore length mismatches", and a range could then
    cover a name it was never written over.
    """
    three_letter = "- `run-log-2026-11-11.md` … `run-log-2026-11-24xyz.md` — no range\n"
    assert _bracket_stem("run-log-2026-11-24xyz") == "run-log-2026-11-24xyz"
    assert _covered_by_range(three_letter, "run-log-2026-11-15") is None
    assert unreachable_reason(three_letter, "run-log-2026-11-15.md") is not None
    _folder(tmp_path, "three-letter", three_letter, "run-log-2026-11-15.md")

    prose_tail = "- `run-log-2026-11-11.md` … `run-log-notes-latest.md` — no range\n"
    assert _bracket_stem("run-log-notes-latest") == "run-log-notes-latest"
    assert _covered_by_range(prose_tail, "run-log-2026-11-15") is None
    assert unreachable_reason(prose_tail, "run-log-2026-11-15.md") is not None
    _folder(tmp_path, "prose-tail", prose_tail, "run-log-2026-11-15.md")


def test_a_repeat_marker_on_the_earlier_endpoint_sets_the_floor_at_its_base(tmp_path):
    """The other side of the bracket, so the arm is not a one-way patch on the high endpoint.

    `run-log-2026-11-24b.md` … `run-log-2026-12-05.md` is what the pointer reads the day a
    repeat cycle moves the floor and the next cycle has not moved it back: the base is
    `run-log-2026-11-24`, so a log inside is reachable and a log before that floor is not. Both
    directions are asserted because an implementation that only ever read the marker off the
    high endpoint would pass every other node here.
    """
    body = ("- `run-log-2026-11-24b.md` … `run-log-2026-12-05.md` — every cycle since "
            "the floor\n")
    _folder(tmp_path, "marked-floor", body,
            "run-log-2026-11-30.md", "run-log-2026-11-20.md")
    assert _bracket_stem("run-log-2026-11-24b") == "run-log-2026-11-24"
    assert unreachable_reason(body, "run-log-2026-11-30.md") is None
    assert unreachable_reason(body, "run-log-2026-11-20.md") is not None


# ── the corpus: the live library, and the fold that this round shipped ─────────


def _folder_texts(folder: Path) -> tuple[str, str]:
    """`(SKILL.md, the section-spliced union)` — the reader every spilled section depends on.

    `tests/skill_folder.py` is what #4192 built for exactly this: the body keeps a heading
    and a pointer, the text moves to a sibling, and a module that grades a *section* reads
    the union so its scoping keeps its teeth.
    """
    from tests.skill_folder import disk_skill_folder

    return disk_skill_folder(folder)


def _no_tree(path: Path) -> str:
    """The fail-loud message, after `NO_VAULT` in `test_yaml_fix_skill_claims.py:96`.

    Every live-corpus node here used to `pytest.skip` when its tree was absent. A skip inside a
    library-wide invariant is the rule stopping while the run still reads green, and the gate
    reports a skip beside passes — which is why `tests/test_skill_step25_label_pin.py`'s
    `test_nothing_in_this_file_is_allowed_to_skip` exists and why the two other modules that
    read this same vault (`test_skill_step25_label_pin.py`, `test_skill_stranded_ruled_sets.py`)
    name the path and fail instead. This module now reads as loudly as they do, and
    `test_nothing_in_this_file_is_allowed_to_skip` at the bottom holds it there.
    """
    return (f"no skills tree at {path}: this file polices that tree, so it reports rather "
            "than skips")


def corpus_offenders(skills: Path) -> list[tuple[str, str, str]]:
    """`(slug, sibling, why)` for every sibling on `skills` unreachable from its own `SKILL.md`.

    One walk, two callers: the live-library node below asserts this is empty, and
    `test_the_fleet_leg_reports_the_sibling_a_run_would_lose` asserts it is NOT empty on a
    synthetic tree. The two nodes read the same function, so the failure half cannot be a
    different rule from the green half.
    """
    return [(folder.name, name, why)
            for folder, names in folders_with_siblings(skills)
            for name in names
            if (why := unreachable_reason(
                (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace"), name))]


def test_the_fleet_leg_reports_the_sibling_a_run_would_lose(tmp_path):
    """Clause 4's failure half at the level of the node that polices the fleet.

    Clause 4 is not "the helper can return a reason" — the synthetic nodes above pin that — it
    is that the fleet guard itself goes red on a sibling `SKILL.md` neither names nor brackets,
    and that a dated `run-log-<date>.md` stays green through a stated range. The only honest way
    to pin that is to hand the same function the fleet guard asserts over a tree where the
    invariant is false: two folders, one whose body brackets `run-log-2026-10-27.md` …
    `run-log-2026-11-09.md` and so reaches its `run-log-2026-11-03.md`, one whose body brackets
    the same range but has just written `run-log-2026-12-19.md` outside it. Exactly one offender
    comes back, and it names the slug, the file and the reason; on the live tree the same call
    returns nothing. `test_the_whole_live_library_points_at_every_sibling` asserts
    `not corpus_offenders(SKILLS_DIR)`, which is the assertion this node shows can fail.
    """
    late = _folder(tmp_path, "late-cycle",
                   "- `run-log-2026-10-27.md` … `run-log-2026-11-09.md` — one file per cycle\n",
                   "run-log-2026-12-19.md")
    _folder(tmp_path, "on-schedule",
            "- `run-log-2026-10-27.md` … `run-log-2026-11-09.md` — one file per cycle\n",
            "run-log-2026-11-03.md")
    offenders = corpus_offenders(tmp_path)
    # Pinned as a 2-tuple with the reason checked separately: embedding `offenders[0][2]`
    # in the expected value compares that element to itself, so it could not fail.
    assert [(slug, name) for slug, name, _reason in offenders] == [
        ("late-cycle", "run-log-2026-12-19.md")], offenders
    assert "run-log-2026-12-19.md" in offenders[0][2], offenders[0][2]
    assert (late / "SKILL.md").is_file()

    assert SKILLS_DIR.is_dir(), _no_tree(SKILLS_DIR)
    assert corpus_offenders(SKILLS_DIR) == [], "the live tree the fleet node guards is red"


def test_the_whole_live_library_points_at_every_sibling():
    """Clause 4's fleet half: the invariant, fleet-wide, on the live vault.

    84 sibling `.md` files across 20 live skills as measured 2026-11-22, and every one of
    them reachable — including `kg-mention-classifier`'s 25, of which the body names 7
    literally and brackets the 18 dated run logs with two stated ranges. The count is a
    head, not a floor: a skill that writes a dated run log grows one sibling a day, which is
    why the assertion below is `>= MIN_SIBLINGS` (60) and not an equality. The denominators
    above are asserted first: a walk that quietly narrowed to nothing would otherwise be
    the greenest run of this node's life.
    """
    assert SKILLS_DIR.is_dir(), _no_tree(SKILLS_DIR)
    rows = folders_with_siblings(SKILLS_DIR)
    siblings = sum(len(names) for _folder, names in rows)
    assert siblings >= MIN_SIBLINGS, (
        f"only {siblings} siblings across {len(rows)} skills: the walk narrowed, and an "
        f"empty denominator makes this node vacuously true")
    assert len(rows) >= MIN_SKILLS_WITH_SIBLINGS, (
        f"only {len(rows)} skills carry siblings")

    offenders = corpus_offenders(SKILLS_DIR)
    assert not offenders, "unreachable sibling(s): " + "; ".join(
        f"{slug}/{name}: {why}" for slug, name, why in offenders)


def marker_read_ranges(skills: Path) -> list[tuple[str, str, str]]:
    """`(slug, low, high)` for every range on `skills` that only the marker arm can read.

    A pair is counted when its endpoints differ in length (so the pre-#4550 matcher ignored it)
    and reading `_REPEAT_MARKER` off them makes them agree (so this one does not). It is counted
    apart from `corpus_offenders` because widening what counts as a readable range can only ever
    REMOVE offenders: an arm that read a line it was never meant to read would make the two
    corpus assertions greener and nothing else in this file would notice. Same walk and same
    shape as `corpus_offenders`, so the node below can show the count on a planted tree instead
    of being trusted on the live one.
    """
    marked: list[tuple[str, str, str]] = []
    for folder, _names in folders_with_siblings(skills):
        main = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        for line in main.splitlines():
            for low, high in _RANGE.findall(line):
                low_stem = low[: -len(_STEM_SUFFIX)]
                high_stem = high[: -len(_STEM_SUFFIX)]
                if len(low_stem) == len(high_stem):
                    continue          # read exactly as it was before #4550
                if (_bracket_stem(low_stem), _bracket_stem(high_stem)) == (low_stem, high_stem):
                    continue          # no marker explains the mismatch: ignored by length
                marked.append((folder.name, low, high))
    return marked


def test_the_repeat_marker_arm_reads_at_most_one_live_range(tmp_path):
    """How far the arm reaches, counted on a planted tree and then bounded on the live one.

    The planted half first, because a live count of one proves nothing about a counter that
    could be returning one for any reason at all: four folders, two with a marker on an endpoint,
    one closed range whose endpoints agree in length, one mismatch no marker explains. Exactly
    the two marked pairs come back, in the walk's own order.

    The live half then bounds the arm's footprint to at most ONE range, and that one has to be
    `kg-mention-classifier`'s run-log pointer — the prose the arm was measured against. Zero is
    allowed on purpose: the pointer moves every cycle, so the marked endpoint is gone the moment
    a cycle ends on an unmarked file, and a node that reddened on its absence would be this
    module's own silent-red failure mode wearing a different hat.
    """
    _folder(tmp_path, "marked-high",
            "- `run-log-2026-11-11.md` … `run-log-2026-11-24b.md` — one\n",
            "run-log-2026-11-15.md")
    _folder(tmp_path, "marked-low",
            "- `run-log-2026-11-24b.md` … `run-log-2026-12-05.md` — two\n",
            "run-log-2026-11-30.md")
    _folder(tmp_path, "no-marker-explains",
            "- `run-log-2026-11-11.md` … `run-log-2026-11-24xyz.md` — three\n",
            "run-log-2026-11-15.md")
    _folder(tmp_path, "unmarked",
            "- `run-log-2026-10-27.md` … `run-log-2026-11-09.md` — four\n",
            "run-log-2026-11-03.md")
    assert marker_read_ranges(tmp_path) == [
        ("marked-high", "run-log-2026-11-11.md", "run-log-2026-11-24b.md"),
        ("marked-low", "run-log-2026-11-24b.md", "run-log-2026-12-05.md")]

    assert SKILLS_DIR.is_dir(), _no_tree(SKILLS_DIR)
    live = marker_read_ranges(SKILLS_DIR)
    assert len(live) <= 1, (
        f"{len(live)} live ranges are readable only because of the marker arm: {live} — each "
        "one is a range whose meaning this arm decides, and a second is prose nobody measured "
        "the arm against")
    if live:
        assert live[0][0] == "kg-mention-classifier", (
            f"{live[0]} is not the run-log pointer the marker arm was written for")


def test_the_provenance_exemption_stays_two_vendored_files():
    """The exemption above is two basenames wide and cannot widen itself.

    Pinned three ways, because an exemption to an invariant is where an invariant goes to
    die: the set is exactly those two names; nothing in it could ever be a run's output or a
    fold's spill target; and on the live library exactly two siblings lean on it, in the two
    skills that were imported rather than written here. If a third skill acquires an unnamed
    `README.md`, this node names it — the exemption keeps a vendored file reachable-by-name
    from the importer's convention, it does not license a skill to stop pointing at its own
    material.
    """
    from scripts.automod.vault_round import SKILL_BODY_CHAR_CAP, _skill_desc_and_body

    assert UPSTREAM_PROVENANCE == ("README.md", "DESCRIPTION.md"), UPSTREAM_PROVENANCE
    for name in UPSTREAM_PROVENANCE:
        assert _DATED.fullmatch(Path(name).stem) is None, (
            f"{name} matches the dated-run-log shape, so a run could write it and the "
            "exemption would hide it")
        assert name not in PIPELINE_SPILL_STEMS, (
            f"{name} is a fold spill target, so a section of a live skill would be exempt "
            "from ever being pointed at")

    assert SKILLS_DIR.is_dir(), _no_tree(SKILLS_DIR)
    lean = [(folder.name, name)
            for folder, names in folders_with_siblings(SKILLS_DIR)
            for name in names
            if name in UPSTREAM_PROVENANCE]
    assert lean == [("ascii-video", "README.md"), ("ocr-and-documents", "DESCRIPTION.md")], (
        f"the exemption is load-bearing for {lean}, not the two vendored imports it documents")
    assert _skill_desc_and_body(
        (SKILLS_DIR / "ascii-video" / "SKILL.md").read_text(encoding="utf-8"))[1] \
        > SKILL_BODY_CHAR_CAP, (
        "ascii-video's body is no longer over the cap, so naming README.md there is possible "
        "again — fold it or name it, and retire the exemption")


def test_the_data_pipeline_body_is_folded_under_the_probe_headroom(tmp_path):
    """Clause 1, pinned: the spliced body fits the cap with a probe's worth to spare.

    `_skill_desc_and_body` is the same measurement `scripts/automod/vault_round.py`'s
    `skill_contract_findings` row is computed from, and that row fires on
    `new_body > SKILL_BODY_CHAR_CAP and new_body > old_body`. So the number that matters is
    not 12,000 but 12,000 minus whatever a normal edit costs: a ~1,500-char clause added to
    a 10,500-char body lands at 12,000 and is refused, and a skill that cannot take an edit
    is one every future round has to fold first.
    """
    from scripts.automod.vault_round import (SKILL_BODY_CHAR_CAP, _skill_desc_and_body,
                                             skill_contract_findings)

    skill = SKILLS_DIR / PIPELINE_SLUG / "SKILL.md"
    assert skill.is_file(), f"{skill} is the surface this item folded"
    body_chars = _skill_desc_and_body(skill.read_text(encoding="utf-8"))[1]
    assert body_chars <= PIPELINE_BODY_TARGET, (
        f"{PIPELINE_SLUG}'s body is {body_chars} chars; the fold's whole point is that a "
        f"probe edit of {PROBE_CHARS} still stays under the {SKILL_BODY_CHAR_CAP} refuse")
    assert body_chars + PROBE_CHARS <= SKILL_BODY_CHAR_CAP

    # The refusal itself, replayed. `skill_contract_findings(paths)` reads the new text off
    # disk and the old text off the vault's `HEAD:`, so the replay is a throwaway git vault
    # with `vr.VAULT` pointed at it — the same call the promotion gate makes, with nothing
    # stubbed. The baseline body is not needed: the row's condition is `new_body > cap AND
    # new_body > old_body`, so every arm below holds for whatever HEAD holds, and pinning a
    # 124,732-char copy of the pre-fold file to a path on disk would only add a file that
    # /tmp, which is tmpfs here, is free to take away.
    folded = skill.read_text(encoding="utf-8")
    rel = f"skills/{PIPELINE_SLUG}/SKILL.md"
    probe = folded + "\n## Probe\n\n" + "x" * (PROBE_CHARS - 20) + "\n"
    grown = folded + "\n## Grown\n\n" + "x" * 40_000 + "\n"

    shrink = _rows_in_scratch_vault(skill_contract_findings, [rel], tmp_path,
                                    "shrink",
                                    head=grown, worktree=folded)
    assert not [r for r in shrink if r["gate"] == "skill body size"], (
        f"a landing that SHRINKS a body from over the cap to {body_chars} chars was refused "
        f"on body size — the fold itself could not land: {shrink}")

    head_folded = _rows_in_scratch_vault(skill_contract_findings, [rel], tmp_path,
                                         "head-folded",
                                         head=folded, worktree=probe)
    assert not [r for r in head_folded if r["gate"] == "skill body size"], (
        f"a {PROBE_CHARS}-char probe edit is refused on body size at {body_chars} chars, so "
        f"the fold bought no room: {head_folded}")

    head_grown = _rows_in_scratch_vault(skill_contract_findings, [rel], tmp_path,
                                        "head-grown",
                                        head=folded, worktree=grown)
    assert [r for r in head_grown if r["gate"] == "skill body size"], (
        "skill_contract_findings refused nothing even for a body grown 40,000 chars past the "
        f"fold, so the two clean results above say nothing: {head_grown}")


def test_the_vault_s_committed_head_carries_the_same_headroom(tmp_path):
    """The durable-state twin of the two size nodes: `git show HEAD:`, not the working tree.

    Both nodes above measure the skill off `SKILLS_DIR`, so what they grade is the live vault's
    MUTABLE working tree — one `nightly-vault-maintenance` reflow, or one fold that never got
    committed, away from the state every later reader sees. Round SM_20261208_201143 proved the
    gap on itself: at its first gate the body measured 10,210 chars on disk while the vault's
    `HEAD:` held the unfolded 10,899, and both size nodes reported green across that whole
    window. The item's acceptance is a committed proposition — the tests pass at live HEAD — so
    it needs a committed instrument. This node reads the same file through
    `git -C ~/obsidian show HEAD:skills/autonomy-data-pipeline/SKILL.md`, the read
    `scripts/automod/vault_round.py` already makes for the baseline side of its own size row,
    and holds the bytes it gets to `PIPELINE_BODY_TARGET`.

    The control is what makes that read an instrument and not a second copy of the same number:
    a throwaway vault whose `HEAD:` holds a body grown past the ceiling while its working tree
    holds the folded one. A read that fell back to the disk would report the folded figure and
    pass; the `HEAD:` read has to report the over-cap one. The pair this round's first gate sat
    in — folded tree, unfolded HEAD — is that control exactly.
    """
    rel = f"skills/{PIPELINE_SLUG}/SKILL.md"
    skill = SKILLS_DIR / PIPELINE_SLUG / "SKILL.md"
    shown = subprocess.run(["git", "-C", str(VAULT), "show", f"HEAD:{rel}"],
                           capture_output=True, text=True)
    assert shown.returncode == 0, (
        f"`git show HEAD:{rel}` exited {shown.returncode} in {VAULT}: "
        f"{shown.stderr.strip()[:200]!r} — with no committed baseline there is no durable "
        "state to measure, which is not a pass")
    disk = skill.read_text(encoding="utf-8", errors="replace")
    head_body, disk_body = _body_chars(shown.stdout), _body_chars(disk)
    assert head_body <= PIPELINE_BODY_TARGET, (
        f"{PIPELINE_SLUG}'s body is {head_body} chars in the vault's HEAD while the working "
        f"tree holds {disk_body}: the fold lives only in uncommitted bytes, and a clean vault "
        "checkout reproduces #5014's two failures")

    repo = tmp_path / "vault-head-ahead"
    target = repo / rel
    target.parent.mkdir(parents=True)
    target.write_text(disk + "\n## Overflow\n\n"
                      + "x" * max(50, PIPELINE_BODY_TARGET - disk_body + 50) + "\n",
                      encoding="utf-8")
    for cmd in (["init", "-q", "-b", "main", "."], ["add", "-A"],
                ["-c", "user.email=t@lloyd.local", "-c", "user.name=lloyd-test",
                 "commit", "-qm", "head grown past the ceiling"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True,
                       text=True)
    planted = subprocess.run(["git", "-C", str(repo), "show", f"HEAD:{rel}"],
                             capture_output=True, text=True)
    assert planted.returncode == 0, planted.stderr.strip()[:200]
    target.write_text(disk, encoding="utf-8")  # the folded tree a round would leave behind
    assert (_body_chars(planted.stdout) > PIPELINE_BODY_TARGET
            >= _body_chars(target.read_text(encoding="utf-8"))), (
        "the control vault stopped being the pair this node reads: its HEAD must sit over "
        f"{PIPELINE_BODY_TARGET} with its working tree under, which is the only arrangement "
        "where a silent fallback to the disk would show up")


def _rows_in_scratch_vault(findings, paths: list[str], root, name: str, *,
                           head: str, worktree: str) -> list[dict]:
    """`findings(paths)` against a throwaway vault whose `HEAD:` holds `head` and whose
    working tree holds `worktree`, for both files under the one path.

    `scripts.automod.vault_round` takes the new text from `VAULT / rel` and the old text from
    `git -C VAULT show HEAD:rel`, and `_git` reads the same module global, so repointing
    `VAULT` redirects both. Nothing else about the call is faked.
    """
    import subprocess

    import scripts.automod.vault_round as vr

    # One directory per arm: the arms differ only in which text is HEAD, and two arms that
    # share a directory would leave the second one with nothing to commit.
    vault = Path(root) / f"vault-{name}"
    target = vault / "skills" / PIPELINE_SLUG / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)

    run = subprocess.run

    def _commit(text: str) -> None:
        target.write_text(text, encoding="utf-8")
        run(["git", "-C", str(vault), "add", "-A"], check=True)
        run(["git", "-C", str(vault), "-c", "user.email=t@lloyd.local",
             "-c", "user.name=lloyd-test", "commit", "-qm", "head"], check=True)

    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    _commit(head)
    target.write_text(worktree, encoding="utf-8")
    old_vault = vr.VAULT
    vr.VAULT = vault
    try:
        return findings(paths)
    finally:
        vr.VAULT = old_vault


def _body_chars(text: str) -> int:
    """The body length `scripts/automod/vault_round.py` measures against its ceiling."""
    from scripts.automod.vault_round import _skill_desc_and_body

    return _skill_desc_and_body(text)[1]


def test_a_probe_edit_on_the_folded_body_stays_under_the_gate_ceiling(tmp_path, monkeypatch):
    """Clause 1's headroom, granted by the rung that withholds it and not by subtraction.

    The item's proof is a ~1,500-char probe edit that must emit no `skill body size` row, and
    the reason it is stated that way is the rung's second term: the row in
    `skill_contract_findings` fires on `new_body > SKILL_BODY_CHAR_CAP and new_body > old_body`,
    so an 11,000-char body passes a plain "is it under 12,000" check today and is still refused
    by a 1,500-char edit tomorrow. Hence 10,500. This node therefore does not subtract 1,500
    from 12,000 in its own arithmetic: it copies the folded `SKILL.md` into a scratch vault,
    commits it, patches `vault_round.VAULT` — the module global the rung reads for both the
    file and its `git show HEAD:` — applies the probe to the working tree, and calls
    `skill_contract_findings` for real.

    Two arms, because a probe arm alone cannot tell absorbed headroom from a rung that never
    ran. The probe arm: the ~1,500-char edit produces no body-size row. The control arm: the
    same body grown past 12,000 produces exactly one, with `would_refuse` set. The control is
    what makes the probe arm's silence a measurement; without it this node is the inert-check
    complaint `scripts/skill_lint.py` records against its own time rule.

    Measured on the bytes this round ships, 2026-12-08, which is what the two arms are built
    from and what the assertion window on the delta is for: the body, after #5014 folded the
    Bash vault-write-lane mechanism out to `vault-write-lane.md` and the #4830 `graded_fail`
    rationale out to `post-flight.md` (vault commit `6d128a174`), is 10,210 chars, the probe
    edit adds 1,493 and lands at 11,703 — 297 under the ceiling — and the control body reaches
    12,026, past it. (The figures before this fold: #4832 left the body at 10,472 and the probe
    at 11,965, 35 under; growth since then reached 10,899 and tripped the tripwire, which is the
    state this round folded out.) `test_the_vault_s_committed_head_carries_the_same_headroom` is
    what re-checks those bytes against the vault's HEAD rather than its working tree. The margin
    is thin on purpose: 10,500 is the tripwire, and the next edit to this body is meant to trip
    it into folding something else out rather than quietly landing at 12,000.
    """
    import subprocess

    from scripts.automod import vault_round as vr

    folded = (SKILLS_DIR / PIPELINE_SLUG / "SKILL.md").read_text(
        encoding="utf-8", errors="replace")
    body = _body_chars(folded)
    assert body <= PIPELINE_BODY_TARGET, "clause 1's own number, re-asserted before the probe"

    repo = tmp_path / "vault"
    (repo / "skills" / PIPELINE_SLUG).mkdir(parents=True)
    target = repo / "skills" / PIPELINE_SLUG / "SKILL.md"
    target.write_text(folded, encoding="utf-8")
    for cmd in (["init", "-q", "-b", "main", "."], ["add", "-A"],
                ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "folded"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True,
                       capture_output=True, text=True)
    monkeypatch.setattr(vr, "VAULT", repo)
    rel = f"skills/{PIPELINE_SLUG}/SKILL.md"

    target.write_text(folded + "\n\n## Probe\n\n" + "p" * 1480, encoding="utf-8")
    delta = _body_chars(target.read_text(encoding="utf-8")) - body
    assert 1400 <= delta <= 1600, (
        f"the probe edit added {delta} chars, not the ~1,500 clause 1's proof specifies")
    rows = vr.skill_contract_findings([rel])
    assert isinstance(rows, list), rows
    assert not [r for r in rows if r.get("gate") == "skill body size"], (
        f"a ~1,500-char probe edit on the folded body is refused by the ceiling: {rows}")

    target.write_text(
        folded + "\n\n## Overflow\n\n" + "x" * (vr.SKILL_BODY_CHAR_CAP - body + 10),
        encoding="utf-8")
    grown = [r for r in vr.skill_contract_findings([rel])
             if r.get("gate") == "skill body size"]
    assert len(grown) == 1 and grown[0]["would_refuse"], (
        f"the rung stayed silent on a body grown past its ceiling ({rows}); the probe arm "
        "above then proves nothing about headroom")


def test_the_twelve_thousand_ceiling_and_the_uncapped_splice_are_both_intact():
    """Clause 5, pinned: this fold changed neither the ceiling nor the #624 route.

    Three things, none of them this round's to change, all of them load-bearing for the number
    clause 1 pins:

    * `scripts/skill_lint.SKILL_BODY_CHAR_CAP` and
      `scripts/automod/vault_round.SKILL_BODY_CHAR_CAP` are both 12_000. That equality is
      already shipped as
      `tests/test_skill_lint_size.py::test_the_char_cap_is_the_gate_s_own_twelve_thousand`
      (#4191 clause 1) and still passes; it is restated here because clause 5's evidence has to
      sit in a file this diff changes, and because `PIPELINE_BODY_TARGET` is 10,500 only
      because the refuse is at 12,000. Loaded by path for the reason that module gives:
      `vault_round` imports `skill_lint` lazily inside its body-lines check, so a
      module-level import back is a cycle.
    * the #624 route in `app/autonomy.py` still hands a run the WHOLE `SKILL.md`: the comment
      block that says so, `prompt = _build_task_prompt(task, skill_content)`, and both
      `embedded_chars=len(skill_content)` and `source_chars=len(skill_content)` on the
      `record_skill_embed` call that measures it.
    * that module never mentions the ceiling at all, which is the whole contradiction: the
      gate refuses a landing that grows a body past 12,000 while the dispatch route splices
      the full text in uncapped. #4307 leaves the ruling to owed-check, so a round that
      resolved it by editing either side turns this node red.

    The fold this pin is against moved the bulk of a 124,732-char body into named siblings and
    left both the ceiling and the uncapped splice byte-for-byte where they were.
    """
    import importlib.util

    from scripts.automod import vault_round as vr

    spec = importlib.util.spec_from_file_location(
        "sibling_reachability_skill_lint", ROOT / "scripts" / "skill_lint.py")
    lint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lint)
    assert lint.SKILL_BODY_CHAR_CAP == vr.SKILL_BODY_CHAR_CAP == 12_000, (
        f"the ceiling moved (skill_lint {lint.SKILL_BODY_CHAR_CAP}, vault_round "
        f"{vr.SKILL_BODY_CHAR_CAP}); #4186 ruled 12,000 must NOT be raised, and "
        "PIPELINE_BODY_TARGET's probe headroom is computed against it")

    src = (ROOT / "app" / "autonomy.py").read_text(encoding="utf-8", errors="replace")
    assert "# #624:" in src, (
        "the #624 comment block is gone from app/autonomy.py: the uncapped autonomy splice "
        "is either deleted or re-worded, and this fold did not authorize that")
    at = src.index("# #624:")
    splice = src[at:at + 800]
    assert "prompt = _build_task_prompt(task, skill_content)" in src[:at], (
        "the autonomy route no longer builds its prompt from the whole skill content")
    assert "embedded_chars=len(skill_content)" in splice, (
        "record_skill_embed no longer reports the full spliced length, so the 94,075 "
        "per-dispatch baseline the item measures against is no longer comparable")
    assert "source_chars=len(skill_content)" in splice, (
        "the embedded/source pair came apart, which is what a cap on this route would look like")
    assert "SKILL_BODY_CHAR_CAP" not in src, (
        "app/autonomy.py now reads the gate's ceiling: the cap-vs-splice contradiction owed-"
        "check rules on has been resolved on the splice side by a round that was not asked to")


#: The headings the pre-fold `autonomy-data-pipeline/SKILL.md` carried, matched on their
#: stable prefix and not their full title: `## Step 2.5:` rather than `## Step 2.5:
#: Stranded-entity linking — DRY RUN ONLY, record the denominators`, because a run is free to
#: re-title a section and a node that reddens on that is a node a later round deletes.
PIPELINE_MAP_HEADINGS = (
    "## Step 0:", "## Step 1:", "## Step 2:", "## Step 2.5:", "## Step 3:",
    "## Step 4:", "## Post-Flight: Git Snapshot", "## Post-Flight: Watermark Update",
    "## Error Handling", "## Consolidation Awareness", "## Guardrails",
    "### Run log", "### Guardrails (read before", "### Task 5.3:", "### Task 5.4:",
    "### GATE — if `status=locked`", "### GATE — if `status=noop`",
    "### If `status=ran`", "### NEVER pass `--apply`", "### Run it",
    "### Record the denominators",
)


def test_the_fold_left_every_spilled_section_heading_in_skill_md():
    """Clause 2's heading half, graded against `SKILL.md` and not against the folder union.

    The first cut of this node matched the heading list against the union, which cannot fail
    for the reason it claims to guard: `skill_folder.splice_union` appends a sibling section
    whole — heading line included — when the map file does not carry that heading, so a heading
    that had LEFT `SKILL.md` still appeared in the union and the node stayed green on exactly
    the state it was written to catch. Graded against `SKILL.md`, the node is red on that
    state, which is also the state that breaks every section-scoped reader of this folder:
    `sections()` keys the splice off the map file, so a stranded sibling section reaches the
    union's tail and no span contains it — the asymmetry `splice_union`'s own docstring calls
    "clause 3's asymmetry, not an oversight".

    Three assertions, in the order a later fold breaks them. Measured here on the shipped
    bytes 2026-11-22: all 21 prefixes below start a line of `SKILL.md`, which carries 23
    headings; the nine spill siblings' 17 section titles are a subset of those 23; and every
    one of their bodies sits inside its own heading span of the union, which is the span
    `tests/test_data_pipeline_watermark.py` grades. `watermark-write-history.md` keeps 3
    headings the map lacks and is deliberately outside the second assertion: it is a whole-file
    reference a pointer sends a run to, not one of the 17 spilled sections, and it is not in
    `PIPELINE_SPILL_STEMS`.
    """
    from tests.skill_folder import sections

    folder = SKILLS_DIR / PIPELINE_SLUG
    assert folder.is_dir(), _no_tree(folder)
    main = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")

    missing = [head for head in PIPELINE_MAP_HEADINGS
               if not any(ln.startswith(head) for ln in main.splitlines())]
    assert not missing, (
        f"`SKILL.md` no longer starts a line with {missing}: a fold that moves a heading out "
        "of the map file strands its sibling section in the union's tail")

    map_titles = {title for title, _line, _body, _end in sections(main)}
    _main, union = _folder_texts(folder)
    spans = {title: (body, end)
             for title, _line, body, end in sections(union)}
    for stem in PIPELINE_SPILL_STEMS:
        text = (folder / f"{stem}.md").read_text(encoding="utf-8", errors="replace")
        sections_of = list(sections(text))
        orphans = [title for title, _l, _b, _e in sections_of if title not in map_titles]
        assert not orphans, (
            f"{stem}.md carries heading(s) {orphans} that `SKILL.md` does not, so "
            "`splice_union` tail-appends that section and no section span reaches it")
        for title, _line, body, end in sections_of:
            chunk = text[body:end].strip()
            if not chunk:
                continue
            span = spans.get(title)
            assert span and chunk in union[span[0]:span[1]], (
                f"`{title}` from {stem}.md is not inside its own heading span of the union, "
                "so a reader that section-scopes the union grades the one-line pointer where "
                "the procedure used to be")


def test_the_folded_body_still_names_every_sibling_it_spilled_to():
    """The fold's own index is what the run reads, so it is what has to be complete.

    Each of the nine spill siblings has to be named by stem on a line that also says when to
    read it — `tests/test_skill_spill_624.py`'s `\b[Rr]ead\b.*\b(when|before|after|only|at)\b`
    condition, restated here because that module samples five other skills and this one is the
    largest dispatcher in the fleet.
    """
    folder = SKILLS_DIR / PIPELINE_SLUG
    assert folder.is_dir(), _no_tree(folder)
    main = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    # Scoped to the index section, because clause 2 says "named under '## Files in this
    # skill'" and a scan of the whole body would accept a stem mentioned anywhere — in a
    # worked example, in a Step's prose — and still call the index complete. The index is
    # the thing a run reads to find the sibling, so the index is what is graded: a stem
    # mentioned only in a Step body but missing from the index is exactly the state a
    # later round would trip over, and this node must be the one that says so.
    from tests.skill_folder import sections

    # `sections` yields (title, heading-line start, body start, body end) — CHARACTER
    # offsets into `main`, not line numbers, and the body ends at the NEXT heading of
    # either level, which is the same cut `splice_union`'s readers make.
    idx = {title.strip(): (line_start, body_end)
           for title, line_start, _body_start, body_end in sections(main)}
    span = idx.get("Files in this skill")
    assert span is not None, "`SKILL.md` lost its '## Files in this skill' section"
    index_lines = main[span[0]:span[1]].splitlines()
    lines = [ln for ln in index_lines
             if any(stem in ln for stem in PIPELINE_SPILL_STEMS)]
    absent = [stem for stem in PIPELINE_SPILL_STEMS if not any(stem in ln for ln in lines)]
    assert not absent, f"{PIPELINE_SLUG}'s body never points at {absent}"
    unguided = [stem for stem in PIPELINE_SPILL_STEMS
                if not any(stem in ln
                           and re.search(r"\b[Rr]ead\b.*\b(when|before|after|only|at)\b", ln)
                           for ln in lines)]
    assert not unguided, (
        f"{PIPELINE_SLUG} names {unguided} but no line says when to read them")


# ------------------------------------------------------------- the no-skip rule


def test_nothing_in_this_file_is_allowed_to_skip():
    """Every node here runs, or this node reddens and names what was silenced.

    #4307's review rung read a `pytest.skip` in this file as an advisory against clause 4: a
    guard that exits by skipping is an invariant that stops enforcing while the fleet still
    reads green. The four live-corpus guards are now `assert …, _no_tree(…)`, and this node is
    what keeps them that way — it parses the file rather than grepping it, so the prose above
    that WORDS the word "skip" is not itself an offence, only a call is.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8", errors="replace"))
    funcs = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    assert funcs, "no functions parsed out of this file: the rule became vacuous"

    def skip_calls(fn):
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if name in {"skip", "skip_if", "xfail"}:
                    yield name

    offenders = sorted(fn.name for fn in funcs if any(skip_calls(fn)))
    assert not offenders, (
        f"{offenders} skip: every corpus walk in this file is meant to fail loudly, naming "
        "the path it looked in — see `_no_tree`")
    marked = [f"{fn.name}:{ast.dump(d)[:60]}"
              for fn in funcs for d in fn.decorator_list
              if "skip" in ast.dump(d).lower()]
    assert not marked, f"skip decorator(s) on a corpus node: {marked}"


# ── the reverse direction: main's #4496 nodes, restored ────────────────────────
#
# These six nodes were in `tests/test_skill_sibling_reachability.py` at `ade16dfd` and this
# round's FIRST commit replaced the file wholesale, dropping them — the review rung's
# advisory `:1`, and one of the two halves of the fold this item exists to do. Restored as
# written, because the two directions ask different questions and only one of them is asked
# above: the nodes here ask "is every sibling `SKILL.md` POINTS AT actually on disk, with
# text under its heading?", the nodes above ask "is every file in the folder pointed at?".
# Losing these also orphaned `tests/skill_sibling_reachability.py`, the shipped detector —
# these were its only consumer — and with `scripts/skill_lint.py`'s `SPILL_SAMPLE` excluding
# this skill, the reverse direction was policed by nothing at all. `unrecovered_spans` is
# #4496's answer to skill_lint's 40-line tail heuristic: the only checker that can tell a
# section the fold MOVED from one it TRUNCATED, graded over main's body and the spliced
# folder rather than a sampled tail. They stay UNMARKED (not `live_vault`), as #4496 wrote
# them and as `test_skill_tool_names.py` argues the trade: a guard the gate deselects
# enforces nothing, and a fold is exactly the vault write they exist to catch.

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.skill_sibling_reachability import (  # noqa: E402
    INDEX_BULLET_RE, folder_violations, missing_index_files, pointer_rows,
    publishes_reachability_claim, unreachable)
# `sections` is aliased: two nodes above bind a LOCAL name `sections`, and shadowing the
# ruler these nodes read the folder through is exactly the two-names-for-one-thing this
# corpus keeps filing itself.
from tests.skill_folder import sections as folder_sections, splice_union  # noqa: E402
SKILL_DIR = SKILLS_DIR / "autonomy-data-pipeline"
SKILL = SKILL_DIR / "SKILL.md"

#: A two-section skill with one section folded out, used as the shape the negative
#: controls break. `## Kept` stays in `SKILL.md`; `## Folded` lives in `sibling.md`.
MAIN = """# Index

## Kept

The rule that stayed behind.

## Folded

Full text: `sibling.md` — read before running this step.
"""

SIBLING = """## Kept

Not here.

## Folded

The moved rule: print the denominator or the step did not happen.
"""


def _siblings(main: str, *pairs: tuple[str, str]) -> dict[str, str]:
    return dict(pairs)


def test_the_folded_skill_keeps_every_pointered_section_reachable():
    """The live claim: every `Full text:` pointer resolves to text under its heading.

    Three shapes are one assertion because all three make the same reader blind — a
    sibling that was never written, one that carries the section under a reworded
    heading (`splice_union` joins by title, so the prose lands in a tail append and a
    section-scoped reader never sees it), and a heading left empty. The skill carries 18
    `Full text:` pointers across 9 files, measured 2026-12-04 — #4832 folded the
    `### NEVER pass `--apply`` rationale into `step2-5-denominators.md` and left the 18th
    pointer where the reasoning used to sit, which is the count moving for the reason this
    node exists to notice — so the count assertion below is what stops a fold that deleted
    every pointer reading as a pass.
    """
    assert SKILL.is_file(), f"no {SKILL}: this module polices that file, so it reports"
    violations = folder_violations(SKILL_DIR)
    assert violations == [], (
        "the fold published in the skill's last line is not true of the folder:\n  "
        + "\n  ".join(violations))
    rows = pointer_rows(SKILL.read_text(encoding="utf-8"))
    assert len(rows) == 18, (
        f"the skill carries {len(rows)} `Full text:` pointers, expected 18 as measured "
        "2026-12-04 — a different count means sections moved again, and this "
        "node's silence about a *missing* pointer is the hole to keep shut")


def test_a_pointer_to_a_sibling_that_is_not_in_the_folder_is_named(tmp_path):
    """Non-vacuity, shape one: the file the pointer names does not exist.

    This is the #85 failure class in prose form — a doc naming a file the checkout
    lacks — and without this control the clean live result above would only prove the
    checker never found anything to look at."""
    folder = tmp_path / "folded"
    folder.mkdir()
    (folder / "SKILL.md").write_text(MAIN, encoding="utf-8")
    assert pointer_rows(MAIN) == [("Folded", "sibling.md")], (
        "the fixture stopped being the shape the checker reads")
    problems = unreachable(MAIN, _siblings(MAIN))
    assert problems == ["`sibling.md` named under `Folded` is not in the folder"], problems
    assert folder_violations(folder) == problems, (
        "the disk route disagrees with the pure checker, so the live node above is "
        "grading a different rule than the controls here")


def test_a_relabelled_heading_in_the_sibling_is_named_naming_both_titles():
    """Non-vacuity, shape two: the sibling exists but retitled the section.

    #4192's finding is the reason this is the important control: `splice_union` joins a
    sibling's body to `SKILL.md` only on an exact stripped-title match, so
    `## Folded, rewritten` against `## Folded` puts the prose in the WHOLE-FILE union
    (appended, where a keyword scan still finds it) but not in the section span — every
    section-scoped assertion loses it while every keyword assertion passes. The message
    from `unreachable` must name both titles, because the fix is to re-copy the heading
    line verbatim."""
    moved = SIBLING.replace("## Folded\n", "## Folded, rewritten\n")
    problems = unreachable(MAIN, _siblings(MAIN, ("sibling.md", moved)))
    assert len(problems) == 1, problems
    assert "sibling.md" in problems[0] and "Folded" in problems[0], problems[0]
    assert "Folded, rewritten" in problems[0], (
        f"the message must name the heading the sibling actually carries: {problems[0]}")
    union = splice_union(MAIN, [("sibling.md", moved)])
    assert "The moved rule" in union, (
        "the retitled section's text should survive somewhere in the whole-file union — "
        "that is what makes a keyword assertion pass on a broken fold")
    span = union[union.index("## Folded\n"):]
    span = span[:span.index("\n## ")] if "\n## " in span else span
    assert "The moved rule" not in span, (
        f"a section-scoped reader is supposed to lose a retitled sibling's text; it "
        f"didn't, so this control no longer describes the defect: {span!r}")


def test_a_heading_the_sibling_carries_with_no_text_under_it_is_named():
    """Non-vacuity, shape three: an empty section is a landmark, not the promised text."""
    empty = SIBLING.replace(
        "The moved rule: print the denominator or the step did not happen.", "")
    problems = unreachable(MAIN, _siblings(MAIN, ("sibling.md", empty)))
    assert problems == ["`sibling.md` carries `Folded` with no text under it"], problems


def test_an_index_naming_a_sibling_the_folder_lacks_is_named(tmp_path):
    """The index half: the `Files in this skill` list is an instruction to go read a file.

    A run that obeys the index and finds nothing improvises, which is the behaviour
    #1240 was filed for. The live folder's 11 index bullets and its 11 sibling files
    agree (measured 2026-11-22), so this control is what proves the direction is
    actually enforced rather than trivially satisfied by a folder in agreement."""
    folder = tmp_path / "indexed"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        MAIN + "\n## Files in this skill\n\n- `sibling.md` — the folded rule\n"
               "- `never-written.md` — a rule nobody moved\n", encoding="utf-8")
    assert missing_index_files(MAIN, _siblings(MAIN, ("sibling.md", SIBLING))) == [], (
        "the control's positive arm must hold, or the negative arm proves nothing")
    problems = folder_violations(folder)
    assert any("never-written.md" in p for p in problems), (
        f"an index bullet naming an absent file went unreported: {problems}")


def test_the_fleet_of_skills_that_publish_the_promise_are_all_reachable():
    """Every skill on this box that left a `Full text:` pointer is clean.

    Scoped by the promise, not by the filesystem: `publishes_reachability_claim` is what
    puts a folder inside this loop, so a skill that keeps all its prose in `SKILL.md` is
    not judged by a contract it never signed, and a skill that folds a section tomorrow
    is judged the moment it says so. A sibling the `Files in this skill` index never
    named is PRINTED rather than asserted — the census printed 20 unnamed
    `run-log-*.md` files in `kg-mention-classifier` on 2026-11-22, and those are daily run
    logs, whose growing count is the point of having them, so a rail there is a rail that
    gets disabled.
    """
    claiming, census = _skill_folders()
    assert claiming, (
        "no skill folder carries a `Full text:` pointer line, which means the fold route "
        "this check polices has been un-done everywhere and the check is dead")
    bad = {name: rows for name, rows in
           ((name, folder_violations(path)) for name, path in sorted(claiming.items()))
           if rows}
    assert bad == {}, ("folded skills whose published pointer text is not reachable:\n"
                       + "\n".join(f"  {name}: {rows}" for name, rows in sorted(bad.items())))
    print(f"skills publishing the promise: {len(claiming)}; siblings the index does "
          f"not name (reported, not asserted): {census or 'none'}")


def _skill_folders() -> tuple[dict[str, Path], dict[str, list[str]]]:
    """`(name -> folder)` for the skills that publish the promise, plus the unnamed census."""
    claiming: dict[str, Path] = {}
    census: dict[str, list[str]] = {}
    for folder in sorted(p for p in SKILLS_DIR.iterdir() if (p / "SKILL.md").is_file()):
        main = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        named = set(INDEX_BULLET_RE.findall(main)) | {
            name for _title, name in pointer_rows(main)}
        unlisted = sorted(p.name for p in folder.glob("*.md")
                          if p.name != "SKILL.md" and p.name not in named)
        if unlisted:
            census[folder.name] = unlisted
        if publishes_reachability_claim(main):
            claiming[folder.name] = folder
    return claiming, census


# ── #4829: the two nightly writers' tails folded to a reachable sibling ──────────
#: Both writers append their own guardrails to themselves every night, and both bodies
#: sit past `vault_round.SKILL_BODY_CHAR_CAP = 12_000`, where
#: `skill_contract_findings` refuses any landing that GROWS an over-cap body
#: (`new_body > CAP and new_body > old_body`). So the only direction prose can move in
#: those files is out, and #4829 moved the two tails that had accreted furthest:
#:
#: * `nightly-reflection-config/SKILL.md` — `## Guardrails` from line 316 to EOF,
#:   58,457 bytes of a 78,348-byte file, into `guardrails.md`;
#: * `nightly-reflection-knowledge-write/SKILL.md` — `## Step 2.5: Memory-index
#:   pre-flight` at line 84, 3,148 bytes of a 32,789-byte file, into
#:   `step-2-5-memory-index-preflight.md`.
#:
#: The shas below are the two vault commits that did it, one per skill, each holding that
#: file's fold and its pointer together. They are recorded so the verbatim comparison
#: reads two IMMUTABLE blobs (`<sha>^:SKILL.md` against `<sha>:<sibling>`): the sibling is
#: the file the nightly appends to next, so a byte comparison against the working tree
#: would be the #2173 failure this corpus keeps naming — red the morning after, for a
#: write that was allowed. What stays live-checked is what must stay true: the body's
#: pointer, the index, and the rules that have to be reachable from the folder.
CFG_FOLD = "ade619f91"
KW_FOLD = "a4adb6ff2"

CFG_SKILL, CFG_GUARDRAILS = "nightly-reflection-config", "guardrails.md"
KW_SKILL, KW_PREFLIGHT = "nightly-reflection-knowledge-write", \
    "step-2-5-memory-index-preflight.md"
KW_PREFLIGHT_HEADING = ("## Step 2.5: Memory-index pre-flight — BEFORE the Step 3 "
                        "commit (#2173)")


def _vault_show(rev_and_path: str) -> str:
    """`git -C ~/obsidian show <rev:path>`'s stdout, failing by naming the command."""
    shown = subprocess.run(["git", "-C", str(VAULT), "show", rev_and_path],
                           capture_output=True, text=True, timeout=60)
    assert shown.returncode == 0, (
        f"`git -C {VAULT} show {rev_and_path}` failed: {shown.stderr[:160]} — a fold sha "
        "whose blobs cannot be read makes the verbatim claim uncheckable, so re-measure "
        "the fold commit and re-record it rather than dropping the assertion")
    return shown.stdout


def _after_front_matter(text: str) -> str:
    """`text` past a leading `---` block, with the blank line that follows it removed.

    The shape is what a skill sibling looks like once house front matter is added: the
    moved section, untouched, from its own heading to EOF.
    """
    if not text.startswith("---"):
        return text
    end = text.find("\n---\n", 3)
    assert end != -1, "front matter never closes"
    return text[end + 5:].lstrip("\n")


def _fold_sha(sha: str, what: str) -> str:
    assert len(sha) >= 7 and all(c in "0123456789abcdef" for c in sha), (
        f"{what}'s vault fold commit is not recorded here (recorded: {sha!r}); the "
        "verbatim arm of this node reads it out of vault history")
    return sha


def _normalized(text: str) -> str:
    """Lower-cased, emphasis stripped, every run of whitespace collapsed to one space."""
    return " ".join(text.replace("**", "").lower().split())


def _blocks_naming(text: str, needle: str) -> list[str]:
    """Every list item or paragraph of `text` that mentions `needle`, continuation joined.

    A skill's prose is hard-wrapped at ~80 columns — the `## Files in this skill` bullets
    in this very corpus are — so the sentence saying WHEN to read a sibling normally lands
    two or three lines below the line that names its stem. Matching on one physical line
    would grade a pointer that says exactly the right thing as a filename with no
    instruction, which is why `tests/test_config_edit_guard.py` joins bullets before it
    matches too. A block runs from the matching line to the first blank line, the next
    list item, or the next heading.
    """
    lines = text.split("\n")
    blocks = []
    for i, line in enumerate(lines):
        if needle not in line:
            continue
        end = i + 1
        while end < len(lines) and lines[end].strip():
            nxt = lines[end]
            if nxt.startswith("#") or re.match(r"^\s*(?:[-*]|\d+\.)\s", nxt):
                break
            end += 1
        blocks.append(" ".join(lines[i:end]))
    return blocks


def test_the_config_guardrails_fold_moved_the_tail_verbatim_into_a_sibling():
    """#4829 clauses 1 and 3: config's guardrail tail left the body and arrived whole.

    `## Guardrails` must not start a line in `SKILL.md` any more — the section that spent
    58,457 bytes at the end of a writer's file, where every nightly append landed, is the
    section this fold moved. `guardrails.md` holds it with NO title stub above it: its
    first heading is the moved heading itself, which is what keeps the heading from
    existing twice in the folder (#4307's precedent folded with a stub; #4829 ruled
    against one here, and the rule that made a stub mandatory is
    `PIPELINE_MAP_HEADINGS` above, scoped to `autonomy-data-pipeline` and pointing the
    other way).

    The byte comparison is between two vault blobs, not a blob and the live file, for the
    reason in the constant above: `guardrails.md` is exactly the file the next #40 run
    appends to.
    """
    sha = _fold_sha(CFG_FOLD, CFG_SKILL)
    folder = SKILLS_DIR / CFG_SKILL
    main = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    assert not any(line.startswith("## Guardrails") for line in main.split("\n")), (
        "`SKILL.md` starts a `## Guardrails` heading again, which is the re-accretion "
        "this fold exists to stop — the section belongs in guardrails.md")

    blocks = _blocks_naming(main, CFG_GUARDRAILS)
    assert blocks, "the body never names the sibling, so no run of it is sent there"
    assert any(re.search(r"\bread\b", _normalized(b)) for b in blocks), (
        "no block naming the sibling states when to read it, so the pointer is a "
        "filename and not an instruction: " + blocks[0][:140])

    sibling = _after_front_matter((folder / CFG_GUARDRAILS).read_text(
        encoding="utf-8", errors="replace"))
    assert sibling.startswith("## Guardrails\n"), (
        "the sibling's first heading is not the moved `## Guardrails` heading — a title "
        "stub or a reworded heading is a second copy of the section's name")

    before = _after_front_matter(_vault_show(f"{sha}^:skills/{CFG_SKILL}/SKILL.md"))
    moved = before[before.index("## Guardrails"):]
    at_fold = _after_front_matter(_vault_show(f"{sha}:skills/{CFG_SKILL}/{CFG_GUARDRAILS}"))
    assert at_fold == moved, (
        f"the fold did not move the tail byte-identically: {len(moved)} bytes of "
        f"`SKILL.md` at {sha}^ against {len(at_fold)} bytes of {CFG_GUARDRAILS} at {sha}")
    assert moved in sibling, (
        "the tail that moved out of `SKILL.md` is no longer verbatim in the sibling — a "
        "later edit rewrote it, and the fold's verbatim claim needs re-measuring")


def test_the_config_body_sends_the_run_to_the_sibling_before_it_changes_anything():
    """#4829 clause 2: the index orders the read, and new guardrails go into the sibling.

    Two properties, both about what a #40 run is told to do, because a folded section the
    run never reads is a guardrail that silently stopped applying:

    * `## Files in this skill` indexes `guardrails.md`, and `## Data Load` orders the run
      to read it before Phase 1 applies anything — the section order is the sequence the
      job follows, so `Data Load` has to sit above `Phase 1` for the ordering to mean
      anything.
    * Both the index bullet and the Data Load item say a guardrail this run learns is
      appended to the SIBLING, and name `SKILL_BODY_CHAR_CAP` as the reason. Without that
      sentence the nightly does what it has always done and appends to `SKILL.md`, where
      the landing gate refuses the growth — the shed would re-accrete the next night and
      the job would be rail'd again, which is the outcome #4663's owed-check named.

    The reason is only true while the body is still over the cap, so that is asserted too,
    measured with the gate's own ruler rather than a copy of its expression.
    """
    folder = SKILLS_DIR / CFG_SKILL
    main = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    spans = {title: (body_start, body_end)
             for title, _line, body_start, body_end in folder_sections(main)}
    files_index = main[slice(*spans["Files in this skill"])]
    assert CFG_GUARDRAILS in files_index, (
        "the `Files in this skill` index does not list the sibling: an index that names "
        "some files and not others is the instruction a run follows selectively")
    data_load = main[slice(*spans["Data Load"])]
    assert f"skills/{CFG_SKILL}/{CFG_GUARDRAILS}" in data_load, (
        "`## Data Load` never orders the sibling to be read")
    assert "before applying any change" in data_load, (
        "the Data Load item reads the guardrails without saying they precede the applying")
    assert spans["Data Load"][1] <= spans["Phase 1: Config Improvements"][0], (
        "`## Data Load` no longer precedes `## Phase 1`, so its ordering is prose and not "
        "a sequence")

    norm = _normalized(main)
    assert "appended to that file" in norm, (
        "nothing in the body tells the run where a NEW guardrail goes; the sibling is "
        "read-only to a job that was never told")
    assert "skill_body_char_cap" in norm, (
        "the pointer states the destination without its reason, so the next author "
        "'tidies' the guardrails back into SKILL.md")
    from scripts.automod import vault_round as V
    body_chars = V._skill_desc_and_body(main)[1]
    assert body_chars > V.SKILL_BODY_CHAR_CAP, (
        f"the body is {body_chars} chars, under the {V.SKILL_BODY_CHAR_CAP} cap the "
        "pointer cites as its reason — rewrite the pointer's reason to the true one "
        "(growth still refuses once the body is over the cap again), do not delete it")


def test_the_knowledge_write_step_2_5_fold_left_its_pointer_above_the_commit_step():
    """#4829 clause 4: §Step 2.5 moved, the pointer stayed where the gate needs it.

    The step exists to stop the Step 3 commit, so what must survive the move is the
    READING ORDER: the body's pointer sits above `## Step 3: Commit`, and the step's text
    is verbatim in the sibling the pointer names. Two things stay in the body, pinned
    here because both are easy to lose to a fold aimed at the heading below them:
    `### 2a. USER.md Updates` and its `NRS_PROBE_BODY_BUDGET = 17,000` bound bullet, which
    belongs to 2a and not to the pre-flight.

    As in the config node, the byte comparison is between the two blobs the fold commit
    wrote; the live sibling is checked for the heading and for the rules that have to be
    reachable from the folder.
    """
    sha = _fold_sha(KW_FOLD, KW_SKILL)
    folder = SKILLS_DIR / KW_SKILL
    main = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    assert KW_PREFLIGHT_HEADING not in [ln for ln in main.split("\n")], (
        "`SKILL.md` starts the `## Step 2.5: Memory-index pre-flight` heading again")
    assert "## Step 3: Commit" in main, (
        "the commit step this step gates is gone, so the ordering below proves nothing")
    assert main.index(KW_PREFLIGHT) < main.index("## Step 3: Commit"), (
        "the pointer to the pre-flight sits after the commit step it exists to gate")
    for stayed in ("### 2a. USER.md Updates", "NRS_PROBE_BODY_BUDGET = 17,000"):
        assert stayed in main, f"{stayed} belongs to `### 2a` and had to stay in the body"

    kw_spans = {title: (body_start, body_end)
                for title, _line, body_start, body_end in folder_sections(main)}
    files_index = main[slice(*kw_spans["Files in this skill"])]
    assert KW_PREFLIGHT in files_index, (
        "the sibling is not in `## Files in this skill`, so the run that follows the "
        "index never learns the pre-flight moved")
    norm = _normalized(main)
    assert "goes into that file" in norm and "skill_body_char_cap" in norm, (
        "the body does not tell the next writer that a new pre-flight rule goes into the "
        "sibling, and why: the append that 'helpfully' lands in SKILL.md is refused")

    sibling = _after_front_matter((folder / KW_PREFLIGHT).read_text(
        encoding="utf-8", errors="replace"))
    assert sibling.startswith(KW_PREFLIGHT_HEADING + "\n"), (
        "the sibling's first heading is not the moved `## Step 2.5` heading itself")
    before = _after_front_matter(_vault_show(f"{sha}^:skills/{KW_SKILL}/SKILL.md"))
    start = before.index(KW_PREFLIGHT_HEADING)
    moved = before[start:before.index("## Step 3: Commit", start)].rstrip("\n") + "\n"
    at_fold = _after_front_matter(_vault_show(f"{sha}:skills/{KW_SKILL}/{KW_PREFLIGHT}"))
    assert at_fold == moved, (
        f"the fold did not move the section byte-identically: {len(moved)} bytes at "
        f"{sha}^ against {len(at_fold)} bytes of {KW_PREFLIGHT} at {sha}")
    assert moved in sibling, (
        "the pre-flight text that moved out of `SKILL.md` is no longer verbatim in the "
        "sibling — a later edit rewrote it, and the fold's verbatim claim needs "
        "re-measuring")
    for rule in ("scripts/memory/validate_memory_index.py --mode full", '"ok": false',
                 "FORBIDDEN", "2026-10-04", "~/lloyd/tests/", "BYTE-IDENTICAL",
                 "lloyd/memory/<slug>.md"):
        assert rule in sibling, (
            f"the sibling lost `{rule}`, which the run is told to obey by pointer alone")


# ---------------------------------------------------------------------------
# #4841 — the `nightly-reflection-signals` probe section measured against the rotation
# bound it prints inside itself.
#
# The bound has been printed since well before this round and measured by no code anywhere:
# at this round's base the only repo lines naming `NRS_PROBE_BODY_BUDGET` are the two string
# assertions in `test_the_knowledge_write_step_2_5_fold_left_its_pointer_above_the_commit_step`
# above (`for stayed in (…, "NRS_PROBE_BODY_BUDGET = …")`), which prove a bullet SURVIVED a
# fold. A number that survives is not a number that is compared. Run over vault history with
# the reading this module re-runs below, the section stood at 29,695 of a 30,000 bound at vault
# `ff7c74a96` (2026-11-28, 305 bytes of room) and at 29,638 at `d05f2b820` (2026-12-02, 362 of
# room), and nothing in this repo ever printed either ratio. The re-anchor to the present
# number is `3875cac1f`, whose parent `9397889ee` measures 20,738 under this same reading — the
# figure the bullet itself records for that day, which is the check that the convention below
# is the skill's own and not one this node picked. Today's room is 882 bytes, so the next
# full-text append crosses the bound and only the skill's own rotation rule stands between
# that and an over-budget section.
#
# UNMARKED, like the corpus leg this module opens with and for the same reason recorded at
# its docstring and at `test_the_twelve_thousand_ceiling…`'s comment: the gate runs
# `-m "not live_vault and not fault_injection"`, so a `live_vault` marker here would deselect
# the one node that can tell a fold round it just broke the bound. Its synthetic partner
# carries the failure half, so the invariant is seen to fail without editing a live skill —
# the same live-leg/synthetic-leg pairing the rest of this module uses.

NRS_SLUG = "nightly-reflection-signals"
NRS_SKILL = SKILLS_DIR / NRS_SLUG / "SKILL.md"
#: The region's two anchors, matched at LINE START only. The region contains the awk
#: one-liner quoted above, and that one line carries both of these anchors as regex text —
#: so a reader using `text.index(anchor)` ends the region inside it and reports 1,676 bytes —
#: a tenth of the section's real 16,118, and so green under any bound this section has ever
#: carried, including the 13,937 floor its bullet names. That is probe 19(d)'s class firing on
#: the budget surface itself.
NRS_PROBE_HEADING = "### Probes a report sentence may not skip"
NRS_PROBE_END = "Write the structured signal report"
#: The bound's own bullet, thousands separators optional. Parsed out of the region rather
#: than written here, so editing the bullet moves the threshold this node applies and there
#: is no second copy of the number to go stale.
NRS_BOUND_BULLET = re.compile(r"NRS_PROBE_BODY_BUDGET\s*=\s*([\d,]+)")
#: The skill's published one-liner, assembled from the two anchors above so the instrument
#: and this node cannot drift apart in the one thing they both have to agree on.
NRS_AWK_PROGRAM = ("f{if(/^" + NRS_PROBE_END + "/)exit; print} /^"
                   + NRS_PROBE_HEADING + "/{f=1}")


def _probe_region_bytes(skill_md: Path) -> tuple[int, int]:
    """The probe region's size and the bound its own bullet states, as `(bytes, bound)`.

    Bytes, not characters; the heading line excluded, the end-anchor line excluded; each
    counted line carrying its own newline. That is the skill's own `awk … | wc -c` reading,
    which this re-runs through `awk` and must agree with byte for byte — see
    `test_the_probe_section_measures_itself_against_its_own_printed_rotation_bound` for the
    full convention and the spread it rules out.

    Every absence fails by naming what is missing, because every one of them has a quiet
    reading: no start anchor or no end anchor means no region at all, more than one
    line-start end anchor means the region ends at the first of them (the one shortening of
    the measure that could read as under budget), and a region with no bound bullet in it is
    a section that moved out from under its own number.
    """
    start_needle = NRS_PROBE_HEADING.encode("utf-8")
    end_needle = NRS_PROBE_END.encode("utf-8")
    lines = skill_md.read_bytes().split(b"\n")
    starts = [i for i, ln in enumerate(lines) if ln.startswith(start_needle)]
    assert starts, (
        f"`{skill_md}` has no line beginning `{NRS_PROBE_HEADING}`, so the region the "
        "`NRS_PROBE_BODY_BUDGET` bullet bounds cannot be found and the bound is prose")
    ends = [i for i in range(starts[0] + 1, len(lines)) if lines[i].startswith(end_needle)]
    assert ends, (
        f"`{skill_md}` has no line beginning `{NRS_PROBE_END}` after the probe heading: "
        "without an end the measure would run to EOF, and a section's length is not its "
        "length-to-EOF")
    assert len(ends) == 1, (
        f"`{skill_md}` begins `{NRS_PROBE_END}` on {len(ends)} lines after the heading, so "
        "the region's extent is ambiguous and the measure would take the shortest of them")
    region = lines[starts[0] + 1:ends[0]]
    measured = sum(len(ln) + 1 for ln in region)

    region_text = "\n".join(ln.decode("utf-8", "replace") for ln in region)
    bullets = NRS_BOUND_BULLET.findall(region_text)
    assert bullets, (
        f"the {measured}-byte region of `{skill_md}` between its two anchors carries no "
        "`NRS_PROBE_BODY_BUDGET = <N>` bullet, so there is nothing left to compare it "
        "against — the bound moved out of the section it bounds")
    bound = int(bullets[0].replace(",", ""))

    try:
        instrument = subprocess.run(["awk", NRS_AWK_PROGRAM, str(skill_md)],
                                    capture_output=True, timeout=60)
    except FileNotFoundError:
        raise AssertionError(
            "`awk` is not on PATH, so the section's published instrument could not be "
            "re-run and this measure has nothing to be checked against") from None
    assert instrument.returncode == 0, (
        f"`awk {NRS_AWK_PROGRAM} {skill_md}` exited {instrument.returncode}: "
        f"{instrument.stderr[:160]!r} — the skill's one-liner and this node are meant to "
        "fail together, and an awk that cannot read the file prints 0 to a `wc -c` and "
        "reads as far under budget")
    printed = len(instrument.stdout)
    assert printed == measured, (
        f"this node counts {measured} bytes where the skill's own `awk … | wc -c` "
        f"instrument prints {printed}: the two ways of reading the region disagree, and "
        "the disagreement is exactly the byte-vs-character / heading-in-or-out spread")
    return measured, bound


def _assert_within_rotation_bound(skill_md: Path) -> tuple[int, int]:
    """Fail printing both counts when the region is over the bound its bullet states."""
    measured, bound = _probe_region_bytes(skill_md)
    assert measured <= bound, (
        f"the `{NRS_SLUG}` probe region is {measured} bytes against the "
        f"`NRS_PROBE_BODY_BUDGET = {bound}` bullet printed inside it: rotate the oldest "
        "entries out to `probes-archive.md` verbatim, in the order they were written, as "
        "the section's own rule orders — do not raise the bound to meet the text")
    return measured, bound


def test_the_probe_section_measures_itself_against_its_own_printed_rotation_bound():
    """#4841: `nightly-reflection-signals`'s probe region is measured against its own bound.

    THE CONVENTION, pinned here because four readings of the same region on the same day sit
    447 bytes apart against a bound with 882 bytes of room: BYTES, not characters; the
    `### Probes a report sentence may not skip` heading line EXCLUDED; the `Write the
    structured signal report` line EXCLUDED; every counted line carrying its own newline.
    Measured 2026-12-04 over the live skill, all four ways, same file:
    **16,118** bytes this way (the number the skill's own `awk … | wc -c` one-liner prints,
    and the number this node re-runs and is required to match byte for byte), 16,421 with
    the heading included, 15,974 counting characters instead of bytes, 16,277 doing both.
    The heading is out because that is what the published command does — awk's `f{…}` runs
    before `{f=1}` on the matching line — even though the section's prose introduces the
    measure as running "from the heading above". Reconciling that prose with the command is
    a vault edit and out of this node's scope; the node follows the command, and says so.

    The bound is not written here. It is read out of the `NRS_PROBE_BODY_BUDGET = <N>`
    bullet that sits INSIDE the region, separators stripped, so lowering the bullet lowers
    what this node accepts and raising it raises what this node accepts, and there is no
    second copy of the number in this repo to rot. Reading it from inside the region is also
    what makes a folded-empty section loud rather than green: a region with no bullet in it
    fails by saying the bound moved out of the section it bounds.
    """
    _assert_within_rotation_bound(NRS_SKILL)


def test_the_bound_moves_with_its_bullet_and_the_region_end_is_a_line_start(tmp_path):
    """The failure half of the node above, over a crafted skill so no live file is touched.

    Four things the live leg cannot show by itself, each of which is a way the live leg
    could read green while enforcing nothing:

    * a bound the node does not READ: the same region passes under a bullet raised above it
      and fails under one lowered below it, so the bullet is the threshold;
    * a separator the node does not strip: the crafted bullet is written with a comma, so
      `1,350`-style text has to parse to a number;
    * the early stop: the crafted region carries a line that quotes BOTH anchors mid-line,
      the shape of the skill's own published command, and the bound is set above what a
      `text.index` reader measures by stopping inside that line and below what the whole
      region measures — so a substring reader passes and only a line-start reader fails;
    * an anchor that moved: dropping either one fails by naming it, instead of measuring
      nothing and calling that under budget.
    """
    heading = NRS_PROBE_HEADING
    end = NRS_PROBE_END
    fence = ("Measure with `awk 'f{if(/^" + end + "/)exit; print} /^" + heading
             + "/{f=1}' ~/obsidian/skills/" + NRS_SLUG + "/SKILL.md | wc -c` — leave "
             "stderr unredirected while you do.")
    filler = [f"Probe entry {i}: the false claim, the artefact that caught it, and the "
              "command that re-runs the check rather than inheriting the figure."
              for i in range(35)]

    #: Below this a `{n:,}` renders with no comma, and the separator arm of the parse would
    #: go untested.
    SEPARATOR_FLOOR = 1_000

    def bullet(bound: int) -> str:
        return f"**Rotation bound: `NRS_PROBE_BODY_BUDGET = {bound:,}` chars**"

    def region_bytes(bound: int) -> int:
        """The crafted region's size once `bound` is rendered into its bullet."""
        return len(("\n".join([bullet(bound), fence] + filler) + "\n").encode("utf-8"))

    def early_stop_bytes(bound: int) -> int:
        """What a reader who stopped at the fence's mid-line copy of the anchor measures."""
        return len((bullet(bound) + "\n").encode("utf-8"))

    def crafted(bound: int, *, keep_heading: bool = True, keep_end: bool = True) -> Path:
        """A skill whose region is the bullet, the fence and `filler`, under `bound`."""
        lines = ([heading] if keep_heading else []) + [bullet(bound), fence] + filler
        lines += [end] if keep_end else []
        path = tmp_path / f"SKILL-{bound}-{keep_heading}-{keep_end}.md"
        path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
        return path

    # The bound that straddles the trap is derived from the floor, and only stays comparable
    # to `region_bytes(SEPARATOR_FLOOR)` while it renders the same width.
    straddle = (region_bytes(SEPARATOR_FLOOR) + early_stop_bytes(SEPARATOR_FLOOR)) // 2
    assert straddle >= SEPARATOR_FLOOR, (
        f"a crafted region of {region_bytes(SEPARATOR_FLOOR)} bytes cannot be bounded above "
        f"the separator floor {SEPARATOR_FLOOR}: widen `filler` or the comma goes untested")
    assert len(f"{straddle:,}") == len(f"{SEPARATOR_FLOOR:,}"), (
        f"the straddling bound {straddle} renders wider than the floor it was derived from, "
        "so `region_bytes` and the crafted file no longer agree on one length")
    full, early = region_bytes(straddle), early_stop_bytes(straddle)
    assert early < straddle < full, (
        f"bound {straddle} does not fall between the early stop {early} and the whole "
        "region " + str(full) + ": this control would pass for a reader who stopped at the "
        "mid-line copy of the anchors, which is the whole point of it")

    # a. The trap: the bound sits over what an early stop would measure and under the real
    #    region, so only a line-start reader can be the one that fails — and the failure has
    #    to print both numbers, plainly, for whoever reads it next.
    with pytest.raises(AssertionError) as over:
        _assert_within_rotation_bound(crafted(straddle))
    assert f"NRS_PROBE_BODY_BUDGET = {straddle}" in str(over.value), (
        f"the bound was not reported as the plain number the bullet takes back "
        f"(expected `{straddle}`): {over.value}")
    assert f"is {full} bytes" in str(over.value), (
        f"the failure did not print the measured count {full} as `wc -c` prints it: "
        f"{over.value}")

    # b. The same region, one byte of room: green. The threshold is the bullet, nothing else.
    raised = full + 1
    assert region_bytes(raised) == full, (
        f"raising the bullet to {raised} changed the region's own length, so the two runs "
        "below are not the same region against two thresholds")
    measured, bound = _assert_within_rotation_bound(crafted(raised))
    assert (measured, bound) == (full, raised), (
        f"crafted region read as {measured}/{bound}, expected {full}/{raised} — the "
        "comma-stripped parse or the line-start span is not what this file says")

    # c. An anchor that moved fails by naming itself, not by measuring nothing.
    with pytest.raises(AssertionError) as no_head:
        _probe_region_bytes(crafted(raised, keep_heading=False))
    assert heading in str(no_head.value), (
        "a region with no start anchor failed without naming the heading it looked for: "
        + str(no_head.value))
    with pytest.raises(AssertionError) as no_end:
        _probe_region_bytes(crafted(raised, keep_end=False))
    assert end in str(no_end.value), (
        "a region with no end anchor failed without naming the line it looked for: "
        + str(no_end.value))

# ---------------------------------------------------------------------------
# #4880 — the residue OUTSIDE the probe section, against the ceiling it now prints.
#
# The region leg above bounds the probe section alone, and everything else in that same body had no
# published number anywhere: `git grep -n NRS_NONPROBE_BODY_BUDGET` returned 0 lines at this round's
# base. Two instruments that look like coverage miss it structurally. `record_char_cap_crossings`
# fires only on the crossing `prev_body_chars <= 12_000 < latest` (`scripts/skill_lint.py:4047-48`),
# so a body that has sat near 77,000 for months can never cross the cap again. Its store
# `~/lloyd-data/skill-lint/char-cap-crossings.jsonl` moves in both directions:
# `record_char_cap_crossings` appends a row at every census crossing and, on each append, drops the
# rows older than `CROSSING_MAX_AGE_DAYS` (90 days; `CROSSING_MAX_ROWS` caps the file at 500). So the
# evidence is the commands and their dated output, not a figure. Measured 2026-12-14T00:14Z:
# `wc -l -c < ~/lloyd-data/skill-lint/char-cap-crossings.jsonl` -> `4 1140` (rows, then bytes), and
# `grep -c nightly-reflection-signals ~/lloyd-data/skill-lint/char-cap-crossings.jsonl` -> `0`,
# newest row `"at": "2026-12-12T01:06:31"`. Four rows, none of them this skill, and the count moves:
# a row lands on every census crossing by any skill, so a number written here is stale from the next
# one onward and only the commands above can be re-run. (Exit 1
# on the grep is what a zero count prints, not a failed check.) And the door the growth arrives by
# is the uncapped one:
# `grep -c SKILL_BODY_CHAR_CAP scripts/util/vault-commit.sh` -> 0, whose six rungs are the sqlite
# sidecar, skill-timezone, ledger-strand, orphan-topic, bench-assertion and autonomy-status checks.
# Vault `7e0498a2e26553b3c028fdd431b896143040c569` ("nightly: knowledge write 2026-12-03", author
# `lloyd-nightly-reflection-knowledge-write`) grew this body 75,993 -> 77,461 = **+1,468** straight
# through it: the second-door asymmetry of #2468/#3870, in the size dimension.
#
# The ceiling therefore lives in the prose as `NRS_NONPROBE_BODY_BUDGET`, and this node is what makes
# it a check rather than a sentence — the same reason `_assert_within_rotation_bound` exists. Both
# sides read the ONE instrument the bullet names, neither invented here: the body in CHARACTERS as
# `scripts.skill_lint.parse_frontmatter` returns it (the ruler
# `test_the_twelve_thousand_ceiling_and_the_uncapped_splice_are_both_intact` pins at 12,000), and the
# region in BYTES as `_probe_region_bytes` measures it with the skill's own `awk … | wc -c` program.
# Mixed units and all — that is the reading the skill publishes, so that is the reading enforced.
#
# UNMARKED, like the region leg and for the reason its comment records: the gate runs
# `-m "not live_vault and not fault_injection"`, so a marker here would deselect the one node that can
# tell a nightly append it just broke the ceiling. The synthetic partner below carries the failure
# half, so no live skill is ever damaged to prove the ceiling bites.
NRS_NONPROBE_BOUND_BULLET = re.compile(r"NRS_NONPROBE_BODY_BUDGET\s*=\s*([\d,]+)")
#: The bullet's opening, and why it sits ABOVE the region's start anchor: a bound printed INSIDE the
#: section it measures would be subtracted as part of the region it bounds, and would spend that
#: section's own 882 bytes of room on the sentence that bounds the rest of the file.
NRS_NONPROBE_BULLET_HEAD = "**Non-probe body budget:"


def _nonprobe_budget(skill_md: Path) -> tuple[int, int, int]:
    """`(budget, body_chars, region_bytes)` for one copy of the skill.

    The budget is PARSED from the bullet, never restated here, and held to exactly one publication
    site — a number written twice is a number that gets edited in one place and read as a passing
    check in the other. Each absence fails by naming itself, because each has a quiet reading: no
    bullet leaves the residue unbounded, two bullets leave this node enforcing the wrong copy, and a
    bullet inside the region is subtracted from the thing it bounds.
    """
    text = skill_md.read_text(encoding="utf-8", errors="replace")
    lines = text.split("\n")
    hits = [i for i, ln in enumerate(lines) if NRS_NONPROBE_BOUND_BULLET.search(ln)]
    assert hits, (
        f"`{skill_md}` publishes no `NRS_NONPROBE_BODY_BUDGET = <N>` bullet, so that body's residue "
        "outside the probe section has no ceiling and there is nothing to compare it against")
    assert len(hits) == 1, (
        f"`{skill_md}` publishes `NRS_NONPROBE_BODY_BUDGET` on {len(hits)} lines ({hits[:4]}), so "
        "two copies of the number exist and only one of them is the check this node applies")
    assert lines[hits[0]].startswith(NRS_NONPROBE_BULLET_HEAD), (
        f"`{skill_md}`:{hits[0] + 1} carries the number but does not open with "
        f"`{NRS_NONPROBE_BULLET_HEAD}`: the bullet's shape is the publication site, the same way the "
        "region leg's bound bullet is")
    region_start = [i for i, ln in enumerate(lines) if ln.startswith(NRS_PROBE_HEADING)]
    assert region_start, (
        f"`{skill_md}` has no line beginning `{NRS_PROBE_HEADING}`, so there is no region to "
        "subtract and the residue this budget bounds is undefined")
    assert hits[0] < region_start[0], (
        f"`{skill_md}`:{hits[0] + 1} puts the non-probe budget INSIDE the probe region, which begins "
        f"at :{region_start[0] + 1}: it would be subtracted as part of the region it bounds, and "
        "would spend that section's own room on the sentence bounding the rest")

    budget = int(NRS_NONPROBE_BOUND_BULLET.search(lines[hits[0]]).group(1).replace(",", ""))
    body = len(parse_frontmatter(text)[1])
    region, _region_bound = _probe_region_bytes(skill_md)
    return budget, body, region


#: How far BELOW the parsed budget the synthetic ratchet node parks its control copy. This figure is
#: the whole of that node's trip point, and it is written down rather than read off the live file,
#: because both of its arms resolve on `residue + n > budget`: a control copy borrowed from the live
#: text therefore puts the ceiling wherever the tree happens to sit. Measured on 2026-12-06, with the
#: live residue at 60,961 against `NRS_NONPROBE_BODY_BUDGET = 62,000` — 1,039 chars of room — that
#: left the arms green only inside a window nobody owns: a fold of 461 characters moved the "+1,500
#: must trip" arm to the clearing side, where the node reported the ceiling "is not a ratchet any
#: more" about a tree whose ceiling was intact, and one ordinary nightly paragraph (the appended
#: incident block measured at +940, under the live leg's own room) moved the "+200 must clear" arm to
#: the tripping side. At this slack both published sizes land where they are published to land at any
#: headroom: +200 finishes 800 under the budget, +1,500 finishes 500 over it.
NRS_NONPROBE_CONTROL_SLACK = 1_000

#: Body text for a tmp copy of the skill, used to lengthen a copy that sits under its target residue.
#: It ends with a real character before its newline because `parse_frontmatter` hands the body over
#: `.strip()`ed, so a trailing whitespace run is not counted at all: padding cut at a space, or padded
#: at its end, measures SHORTER than the characters it added — nine trailing spaces measured +1,491
#: against a 1,500-char append — and a copy built that way has a residue that is not the figure its
#: builder named.
NRS_SYNTH_BODY_LINE = ("# Synthetic body text outside the probe section, for the non-probe ratchet "
                       "legs (#4947).\n")

#: The legs' append: exactly 100 characters, so 15 copies of it are exactly the +1,500 the published
#: ceiling exists to refuse (`7e0498a2e` was +1,468) and 2 are exactly the +200 it has to admit.
NRS_NONPROBE_APPEND_LINE = ("# Ceiling probe — prose appended outside the probe section to measure "
                            "this ratchet exactly (#4880).\n")


def _body_pad(chars: int) -> str:
    """Exactly `chars` of body text, ending on a character the body ruler counts.

    `NRS_SYNTH_BODY_LINE` repeated and cut to length would land on whitespace about half the time, and
    the caller's whole point is that the copy measures what it was built to measure — so the cut tail
    is closed with dots. Length is what the caller works in, never a line count, because the leg sizes
    this feeds are characters.
    """
    assert chars >= 1, chars
    block = (NRS_SYNTH_BODY_LINE * (chars // len(NRS_SYNTH_BODY_LINE) + 2))[:chars].rstrip()
    return block + "." * (chars - len(block))


def _body_floor(skill_md: Path) -> int:
    """Characters of `skill_md` up to and including its probe region's end-anchor line.

    Everything at or after this offset is dated prose after the region, and it is the only text a copy
    may lose: `NRS_PROBE_END` has to stay a single line-start occurrence after the heading
    (`_probe_region_bytes` asserts exactly one) and the region's own byte count has to stay put,
    because the residue this budget bounds is body − region — a copy that trimmed a line out of the
    region would report a BIGGER residue for exactly the body it was trimmed from, which is the
    inversion the whole measurement exists to avoid. The section's own rotation rule already treats
    everything after the anchor as movable text.
    """
    lines = skill_md.read_text(encoding="utf-8").split("\n")
    starts = [i for i, ln in enumerate(lines) if ln.startswith(NRS_PROBE_HEADING)]
    assert starts, (
        f"`{skill_md}` has no line beginning `{NRS_PROBE_HEADING}`, so there is no region to keep "
        "whole and no offset below which a copy may be trimmed")
    ends = [i for i in range(starts[0] + 1, len(lines)) if lines[i].startswith(NRS_PROBE_END)]
    assert len(ends) == 1, (
        f"`{skill_md}` begins `{NRS_PROBE_END}` on {len(ends)} lines after its probe heading, so the "
        "offset below which a copy may be trimmed is ambiguous — and the reading that would shorten "
        "the measure is the shortest of them")
    return sum(len(ln) + 1 for ln in lines[: ends[0] + 1])


def _nonprobe_copy_at_slack(source: Path, dst: Path, slack: int) -> tuple[int, int, int]:
    """Copy `source` to `dst`, sized below the probe region until its residue is `budget − slack`.

    This is the trip point of the ratchet node, taken out of the live file's hands and made arithmetic.
    Both directions are implemented because a one-way builder is only half independent of the live
    headroom it is meant to replace: a body that has GROWN past the target has to be trimmed, and one
    that has been FOLDED below it has to be padded — and measured at filing, the live residue (60,961)
    already sat 39 characters BELOW `budget − 1,000`, so a trim-only builder would have red on exactly
    the nightly fold this item is about. A negative `slack` puts a copy over the budget, which is how
    the node that follows synthesises a skill that has already crossed the ceiling.

    Every pass writes the file, re-reads it through `_nonprobe_budget`, and checks both sides of the
    residue here: same parsed budget, same region byte count. A copy that lost the budget bullet or
    moved the region therefore fails by naming itself instead of reporting a residue that means
    something else. The file is left ending in exactly one newline — the same normalisation the legs
    append on top of — because the body ruler strips a trailing whitespace run and a control copy left
    without a final newline made a 1,500-char append measure +1,499, tripping the exactness leg for a
    reason that has nothing to do with the append.

    Returns the last `_nonprobe_budget` reading of `dst`. The caller asserts the residue equals
    `budget − slack`, so a copy that failed to converge is a red leg printing both figures, not a
    silent near-miss.
    """
    budget, _src_body, src_region = _nonprobe_budget(source)
    target = budget - slack
    floor = _body_floor(source)
    text = source.read_text(encoding="utf-8").rstrip("\n")
    assert text, f"`{source}` has no body text at all, so there is nothing to size a copy from"
    got = (budget, 0, src_region)
    for _ in range(12):
        dst.write_text(text + "\n", encoding="utf-8")
        got = _nonprobe_budget(dst)
        assert got[0] == budget, (
            f"the copy at `{dst}` parses NRS_NONPROBE_BODY_BUDGET = {got[0]} where `{source}` "
            f"publishes {budget}: sizing the copy moved the bullet that bounds the residue")
        assert got[2] == src_region, (
            f"the copy at `{dst}` has a {got[2]:,}-byte probe region where `{source}` has "
            f"{src_region:,}: the copy lost region text as well as body text, so its residue is not "
            "the same measurement taken at a different size")
        residue = got[1] - got[2]
        if residue == target:
            return got
        if residue > target:
            delta = residue - target
            assert len(text) - delta >= floor, (
                f"`{source}` leaves only {len(text) + 1 - floor:,} characters after its "
                f"`{NRS_PROBE_END}` anchor and this copy has to drop {delta:,} of them to reach "
                f"budget − {slack:,} = {target:,}. Nothing at or before that anchor may move: it is "
                "the region the residue subtracts.")
            text = text[: len(text) - delta].rstrip()
        else:
            text = text + _body_pad(target - residue)
    return got


def _nonprobe_legs(control: Path, tmp_path: Path, budget: int, region: int) -> dict[int, bool]:
    """Append +1,500 and +200 to `control` outside the region, and report which of them tripped.

    The teeth run first and are asserted here, because an arm's verdict means nothing unless the copy
    grew the way the ceiling counts growth: an append read as part of the probe region leaves the
    residue where it was and would read as "clears" for the wrong reason, and an append the body ruler
    under-counts moves the residue by less than the leg's own figure. `{chars: tripped}` comes back for
    the CALLER to judge, so which published size has to trip, and which has to clear, stays in the node
    that publishes it.
    """
    ctl_budget, ctl_body, ctl_region = _nonprobe_budget(control)
    assert (ctl_budget, ctl_region) == (budget, region), (
        f"the control copy `{control}` parses budget {ctl_budget} and region {ctl_region} where the "
        f"source publishes {budget} and {region}: the copy is not the same instrument at a different "
        "size")
    assert len(NRS_NONPROBE_APPEND_LINE) == 100, (
        f"`NRS_NONPROBE_APPEND_LINE` is {len(NRS_NONPROBE_APPEND_LINE)} characters, not the 100 the "
        "published legs are assembled from: 15 copies are the +1,500 the ceiling exists to refuse and "
        "2 are the +200 it must admit, so a line of any other length quietly renames both figures")
    ctl_text = control.read_text(encoding="utf-8")
    outcomes: dict[int, bool] = {}
    for size in (1_500, 200):
        block = NRS_NONPROBE_APPEND_LINE * (size // len(NRS_NONPROBE_APPEND_LINE))
        assert len(block) == size, (len(block), size)
        copy = tmp_path / f"SKILL-plus-{size}.md"
        copy.write_text(ctl_text + block, encoding="utf-8")
        got_budget, got_body, got_region = _nonprobe_budget(copy)
        assert (got_budget, got_region) == (budget, region), (
            f"the +{size} copy moved a number that should not move: budget {got_budget} vs {budget}, "
            f"region {got_region} vs {region} — the append is being read as part of the probe region")
        assert got_body - ctl_body == size, (
            f"appending {size} chars to `{control}` moved the body by {got_body - ctl_body}: the copy "
            "is not growing the residue the way the published ceiling counts it")
        outcomes[size] = (got_body - got_region) > budget
    return outcomes


def test_the_non_probe_body_sits_within_its_published_ratchet():
    """#4880: `skills/nightly-reflection-signals` keeps body − probe region under its own number.

    Measured as landed, both sides by the published instruments: body **77,194** characters
    (`scripts.skill_lint.parse_frontmatter`) minus the region's **16,118** bytes
    (`_probe_region_bytes`, which re-runs the skill's `awk … | wc -c` and must agree with it byte for
    byte) leaves a **61,076**-char residue against `NRS_NONPROBE_BODY_BUDGET = 62,000` — 924 chars of
    room, less than one nightly append.

    Live-vault and deliberately UNMARKED, like the region leg: `-m "not live_vault"` selects it, so
    the gate runs it and the append that crosses the ceiling goes red at the following suite run
    instead of being read by nobody. Marking this `live_vault` restores exactly the state #4880 was
    filed against, where a 61,343-char residue grew unbounded because the only instrument that could
    see it was a paragraph.
    """
    budget, body, region = _nonprobe_budget(NRS_SKILL)
    # One measurement, named once, and read by the assert and by its message alike. The wording matters
    # too: this leg compares with LESS-THAN-OR-EQUAL, and #4947's published absence check greps the
    # residue's three names followed by that operator, so as written it matched this live ratchet — the
    # one leg the item exists to KEEP — and reported it as the coupling it removes. Naming the residue
    # changes what this leg reads off, not what it accepts.
    residue = body - region
    assert residue <= budget, (
        f"{NRS_SKILL}: body {body:,} chars minus the probe region's {region:,} bytes leaves a "
        f"non-probe residue of {residue:,} — over the published NRS_NONPROBE_BODY_BUDGET = "
        f"{budget:,} by {residue - budget:,}. The ratchet refuses growth and never a shrink: "
        "pay for the append in the same commit by rotating a dated probe entry into "
        "`probes-archive.md` verbatim or moving a dated incident verbatim to a sibling of that "
        "folder, and move the number DOWN in the commit that shrinks the body — never up to meet an "
        "append.")


def test_the_non_probe_ratchet_refuses_a_growing_append_and_clears_a_small_one(tmp_path):
    """The ceiling bites: +1,500 chars outside the probe region is refused, +200 is not.

    The two-arm shape of `test_the_rotation_bound_refuses_a_growing_append_and_clears_a_shrink`, on a
    tmp copy, so the failure half never costs a live skill. The append goes after the body's last
    line: outside the probe region, because that region's `awk` program exits at
    `Write the structured signal report`, and outside the front matter, so the body grows by exactly
    the figure named and the region cannot move.

    #4947 moved that tmp copy off the live skill's slack and onto a figure of its own. It used to be
    the live text verbatim, pre-asserted to have room, which made the arms measure the tree instead of
    the ratchet: at the 1,039 chars of room the skill measured on 2026-12-06 the node was green only
    between a fold of 461 characters and a paragraph of 839, and outside that window it went red while
    pointing at the ceiling — whose published number `_nonprobe_budget` had just parsed correctly. The
    control copy now sits at `NRS_NONPROBE_BODY_BUDGET − NRS_NONPROBE_CONTROL_SLACK` (62,000 − 1,000 =
    61,000 as this is written) however the live file reads, so +200 lands 800 under the ceiling and
    +1,500 lands 500 over it by construction. What the arms test is the measurement, not the headroom:
    a copy whose append was read into the region, or whose body grew by less than the leg claims, is
    what their messages name. `test_the_non_probe_ratchet_arms_hold_whatever_the_source_s_headroom_is`
    is the failure half of that claim, over sources on both sides of it.
    """
    budget, _live_body, region = _nonprobe_budget(NRS_SKILL)
    control = tmp_path / "SKILL-control.md"
    _cb, ctl_body, ctl_region = _nonprobe_copy_at_slack(NRS_SKILL, control,
                                                        NRS_NONPROBE_CONTROL_SLACK)
    # The figure the arms resolve against, pinned rather than assumed: `_nonprobe_copy_at_slack`
    # returns the last reading it took, so a copy that could not get there — a tail too short to trim,
    # a source whose region moved — reaches the legs with a different residue and fails HERE, naming
    # both numbers, instead of leaving a red arm to speculate about the tree.
    assert ctl_body - ctl_region == budget - NRS_NONPROBE_CONTROL_SLACK, (
        f"the control copy `{control}` measures a residue of {ctl_body - ctl_region:,} (body "
        f"{ctl_body:,} minus region {ctl_region:,}) instead of budget − "
        f"{NRS_NONPROBE_CONTROL_SLACK:,} = {budget - NRS_NONPROBE_CONTROL_SLACK:,}: the arms below "
        "would be measuring the live file's headroom again, which is the coupling #4947 exists to cut")
    tripped = _nonprobe_legs(control, tmp_path, budget, region)
    assert tripped[1_500], (
        "a 1,500-char append outside the probe region did NOT trip NRS_NONPROBE_BODY_BUDGET = "
        f"{budget:,} from a control copy that starts {NRS_NONPROBE_CONTROL_SLACK:,} under it: the leg "
        f"measured a copy that clears, so either the append was read as region (the teeth above would "
        "have said so) or the copy did not start where this node says it did. 1,500 is the size the "
        "ratchet exists to refuse — `7e0498a2e` was +1,468 — and the node below is the arm that proves "
        "it bites on a source with room to spare.")
    assert not tripped[200], (
        f"a 200-char append tripped NRS_NONPROBE_BODY_BUDGET = {budget:,} from a control copy "
        f"{NRS_NONPROBE_CONTROL_SLACK:,} under it, so the copy finished {NRS_NONPROBE_CONTROL_SLACK - 200:,} "
        "under the ceiling and still refused: that is an append of two lines, smaller than the smallest "
        "paragraph the nightly knowledge write appends. Either the ceiling no longer parses to the "
        "number the legs compared against, or the control copy is not at its published residue.")


def test_the_non_probe_ratchet_arms_hold_whatever_the_source_s_headroom_is(tmp_path):
    """#4947's failure half: the same two legs over a folded, a crossed and the live skill.

    One node reading one live file proves the published sizes land correctly at ONE headroom figure,
    and nothing else — which is how the coupling outlived the node that had it. Here the source is put
    on both sides of the ceiling on purpose, by the same builder the control copies use, so nothing here
    depends on where the live tree happens to sit today:

    * `folded` — trimmed to `budget − 3,000`, the shape of a nightly rotation that folds dated prose
      into `probes-archive.md`. The live residue sat 1,039 under the budget, so this is 1,961 chars of
      fold: less than half of what one dated incident line and its blank line can cost the file, and
      the state in which the OLD node's "+1,500 must trip" arm went red while calling the ceiling a
      non-ratchet.
    * `crossed` — grown to `budget + 1,000`, the state
      `test_the_non_probe_body_sits_within_its_published_ratchet` exists to go red about. The OLD node's
      "+200 must clear" arm went red here too, blaming the bound for refusing an ordinary paragraph.
    * `live` — the file as it stands, which is the anchor the other two are compared to.

    For each source the control copy is built at `budget − NRS_NONPROBE_CONTROL_SLACK` — padded for the
    folded source, trimmed for the crossed one, which is the point: the builder has to work in both
    directions for the arms to be independent of the headroom — and the selfsame legs run. Three
    sources, one verdict each: +1,500 trips, +200 clears. The control copy of a source that has crossed
    the ceiling is a tmp file, so no live skill is folded, grown or damaged to prove this.
    """
    budget, live_body, region = _nonprobe_budget(NRS_SKILL)
    sources = {"live": NRS_SKILL}
    residues = {"live": live_body - region}
    for name, slack in (("folded", 3_000), ("crossed", -1_000)):
        src = tmp_path / f"SKILL-source-{name}.md"
        _sb, src_body, src_region = _nonprobe_copy_at_slack(NRS_SKILL, src, slack)
        # Three different places relative to the ceiling, or this node is one claim written three
        # times: the fold has to land under the control copy's own residue, the crossing at or over
        # the budget the live leg is supposed to police.
        assert src_body - src_region == budget - slack, (
            f"the `{name}` source measures {src_body - src_region:,}, not budget − {slack:,} = "
            f"{budget - slack:,}, so the comparison below is not the comparison this node names")
        if slack > NRS_NONPROBE_CONTROL_SLACK:
            # A fold big enough that the OLD node's trip arm cleared: under the control copy's own
            # residue, so the +1,500 leg has to climb back over the ceiling from below it.
            assert src_body - src_region < budget - NRS_NONPROBE_CONTROL_SLACK, (
                f"the `{name}` source's residue {src_body - src_region:,} is not below the control "
                f"copy's published {budget - NRS_NONPROBE_CONTROL_SLACK:,}, so it exercises the same "
                "arm the live source does instead of the folded one this node is about")
        else:
            # A crossing: at or over the budget, where the +200 leg used to call an ordinary
            # paragraph growth it had to refuse.
            assert src_body - src_region >= budget, (
                f"the `{name}` source's residue {src_body - src_region:,} is still under "
                f"NRS_NONPROBE_BODY_BUDGET = {budget:,}, so it is not the crossed state this leg is "
                "about and the live source would be proving it twice")
        sources[name] = src
        residues[name] = src_body - src_region

    for name, src in sources.items():
        where = tmp_path / name
        where.mkdir()
        control = where / "SKILL-control.md"
        _cb, ctl_body, ctl_region = _nonprobe_copy_at_slack(src, control,
                                                            NRS_NONPROBE_CONTROL_SLACK)
        assert ctl_body - ctl_region == budget - NRS_NONPROBE_CONTROL_SLACK, (
            f"the `{name}` source (residue {residues[name]:,}) yielded a control copy at "
            f"{ctl_body - ctl_region:,} instead of budget − {NRS_NONPROBE_CONTROL_SLACK:,} = "
            f"{budget - NRS_NONPROBE_CONTROL_SLACK:,}: its arms would be measuring that source's "
            "headroom, which is the coupling #4947 removes")
        assert _nonprobe_legs(control, where, budget, region) == {1_500: True, 200: False}, (
            f"the published sizes landed on the wrong side of NRS_NONPROBE_BODY_BUDGET = {budget:,} "
            f"for the `{name}` source (its own residue {residues[name]:,}, control copy at "
            f"{ctl_body - ctl_region:,}): +1,500 must trip and +200 must clear, whatever the source's "
            "headroom — a verdict that moves with the tree is a verdict about the tree")


def test_the_non_probe_publication_guards_fire_on_absence_duplication_and_displacement(tmp_path):
    """Each way the ceiling can go unread is proven to fail, on three tmp copies.

    `_nonprobe_budget` refuses a skill with no bullet, one that prints the number twice, and one whose
    bullet sits inside the region it bounds. Those three branches need their own legs and not only the
    over-budget assert above: an append that crosses the ceiling trips that assert whatever the guards
    do, so a guard deleted from `_nonprobe_budget` leaves the whole family green. Absence is the quiet
    one — with the bullet gone there is no number to parse and no ceiling left to breach — so a leg
    naming the phrase each guard actually raises is the only thing that tells a fired guard from a
    mutation that did nothing.

    UNMARKED like its partners, and it touches no live path: every mutation is written to `tmp_path`.
    """
    lines = NRS_SKILL.read_text(encoding="utf-8").split("\n")
    bullet = [i for i, ln in enumerate(lines) if NRS_NONPROBE_BOUND_BULLET.search(ln)]
    heading = [i for i, ln in enumerate(lines) if ln.startswith(NRS_PROBE_HEADING)]
    assert len(bullet) == 1 and len(heading) == 1 and bullet[0] < heading[0], (
        f"{NRS_SKILL} is not the one-bullet-above-one-heading shape these legs mutate: bullet "
        f"{bullet}, heading {heading}")

    def _copy(name: str, mutated: list[str]) -> Path:
        path = tmp_path / name
        path.write_text("\n".join(mutated), encoding="utf-8")
        return path

    # Control: the join these legs build their mutations with must be lossless, or a "single-line
    # mutation" is really a whole-file restyle and every leg below is measuring that instead.
    assert _nonprobe_budget(_copy("SKILL-control.md", lines)) == _nonprobe_budget(NRS_SKILL), (
        "a copy written back through split/join does not measure like the live skill, so the three "
        "mutations below are not the only difference between their copies and the original")

    # — absence: the bullet line removed. No number, so nothing to compare the residue against.
    no_bullet = lines[:bullet[0]] + lines[bullet[0] + 1:]
    assert not [ln for ln in no_bullet if NRS_NONPROBE_BOUND_BULLET.search(ln)], (
        "the absence leg left a publication site standing, so it is exercising a different guard")
    with pytest.raises(AssertionError, match="publishes no"):
        _nonprobe_budget(_copy("SKILL-no-bullet.md", no_bullet))

    # — duplication: the bullet repeated verbatim at the body's end. Two copies of one number mean
    #   the check applies one and a future edit changes the other.
    twice = lines + [lines[bullet[0]]]
    assert len([ln for ln in twice if NRS_NONPROBE_BOUND_BULLET.search(ln)]) == 2, (
        "the duplication leg did not produce exactly two publication sites")
    with pytest.raises(AssertionError, match="on 2 lines"):
        _nonprobe_budget(_copy("SKILL-twice.md", twice))

    # — displacement: the same single bullet moved to just below the region's opening heading, where
    #   `_probe_region_bytes` would fold it into the bytes being subtracted.
    moved = lines[:bullet[0]] + lines[bullet[0] + 1:]
    shifted = heading[0] - 1  # the heading moves up one line with the bullet removed ahead of it
    assert moved[shifted].startswith(NRS_PROBE_HEADING), (
        f"the displacement leg lost the region anchor: :{shifted + 1} holds {moved[shifted][:60]!r}")
    displaced = moved[:shifted + 1] + [lines[bullet[0]]] + moved[shifted + 1:]
    new_bullet = [i for i, ln in enumerate(displaced) if NRS_NONPROBE_BOUND_BULLET.search(ln)][0]
    assert new_bullet > shifted, (
        f"the displacement leg parked the bullet at :{new_bullet + 1}, still above the region's "
        "opening heading, so the ordering guard below never had a chance to fire")
    with pytest.raises(AssertionError, match="INSIDE the probe region"):
        _nonprobe_budget(_copy("SKILL-in-region.md", displaced))

# ---------------------------------------------------------------------------
# The #4880 header's store evidence, pinned as commands and a dated output instead of a figure.
#
# `record_char_cap_crossings` appends one row per census crossing and, on each append, drops rows
# past `CROSSING_MAX_AGE_DAYS` (`scripts/skill_lint.py:4308`, capped at `CROSSING_MAX_ROWS` at `:4331`),
# so a row count written into this module reads as a fact until the next crossing and is wrong from
# then on with nothing red — and perishable from both ends, since the row a figure counted may itself
# be the one that ages out. The header used to carry one — three rows, newest dated 2026-11-25 — and by
# the day #5185 was filed the store held 4 rows whose newest was dated 2026-12-12, so the sentence
# had already rotted while the commands that produced it were nowhere in the text and no reader
# could re-derive it. They are in the header now, each with the output it printed and the moment it
# printed it, and this node proves that by reading THIS FILE's own text. The constants sit BELOW the
# header block, so a command that exists only in code cannot satisfy the block assertion.
#
# UNMARKED, like the block it guards, and it opens no store: the gate runs
# `-m "not live_vault and not fault_injection"`, so a marker here would deselect the one node that
# keeps that prose honest — and a node that opened the production file, or asserted its row count or
# newest date, would red an unrelated round on the night the census appended a row. That is why
# `tests/test_skill_lint_size.py` builds its crossings store under `tmp_path` and why #4880's
# owed-check ruling retired the vault archive copy: this module's comment is the only copy of that
# figure a future round cites, so the prose is the right surface to pin.
CROSSINGS_STORE = "~/lloyd-data/skill-lint/char-cap-crossings.jsonl"
CROSSINGS_COUNT_COMMAND = f"wc -l -c < {CROSSINGS_STORE}"
CROSSINGS_SKILL_COMMAND = f"grep -c nightly-reflection-signals {CROSSINGS_STORE}"
#: When the two commands above were last run against the live store, and what each printed:
#: `wc -l -c` prints rows then bytes, and `grep -c` prints 0 and exits 1 because no row names this
#: skill. The newest row's own `"at"` at that moment was 2026-12-12 (`queue-health-check`).
CROSSINGS_MEASURED_AT = "2026-12-14T00:14Z"
CROSSINGS_COUNT_OUTPUT = "`4 1140`"
CROSSINGS_SKILL_OUTPUT = "`0`"
CROSSINGS_NEWEST_ROW_DATE = "2026-12-12"
#: Where the header block starts and where it ends, so the assertions below read the comment and
#: not the module at large.
CROSSINGS_HEADER_START = "# #4880 — the residue OUTSIDE the probe section"
CROSSINGS_HEADER_END = "NRS_NONPROBE_BOUND_BULLET = re.compile"
#: The rot shape, not one stale sentence: any bare count in this module is a claim about a file that
#: grows. A digit class cannot match its own escaped source, so this pattern is safe to keep here.
_PERISHABLE_ROW_COUNT = re.compile(r"holds \d+ rows")


def test_the_crossings_evidence_in_the_4880_header_is_a_command_with_a_dated_output():
    """The header block names its store evidence as two commands, each with the output it printed at
    a stated moment, and no line anywhere in this module states a bare row count.

    Before this node the header asserted a count. The store gains a row every time any skill crosses
    the char cap and sheds rows older than 90 days on each append, so that assertion was false on
    2026-12-14 — four rows, newest 2026-12-12,
    where the comment said three and 2026-11-25 — and a reader who wanted to check it had no command
    to run, because the measurement's procedure had never been written down. A command plus its
    dated output can be re-run by anyone on any night; a count can only be believed or re-measured
    from scratch, which is the cost nobody pays, which is why the figure sat unchallenged.

    It reads only `Path(__file__)`, never the store: an assertion about the live file's row count or
    newest date would fail on a census crossing rather than on a defect, and the file is not this
    round's to change. Red if the commands leave the block, if their quoted output or measurement
    stamp is dropped, if the line saying a row lands on every census crossing goes, or if a bare
    count comes back into this module in any wording of that shape.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    start = src.index(CROSSINGS_HEADER_START)
    header = src[start:src.index(CROSSINGS_HEADER_END, start)]
    assert "record_char_cap_crossings" in header, (
        "the block this node pins is no longer the #4880 header — its anchors moved, so every "
        "assertion below is reading an unknown region of the file")

    stale = _PERISHABLE_ROW_COUNT.findall(src)
    assert not stale, (
        f"a bare row count is back in this module ({stale}): the store gains a row at every census "
        "crossing and drops rows past `CROSSING_MAX_AGE_DAYS` on each append, so quote the command "
        "and the date it was run instead")

    for command in (CROSSINGS_COUNT_COMMAND, CROSSINGS_SKILL_COMMAND):
        assert command in header, (
            f"the header block no longer carries `{command}` verbatim, so the figure it quotes "
            f"cannot be re-derived — the store is {CROSSINGS_STORE}")
    assert CROSSINGS_COUNT_OUTPUT in header, (
        f"the count command's quoted output ({CROSSINGS_COUNT_OUTPUT}, rows then bytes, as "
        f"measured {CROSSINGS_MEASURED_AT}) is not quoted beside it")
    assert CROSSINGS_SKILL_OUTPUT in header, (
        f"the skill-count command's quoted output ({CROSSINGS_SKILL_OUTPUT}, as measured "
        f"{CROSSINGS_MEASURED_AT}) is not quoted beside it")
    assert CROSSINGS_MEASURED_AT in header, (
        f"the measurement stamp {CROSSINGS_MEASURED_AT} is gone, and an output with no date is a "
        "figure again — the reader cannot tell a stale quote from a current one")
    assert CROSSINGS_NEWEST_ROW_DATE in header, (
        f"the newest row at measurement ({CROSSINGS_NEWEST_ROW_DATE}) is not quoted, so the quote "
        "carries no bound on how far the store may have moved since")
    assert "every census crossing" in header, (
        "the line saying a row is appended on every census crossing is gone, which is the whole "
        "reason the evidence is a command and not a number")
