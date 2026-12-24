"""#2212 — a memory ledger is bounded by the file it audits, not by the shared
topic-file ceiling.

A live ledger holds one row per loaded index line, so the bytes it needs is a
function of the file it audits — not of the topic directory it happens to live
in. Measured 2026-10-05: `MEMORY.md` carries 90 index lines and the
`memory-md-ledger` mean row is 675 B, so full coverage needs ~60,750 B while the
shared 32,768 B topic ceiling holds ~48 rows — coverage would stop at little over
half the file, mid-audit, on a night that did nothing wrong.

So the guard derives a ledger's bound: `LEDGER_MULTIPLIER` x
`prompt_surface.memory_ceiling()` of the audited file, which is 128,000 B for
`memory-md-ledger` (5 x 25,600) and 81,920 B for `user-md-ledger` (5 x 16,384). The
multiple was 3 until #3015 fired #2212's own re-open trigger on 2026-10-19 (the ledger
at 75,863 B of its then-76,800 B bound, `MEMORY.md` under 24,000 B) and 4 until #4881
fired the same trigger on 2026-12-23 (the ledger at 100,939 B of its former 4 x bound,
1,461 B of headroom), so the literals
below are a fired trigger's numbers, not a fresh policy. A node that needs a size
relative to the bound derives it from `ledger_ceiling()`; only the nodes that OWN the
figure — the arithmetic node, the multiplier-block node and the clause-2 boundary node —
write it as a literal, so a bump has three places to move and not a dozen. Every other
topic file keeps
`TOPIC_FILE_CEILING_BYTES` = 32,768, unchanged — a topic is pulled whole into a
tool result, a ledger never is (`step-2a-ter-curation.md` §1: it "is never loaded
into a prompt"), so the reason a topic is bounded does not apply to a ledger.

This file also pins the three things that make the derivation safe rather than a
bigger number: the ledger set is exactly the one the ledger script reads (`LEDGERS`),
so a renamed ledger cannot quietly keep the small bound; the prose a curator follows
does not state a ledger's cap as the shared topic ceiling; and the gate report this
item's own history is written from has committed bytes behind it (clause 6,
`fixtures/…gate-witness.jsonl`).

Clause 5's corpus is a vault file, so it is pinned twice: the ban runs over a
committed whole-file copy of the §5 skill (`fixtures/step_2a_ter_curation_witness_2212.md`)
inside the gate, and one node carries `live_vault` to prove the live file has not
drifted from it. The gate deselects that marker — a round home has no `~/obsidian` —
so run the drift check explicitly with `-m live_vault`.

Run: .venvs/lloyd/bin/python -m pytest tests/test_memory_ledger_bound.py
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import re
import ast
import subprocess
import sys
from pathlib import Path

import pytest

from app import memory_ceiling as ceiling
from app import prompt_surface as ps
# The scanner behind this file's ban on a hand-typed size (#3904), shared with
# tests/test_vault_commit_witness_warning.py, which advises the writer of a re-freeze.
from tests._typed_size_scan import named_typed_sizes, typed_size_statements

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    "memory_ledger", ROOT / "scripts/memory/memory_ledger.py")
ml = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ml)

VALIDATOR = ROOT / "scripts" / "memory" / "validate_memory_index.py"
SKILL = (Path.home() / "obsidian" / "skills" / "nightly-reflection-knowledge-write"
         / "step-2a-ter-curation.md")
LEDGER_SCRIPT = ROOT / "scripts" / "memory" / "memory_ledger.py"

#: Every spelling of the shared topic ceiling, comma or no comma. `topic_size_error`
#: prints the comma form, so a check that covered only one of the two would miss a
#: prose line that dropped the separator.
THIRTY_TWO_K = re.compile(r"32[,_ ]?768")


def _states_a_ledger_cap_at_32768(line: str) -> bool:
    """True if THIS line attaches the shared topic ceiling to a ledger.

    Both halves must be on the same line: a spelling of 32,768 and the word
    "ledger". Markdown prose and a code comment each carry one claim per line, and a
    ledger's cap and an ordinary topic's cap are two different claims — so the unit
    the ban reads at is the line, not the file.

    The review of round SM_20261006_015104 named the wider version a defect: banning
    every spelling anywhere in the file "bans every 32[, _]?768 spelling in the whole
    skill file, while clause 5 permits non-ledger-ceiling claims there — the same
    'guard that fires on a correct sentence' the author explicitly avoids for
    `memory_ledger.py` by scoping to the docstring". `topic_ceiling`'s docstring and
    §1's ordinary-topic sentence are both correct prose about a number that did not
    move, and a guard that reddens them is a guard somebody switches off.

    Residual, stated rather than hidden: one line that CONTRASTS the two figures ("a
    ledger gets 3 x its audited file's ceiling, not the 32,768 B topic ceiling")
    carries both halves and fires. The conservative direction is deliberate — the
    failure mode is a red node and a rephrased line, never a curator silently told to
    stop an audit early.
    """
    return "ledger" in line.lower() and bool(THIRTY_TWO_K.search(line))

#: Every spelling of the cap the 3x multiple produced, comma or no comma — the figure
#: #3015 retired on 2026-10-19 when it raised `LEDGER_MULTIPLIER` to 4, and the one
#: `step-2a-ter-curation.md` went on teaching for six more days (#3282). Both spellings
#: because the skill carried the product comma-separated in §1/§5's prose and unseparated
#: inside its `at ceiling (...)` template, and a ban covering only one of the two would
#: read clean over the half that actually reaches a completion note.
RETIRED_LEDGER_CAPS = re.compile(r"76[,_ ]?800|49[,_ ]?152")


def _states_a_ledger_cap_at_a_retired_figure(line: str) -> bool:
    """True if THIS line attaches a cap the retired 3x multiple produced to a ledger.

    #3282 clause 1, in `_states_a_ledger_cap_at_32768`'s shape for the same reason: the
    unit is the line, so a correct sentence about an ordinary topic file or about the
    multiplier's own history stays free, and both halves of the claim have to meet on the
    line that makes it.

    The conservative direction is the same one that file already took and states: a line
    that merely *discusses* the old product while naming a ledger fires even if it means
    to retire it. That is the wanted failure — prose that still spells 76,800 next to the
    word "ledger" is prose a curator will read as the cap, which is precisely how the
    figure outlived the multiple by a week.
    """
    return "ledger" in line.lower() and bool(RETIRED_LEDGER_CAPS.search(line))

#: A fixture that is NOT a ledger, for the half of the rule that says the derived
#: bound must not spread.
ORDINARY = "voice-loop"


# ── clause 4: the bound is derived, and it does not spread ────────────────────

def test_the_authorized_multiplier_is_five_and_both_ledger_bounds_are_its_products():
    """Clause 1 of #3015, and clause 4 of #2212 unchanged in kind: the number is
    arithmetic over the audited file's own ceiling, so the two stay together if
    `prompt_surface` ever moves a ceiling — and neither number is a literal someone
    has to remember to update.

    `memory-md-ledger` audits MEMORY.md (25,600 B) -> 128,000 B; `user-md-ledger`
    audits USER.md (16,384 B) -> 81,920 B. Both literals moved with
    `LEDGER_MULTIPLIER` when #3015 raised it from 3 to 4 and again when #4881 raised it
    from 4 to 5, and the second one moved whether anyone wanted it to or not — which is
    the property this node exists to pin: one constant, two bounds, no second number to
    forget.

    The slack each bound leaves is what the #4881 bump bought: 128,000 B against the
    102,360 B ledger measured on 2026-12-05 is 25,640 B, ~49 days at the ~522 B/day that
    the file's own git history measures (81,994 B on 2026-10-27, 96,816 B on 2026-11-25).
    Over the 847.5 B mean row that bound holds ~151 rows, against the ~120 the 4 x bound
    held. `user-md-ledger` audits USER.md and has never been the one near a wall.
    """
    assert ps.memory_ceiling("MEMORY.md") == 25_600
    assert ps.memory_ceiling("USER.md") == 16_384
    assert ceiling.LEDGER_MULTIPLIER == 5, (
        "the two literals below are 5 x, and #4881's ruling authorizes exactly 5 — a "
        "sixth would need its own ruling, not an edit here")

    assert ceiling.ledger_ceiling("memory-md-ledger") == 128_000
    assert ceiling.ledger_ceiling("user-md-ledger") == 81_920
    for stem, audited in ceiling.MEMORY_LEDGERS.items():
        assert ceiling.ledger_ceiling(stem) == ceiling.LEDGER_MULTIPLIER * ps.memory_ceiling(audited)
        assert ceiling.topic_ceiling(f"{ceiling.TOPIC_PREFIX}{stem}") == ceiling.ledger_ceiling(stem)


def test_the_raised_bound_refuses_one_byte_past_it_and_admits_that_byte(tmp_path, monkeypatch):
    """#3015 clause 2: the boundary moved with the constant, at the byte and in the text.

    The nightly this item exists for is a write of a few hundred bytes into a ledger
    that had 937 B of slack, so what matters is not that the bound is bigger but that
    the SAME call decides differently across it: 128,000 B is accepted and 128,001 B is
    refused. Both are asked of `memory_write_error` as `memory_add` asks it — a
    prospective write over a file that does not exist yet, which is the state a first
    row arrives in — so the pair cannot be satisfied by a guard that only measures
    bytes already on disk. `MEMORIES_DIR` is redirected to the fixture vault because the
    guard decides "is this a ledger?" by realpath against that root: unredirected, a
    `tmp_path` file is outside the corpus, every size is permitted, and the accept half
    of this node is an unreached branch.

    The refusal text is graded in the same breath because it is the surface a curator
    acts on, and #4881 moved the number it quotes. It must name 128,000, must spell the
    derivation (`5 x MEMORY.md's 25,600-byte ceiling`) so a reader can see which
    constant to argue with, and must still say DO NOT SPLIT: `LEDGERS` in
    `scripts/memory/memory_ledger.py` reads one file per loaded file, so a second live
    ledger is rows `status` cannot see, which is a worse failure than the refusal.

    The two sizes come from `ledger_ceiling()` rather than from arithmetic on a literal,
    so this node stays a boundary check across any future bump; the literal 128,000
    below is only ever the string the message has to carry.
    """
    root = tmp_path / "lloyd"
    (root / "memory").mkdir(parents=True)
    monkeypatch.setattr(ceiling, "MEMORIES_DIR", root)
    bound = ceiling.ledger_ceiling("memory-md-ledger")
    assert bound == 128_000, "clause 1 owns this figure; the boundary is meaningless without it"
    ledger = root / "memory" / "memory-md-ledger.md"

    assert ceiling.memory_write_error(ledger, "x" * bound) is None, (
        f"a write of exactly the bound ({bound} B) was refused: a nightly that fits "
        "inside its ceiling is not the run this item is about")
    msg = ceiling.memory_write_error(ledger, "x" * (bound + 1))
    assert msg is not None, (
        f"128,001 B into a ledger whose bound is {bound} B was ACCEPTED, so the bound "
        "did not move and tomorrow's curation pass will be refused or not at random")
    assert "128,000" in msg, f"the refusal must name the bound it measured against: {msg}"
    assert "5 x MEMORY.md's 25,600-byte ceiling" in msg, (
        f"a refusal that names a number without its derivation leaves a curator with "
        f"nothing to argue with and no way to see it is derived: {msg}")
    assert "Do not split a live ledger" in msg, (
        f"the advice half of a ledger refusal is the half that protects the audit: {msg}")
    assert "32,768" not in msg, msg


def test_no_repo_module_quotes_the_old_ledger_cap_as_the_live_bound():
    """#3015 clause 3: no module that ENFORCES a bound may still print the old one.

    `app/memory_ceiling.py` and `scripts/memory/memory_ledger.py` are the two files a
    curator reads to learn what a ledger's cap is, beside the guard's own refusal. Each
    quoted `76,800 B` as the live number in prose; both now spell the derivation
    instead, because a bound restated as a literal is a second number that has to be
    remembered, and #3015 is the proof it is not: the multiplier moved under a comment
    block that had already explained the arithmetic.

    The shape is `_assert_no_ledger_ceiling_claim`'s, and so is its discipline about the
    0-hit: a ban on a string nobody can show is present in the file it is looking at is
    indistinguishable from a typo. So each file is first read non-trivially (a short
    read or a missing constant makes every absence below free), and the pattern is
    proven to fire by matching it against the sentence the same commit replaced, quoted
    from the file it was quoted out of. `scripts/memory/memory_ledger.py`'s line is in
    `OLD_CAP_PROSE` because that is the only way to know the search string is real.

    Deliberately NOT in scope, and never scanned from here: the committed witness fixture
    and the live curation skill. Those two said 76,800 until #3282 — vault `90dd3f84`
    moved the prose and the paired repo commit re-froze the copy, which a vault commit
    cannot stage (#2468/#2628's pairing) — and they are pinned by
    `test_the_curation_skill_witness_carries_no_ledger_cap_at_the_topic_ceiling` and its
    `live_vault` twin, one line at a time. This node keeps the narrower job it was written
    for: the two modules that ENFORCE a bound, which no skill edit can reach and whose
    prose a curator reads as the number itself.
    """
    old = "76,800"
    assert old in ("(76,800 B for `memory-md-ledger`, 49,152 B for `user-md-ledger`), "
                   "because a row is"), (
        "the search string is not a fragment of the line this clause retired, so every "
        "absence below is a pattern nobody has shown can fire")

    for rel, marker in (("app/memory_ceiling.py", "LEDGER_MULTIPLIER"),
                        ("scripts/memory/memory_ledger.py", "LEDGERS")):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert len(src) > 5_000 and marker in src, (
            f"{rel} reads as {len(src)} B without {marker!r}, so an absence of "
            f"{old!r} here proves nothing about the guard")
        hits = [ln for ln in src.splitlines() if old in ln]
        assert hits == [], (
            f"{rel} still quotes {old} — {hits[:3]} — so the prose a curator reads "
            "contradicts the bound the same file derives")


def test_the_input_that_restores_32768_is_the_audited_file_ceiling(tmp_path, monkeypatch):
    """The fallback the commit message promises, measured at the guard instead of read
    off the source: `ledger_ceiling` derives from `memory_ceiling(loaded_file)`, so an
    audited file that answers None — renamed, or no longer a loaded-memory file — has to
    put that ledger back under `TOPIC_FILE_CEILING_BYTES` rather than leave it unbounded.

    Four halves, because the weaker versions of this check pass on a broken change. The
    first two drive the real trigger — the audited file removed from
    `prompt_surface.MEMORY_CEILINGS`, the mapping that lookup actually reads — with two
    guards on the patch itself, so a mapping edit that removed everything (or nothing)
    fails instead of quietly producing the expected None. The third stubs
    `memory_ceiling`, the named input, rather than the ledger map, and that is the half
    which pins the bound answers. Fourth, the guard and its wording:
    exactly 32,768 (a `ledger_ceiling` that returned None instead would still leave
    `topic_ceiling` answering 32,768 through its own `or`, so only the direct call pins
    which fallback fired); the guard refuses 40,000 bytes against it; and the refusal
    carries the ordinary topic-file wording, not a ledger message quoting "3 x MEMORY.md's
    None-byte ceiling", which is what clamping the number while keeping the ledger prose
    would have printed.
    """
    root = tmp_path
    (root / "memory").mkdir(parents=True, exist_ok=True)
    ledger = root / "memory" / "memory-md-ledger.md"
    monkeypatch.setattr(ceiling, "MEMORIES_DIR", root)

    # The real trigger first. `prompt_surface.memory_ceiling` is
    # `MEMORY_CEILINGS.get(filename)`, so dropping the audited file from that mapping —
    # which is what a rename out of the loaded-memory set actually does — takes the
    # unstubbed lookup to None on its own. The stub below only proves the consumer
    # honours a None; this half is what proves the None is reachable the way the commit
    # message claims it is.
    monkeypatch.setattr(ps, "MEMORY_CEILINGS", {
        k: v for k, v in ps.MEMORY_CEILINGS.items() if k != "MEMORY.md"})
    assert ps.memory_ceiling("MEMORY.md") is None, (
        "the mapping edit did not take, so this half would be asserting nothing")
    assert ps.memory_ceiling("USER.md") is not None, (
        "the mapping edit removed more than the audited file, so it is not the trigger "
        "the message names")
    assert ceiling.ledger_ceiling("memory-md-ledger") == 32_768, (
        "with the audited file genuinely absent from the ceilings, the ledger must sit "
        "back under the shared topic bound")

    monkeypatch.setattr(ceiling, "memory_ceiling", lambda name: None)

    assert ceiling.ledger_ceiling("memory-md-ledger") == 32_768
    msg = ceiling.memory_write_error(ledger, "x" * 40_000)
    assert msg is not None and "32,768-byte topic file ceiling" in msg, msg
    assert "None-byte" not in msg, msg


def test_a_third_topic_stem_never_receives_the_ledger_bound():
    """Clause 4's other half, and the one that keeps this change small: the derived
    bound is a property of two named files, not of the topics directory.

    `topics/voice-loop` and `topics/big` are measured at 32,768 B exactly as before,
    and `ledger_ceiling` answers None for them, so no future topic inherits a
    ledger's multiple by living in the same directory as a ledger. `topics/big` is the stem
    `tests/test_memory_index_cap.py` has pinned since review 2026-09-24, so the two
    files assert the same number from opposite directions.
    """
    for stem in (ORDINARY, "big", "infrastructure-email-calendar-health"):
        assert ceiling.ledger_ceiling(stem) is None, stem
        assert ceiling.topic_ceiling(f"{ceiling.TOPIC_PREFIX}{stem}") == 32_768, stem
    assert ceiling.TOPIC_FILE_CEILING_BYTES == 32_768


def test_the_stems_the_guard_treats_as_ledgers_are_the_ones_the_script_reads():
    """Clause 4's pin against drift, and the reason the map lives in `app/`.

    `scripts/memory/memory_ledger.py` imports `app.memory_ceiling` for `tight_limit`
    (:74), so `app/` cannot import it back to read `LEDGERS` — the two sides
    therefore declare the pair independently and this node is what stops them
    disagreeing. `LEDGERS` maps a loaded file to the ledger FILENAME (`"MEMORY.md":
    "memory-md-ledger.md"`); the guard keys on the slug stem, so the comparison adds
    `.md` rather than assuming the two spellings are identical.

    A ledger renamed on one side and not the other would keep the 32,768 B bound
    while its audited file kept growing — the failure this item exists to fix,
    re-created quietly.
    """
    declared = {f"{stem}.md" for stem in ceiling.MEMORY_LEDGERS}
    assert declared == set(ml.LEDGERS.values()), (declared, set(ml.LEDGERS.values()))
    assert len(declared) == 2
    for loaded, filename in ml.LEDGERS.items():
        stem = filename[: -len(".md")]
        assert ceiling.MEMORY_LEDGERS[stem] == loaded, filename
        assert ps.memory_ceiling(loaded) is not None, loaded


# ── the seam: a second surface measures the same bytes ───────────────────────

def _fixture_vault(tmp_path: Path, slug: str, size: int) -> Path:
    """A `--root` the validator reads: one typed index line hooked to one topic file.

    The root is the `lloyd/` directory itself — `validate_memory_index.py` globs
    `root/memory/*.md` — so handing it the vault parent finds no topics at all and
    every assertion below would pass on an empty denominator.

    The hook line is what makes the assertion below about SIZE and not about
    reachability: `validate_memory_index.py` now also reports a topic file that no
    index line names (#2399), and an unhooked fixture would report that finding on
    the ledger stem too — turning `topic_errors("memory-md-ledger") == []` red for a
    reason this node has never asked about. Hooking it keeps the fixture a valid
    memory root, so a clean report means the derived bound was applied and nothing
    else.
    """
    root = tmp_path / "lloyd"
    (root / "memory").mkdir(parents=True)
    (root / "MEMORY.md").write_text(
        "---\ntype: note\n---\n\n# Lloyd Long-Term Memory\n\n"
        "## Infra\n- [project] **Probe rule.** A non-empty set is the positive "
        f"control. → topics/{slug}\n",
        encoding="utf-8")
    (root / "memory" / f"{slug}.md").write_text("x" * size, encoding="utf-8")
    return root


def test_the_validator_measures_a_ledger_against_the_same_bound(tmp_path):
    """The same property, read at the surface that reports it rather than refusing.

    `scripts/memory/validate_memory_index.py` compared every topic against
    `TOPIC_FILE_CEILING_BYTES` with its own copy of the comparison, so a guard that
    allows a 40,000 B ledger while the validator still calls 32,768 B an error is a
    green write lane feeding a red nightly report — which is the whole point of the
    item (the wall is ~4 curation nights away at §2's 10-row cap). Both sides now
    ask `ceiling.topic_ceiling()`; this node holds one size, 40,000 B, and demands
    opposite verdicts from the two stems that differ only in whether they are a
    ledger.
    """
    def topic_errors(slug: str) -> list[str]:
        root = _fixture_vault(tmp_path / slug, slug, 40_000)
        proc = subprocess.run(
            [sys.executable, str(VALIDATOR), "--root", str(root), "--json"],
            capture_output=True, text=True, timeout=120)
        report = json.loads(proc.stdout)
        assert report["topic_files"] == 1, (
            f"the validator saw no topic file under {root}, so a 0-error answer "
            f"proves nothing: {report}")
        return [e for e in report["errors"] if "topic file" in e]

    assert topic_errors("memory-md-ledger") == [], (
        "a 40,000 B ledger is inside its derived bound, so the report must "
        "stay clean — at the base blob this same fixture reported the shared 32,768 B "
        "topic ceiling as an error")
    ordinary = topic_errors(ORDINARY)
    assert len(ordinary) == 1 and "32,768 B topic ceiling" in ordinary[0], ordinary


# ── clause 5: the prose a curator follows states the bound the code enforces ──

def _assert_no_ledger_ceiling_claim(rel: str, text: str) -> None:
    """Fail if any line of `text` states a ledger's cap as a figure the guard does not
    enforce — the shared topic ceiling (32,768) or either product of the retired 3x
    multiple (76,800 / 49,152) — and prove the check can fire AND can hold its peace.

    Two controls per arm, one per direction, because a narrowed ban has two ways to be
    wrong and the corpus proves neither. The first is the positive control — the pattern
    must match a synthetic sentence of exactly the shape the ban forbids, or the 0-hit
    result below is the grep that reads as a clean bill of health while matching nothing.
    The second is the negative one: the same predicate must stay silent on the correct
    sentence about an ordinary topic file, which is the over-broad ban the review of
    round SM_20261006_015104 refused this file for. A check with only the first control
    would have passed with the over-broad version still in it.

    The second arm is #3282's, and it is what the first arm alone could not catch: §1 and
    §5 of the curation skill were corrected off the 32,768 claim in #2212 and then taught
    the NEXT wrong number for a week, because a ban on one stale figure is silent about its
    successor. Both arms carry their own controls for that reason — a retired-cap arm with
    no positive control is a 0-hit nobody can distinguish from a typo.
    """
    assert _states_a_ledger_cap_at_32768(
        "the ledger is bounded by the 32,768 B topic-file ceiling"), (
        "the predicate does not fire on the sentence clause 5 bans, so every 0-hit "
        "below proves nothing")
    assert not _states_a_ledger_cap_at_32768(
        "an ordinary topic file is bounded by the 32,768 B topic-file ceiling"), (
        "the predicate fires on a correct sentence about a non-ledger topic, which is "
        "the over-broad ban the review of SM_20261006_015104 named")
    # #3282's arm. The positive control is the retired skill's own §1 wording, quoted from
    # vault 4a5cba3f's copy of the file, so the pattern is proven against the sentence this
    # item actually retired rather than against a made-up one. The negative control is the
    # corrected §5 wording, which names the derivation and no product.
    assert _states_a_ledger_cap_at_a_retired_figure(
        "Its cap is derived: 76,800 B for `memory-md-ledger` (3 x `MEMORY.md`'s ceiling)"), (
        "the retired-cap predicate does not fire on the sentence #3282 removed, so the "
        "0-hit below is a pattern nobody has shown can fire")
    assert not _states_a_ledger_cap_at_a_retired_figure(
        "Its cap is whatever ledger_ceiling() answers tonight: LEDGER_MULTIPLIER x "
        "MEMORY.md's ceiling"), (
        "the retired-cap predicate fires on the corrected sentence, which states the "
        "derivation and no product — the over-broad ban this file already refuses twice")
    assert text, f"{rel} is empty, so the 0-hit result below proves nothing"
    hits = [line for line in text.splitlines() if _states_a_ledger_cap_at_32768(line)]
    assert not hits, (
        f"{rel} still states a live ledger's cap as the shared topic ceiling: "
        f"{hits[0].strip()[:200]!r}")
    retired = [line for line in text.splitlines()
               if _states_a_ledger_cap_at_a_retired_figure(line)]
    assert not retired, (
        f"{rel} still states a live ledger's cap as a figure the 3x multiple produced, "
        f"which #3015 retired on 2026-10-19: {retired[0].strip()[:200]!r}")


def _module_docstring(rel: str) -> str:
    """The module docstring of repo file `rel` — the prose a person reads first.

    The ban is scoped to it deliberately, not to the whole file. `memory_ledger.py`
    is 345 lines, and a line of it may legitimately discuss the shared ceiling when
    it is talking about an ordinary topic file; a guard that fires on a sentence that
    is *correct* is a guard somebody switches off. The clause's claim is about the
    sentence that calls a ledger a 32,768-byte topic file, and the docstring is that
    sentence. The two asserts below are what make the narrower slice honest: an empty
    or wrong slice would also produce a clean 0-hit.
    """
    import ast
    src = (ROOT / rel).read_text(encoding="utf-8")
    doc = ast.get_docstring(ast.parse(src))
    assert doc, f"{rel} has no module docstring, so the slice below is empty"
    assert "ledger" in doc.lower(), (
        f"{rel}'s docstring never mentions ledgers — this is the wrong slice, and a "
        "0-hit in it would prove nothing about the sentence the clause bans")
    return doc


#: The §5 curation skill is vault content: outside this repo, outside this diff, on
#: vault main since `87e4c6e1` (landed by the nightly pre-flight, not by a `vault_land`
#: event naming #2212 — human clause 4). Clause 5's corpus is that one file, so this
#: clause needs two nodes and neither one is a skip.
#:
#: The previous round had ONE node that opened the vault path and called `pytest.skip`
#: when it was not there. The review of SM_20261006_015104 refused that as a test-honesty
#: defect, and it was right twice over: under the gate HOME is the round home and
#: `~/obsidian` does not exist, so the node skipped on every rung while reading like an
#: assertion — and `scripts/automod/reasoning_bank.py`'s own rule says "a clause pinned
#: only by a live_vault / skipped test is pinned by nothing under the gate". Converting
#: the skip into a `live_vault` marker alone would have satisfied the first half and
#: stayed inside the second.
#:
#: So the ban runs over a committed copy of the whole file, the way #1938, #2119, #2240
#: and #2255 each pinned a measurement the gate could not reach — see
#: `tests/fixtures/.gitignore`, whose reason is literally this one: the gate runs with
#: HOME at the round home, "a node that opened it would skip, and a skipping node pins
#: nothing". The whole file, not an extract: an extract of a prose ban is the exact
#: shape that can hide the offending line, and a whole copy costs nothing an extract saves.
#:
#: What the frozen corpus cannot do is notice the LIVE file drifting, so that is the
#: `live_vault` node's whole job — the marker `pytest.ini` registers for "assertions
#: about a file an hourly autoresearch promotion or a nightly job can rewrite between
#: rounds", deselected by the gate (`scripts/automod/gate.py:TESTS_MARK_EXPR`) because a
#: round home has no vault to read. Read them as a pair: the gate node proves the ban is
#: real and the corpus it was corrected to is clean; the marked node proves the frozen
#: corpus is still what the nightly actually reads.
SKILL_WITNESS = Path(__file__).parent / "fixtures" / "step_2a_ter_curation_witness_2212.md"


# ---- the corpus's whole-file witness: string identity, never a size (#3904) ----------
#
# The byte pin this file carried from #2212 to #3904 — the corpus's length and its newline
# count, each compared to a typed literal — existed for one reason, stated in the comment
# that held it: a partial copy would turn the 0-hit absence greps into a coverage gap. It
# bought that guarantee with a number, and a number in a test is a number someone must
# re-measure. Ten vault commits in five weeks each moved it by hand — #3896 alone moved
# sixteen digit-bearing lines of this file — and #3764 measured the resulting failure as
# asymmetric: re-copying the fixture without moving the literals reddened the gate's nodes,
# moving the literals without re-copying reddened one node whose message quoted a number its
# own assert never checked.
#
# The three constants below buy the same guarantee from string identity. They are the
# corpus's opening bytes and the two ends of its section spine: a copy that starts inside the
# file loses the front matter and the first heading, a copy that stops partway loses the
# last, and a copy whose sections are re-headed or re-ordered loses one of them too. None of
# them moves when the skill's prose grows, which is the whole of what a re-freeze used to
# have to hand-carry.
# The ten re-freezes this witness has needed, each of which was a vault commit that could
# not stage a `tests/` path, so the pairing fell to a code round: #2284 (`3c1c9515`,
# 2026-10-06), #2415 (`d13514fa`), #2468 (`42298875`), #2540 (`72db44a1`), #2628
# (`a70fba1d`), #3282 (`6da288e1`), #3440 (`a47f9d22`, 2026-10-30), #3719 (`a4473fda`),
# #3764 (`029f8321`, 2026-11-04) and #3896 (`9e9eec5e`, 2026-11-07, the day #3904 was
# filed). What each vault commit changed is written in the commit and in the prose pins
# below that name the strings a freeze carried in; what each commit MEASURED — the byte and
# newline counts this file used to state — is this file's own history at HEAD, reachable
# with `git log -p -- tests/test_memory_ledger_bound.py`. Those figures are deliberately
# absent from this file now: #3282's triage records a freeze that carried a byte count
# quoted from an item's prose instead of the new file's, and #3719 closed `done` on a
# literal a later freeze then left stale, so a superseded size in prose here is not history
# but the third stale receipt this file has repeatedly had to delete.
WITNESS_FRONT_MATTER = "---\nsegment: skills\n"
#: The corpus's section spine: every `^## ` heading of the skill, in the order the skill
#: puts them. The WHOLE spine and its ORDER are the anchor, not just its two ends, because
#: the ends cannot see the middle: a copy missing a MIDDLE section starts at the right
#: front matter, opens with `## 0` and closes on the last heading, so it clears both and the
#: 0-hit absence greps in the
#: corpus node then certify a slice as the whole skill — the interior-omission gap the retired
#: byte pin was written against, back in through a different door. A spine is still identity,
#: not extent: a vault commit that adds, renames or reorders a section moves one line of this
#: tuple and nothing else, so the re-freeze stays one file.
WITNESS_SECTION_SPINE: tuple[str, ...] = (
    "## 0. When it runs",
    "## 1. The ledger",
    "## 2. Tonight's work, bounded",
    "## 3. Archive, never delete",
    "## 4. Report",
    "## 5. `MEMORY.md`, when its own marker opened the step",
    "## The `null` is not a zero (#2230)",
    "## The USER.md reason ledger (#1488)",
)
#: The two ends of the spine, named because each diagnoses a DIFFERENT mistake — a first
#: heading that is not `## 0` means the copy starts inside the file, a last heading that is not
#: the ledger section means it stops short — while the whole-spine equality below is what
#: catches a copy that lost or reordered something in between.
WITNESS_FIRST_HEADING = WITNESS_SECTION_SPINE[0]
WITNESS_LAST_HEADING = WITNESS_SECTION_SPINE[-1]

#: The banned §1 sentence, spelled with THIS corpus's own stem. It is the positive control
#: that keeps the corpus node's 0-hit greps honest, and it lives here rather than inline in
#: the node because #3904's other rule is that the node freezing the corpus types no size
#: figure at all — and this sentence is the banned claim, which states one.
CAP_CLAIM_SENTENCE = "`memory-md-ledger` is bounded by the 32,768 B topic-file ceiling"

#: The negative control for the same ban: #2425's front-matter prose, which mentions a
#: template without copying one, and which the ban must therefore be allowed to survive.
#: #3904 moved it out of the node for the same reason as the control above.
FRONT_MATTER_PROSE = (
    "a file you create under `lloyd/reviews/` opens with the `---` front-matter block and "
    "is scanned by the same gate as its fenced siblings"
)


def _witness_wholeness_failure(text: str) -> str:
    """Why the frozen corpus is NOT a whole copy of the skill, or `""` when it is.

    Identity anchors only — no number is consulted, so nothing here is re-measured when the
    skill grows. This is a function rather than a literal for the same reason: taking the
    spine equality — the whole spine, not just its two ends — is what makes a copy that lost a
    MIDDLE section fail it as well, which is the property the byte pin used to be the node's
    only witness of and a first-and-last check does not have.
    `test_a_copy_that_is_not_the_whole_skill_reddens_the_corpus_node` proves it bites.
    """
    if not text.startswith(WITNESS_FRONT_MATTER):
        return (f"its opening bytes are not the skill's front matter "
                f"{WITNESS_FRONT_MATTER!r} — the copy starts inside the file")
    headings = [ln for ln in text.splitlines() if ln.startswith("## ")]
    if not headings:
        return "it carries no `^## ` section heading at all, so it cannot be the whole file"
    if headings[0] != WITNESS_FIRST_HEADING:
        return (f"its first section heading is {headings[0]!r}, not "
                f"{WITNESS_FIRST_HEADING!r} — the copy starts inside the file")
    if headings[-1] != WITNESS_LAST_HEADING:
        return (f"its last section heading is {headings[-1]!r}, not "
                f"{WITNESS_LAST_HEADING!r} — the copy stops short of the end of the file")
    if tuple(headings) != WITNESS_SECTION_SPINE:
        missing = [h for h in WITNESS_SECTION_SPINE if h not in headings]
        extra = [h for h in headings if h not in WITNESS_SECTION_SPINE]
        why = ("; ".join(filter(None, (
                    f"missing {missing[0]!r}" if missing else "",
                    f"unexpected {extra[0]!r}" if extra else "")))
                or "every section is present but they are not in the skill's order")
        return f"its section spine is not the skill's: {why}"
    return ""


def test_the_curation_skill_witness_carries_no_ledger_cap_at_the_topic_ceiling():
    """Clause 5, the half that runs inside the gate.

    §1 once told the curator a ledger "is bounded by the topic-file ceiling" and to report
    the `ledger: at ceiling` note against that number; §5 repeated both for
    `memory-md-ledger`. A nightly that followed that text stopped the audit at the ceiling
    and asked for a split that `LEDGERS` cannot read back — before the code ever refused
    anything.

    The asserts, in the order that makes each one falsifiable:
      * the corpus is the whole file, certified by string identity rather than by extent: it
        opens with the skill's own front matter and its section spine equals
        `WITNESS_SECTION_SPINE`, section for section and in order, and it names
        `topics/memory-md-ledger`, so a 0-hit below cannot be a wrong path, an empty slice or
        a copy that stopped partway. #3904 retired the byte pin that used to stand here
        because a pin that must be re-measured is a receipt that goes stale on schedule: the
        only size this node states is in its failure message, rendered from `len(raw)` and
        `text.count(chr(10))` at the moment of the assert, so the figure a red run prints is a
        measurement of these bytes and there is nothing here for the next re-freeze to forget;
      * no LINE states a ledger's cap as the shared topic ceiling —
        `_assert_no_ledger_ceiling_claim` carries its own positive and negative control, so the
        pattern is proven able to fire and unable to fire on the correct ordinary-topic
        sentence;
      * the predicate is called in-file on both sides of the line it must draw against THIS
        corpus's own vocabulary, not only #2212's originals: the banned sentence, spelled with
        the drifted corpus's stem and held in `CAP_CLAIM_SENTENCE` because this node types no
        size figure, and the negative control `FRONT_MATTER_PROSE` — #2425's front-matter
        prose, which names no cap and must stay silent;
      * the phrase the false instruction ended with ("split owed") is gone, which is the
        behaviour §1 was sending a curator off to do;
      * the derivation that REPLACES every cap figure is present (`LEDGER_MULTIPLIER`,
        `memory_ceiling` and `ledger_ceiling`), because clause 5 asks that the prose name
        where the cap comes from rather than merely omit an old one — and since #3282 the
        thing it names is the derivation, not the product of a multiple that has since
        moved once already;
      * no line states a ledger's cap as either product the retired 3x multiple produced
        (76,800 or 49,152), which is #3282 clause 1's half of the same ban: a corpus can
        be clean of 32,768 and still teach the next wrong number, which is exactly what
        this one did for the six days between #3015 raising the multiple and this item;
      * the text each later re-freeze carried in is present verbatim: the §2a-ter bullet
        vault `e45a6b6c` added, both hunks vault `5c6793be` (#2425) added, and the two
        sentences vault `acede7e9` (#2626) added — §4's same-run orphan-ownership
        paragraph and §5's over-width-anchor ruling. #2284
        re-froze this witness WITH that bullet rather than reverting the prose, and a corpus
        of the right shape alone could be satisfied by other bytes — naming the text is what
        makes "the freeze kept the prose" a fact about these bytes. It also says which
        corpus is being read: the node that byte-compares this file to the live skill is a
        `live_vault` node the gate deselects, so inside a gate these literals are the only
        evidence that the frozen corpus is the post-#2626 one.

    None of that is asserted against the live vault, and that is the honest limit of a
    repo node: it pins this corpus. `live_vault` below is what keeps the pin from
    becoming a fossil.
    """
    assert SKILL_WITNESS.is_file(), (
        f"{SKILL_WITNESS.name} is the committed copy of the §5 curation skill; without "
        "it clause 5's corpus is a vault file the gate cannot open")
    raw = SKILL_WITNESS.read_bytes()
    text = raw.decode("utf-8")
    # The whole-file witness, with no number in it (#3904). What stood here was the corpus's
    # length and its newline count, each compared to a typed literal, and the reason the node
    # pinned anything at all is in the message below: a partial copy turns the 0-hit greps
    # into a coverage gap. A number bought that guarantee at the price of being re-measured at
    # every one of the ten re-freezes the ledger above names — and it was measured wrong often
    # enough that #3282 and #3719 each record a freeze that carried the previous item's figure
    # instead of the new file's. The identity anchors in `_witness_wholeness_failure` buy that
    # property from the bytes themselves: the front matter and the first heading say the copy
    # starts at the top, the last heading says it reaches the end, and the equality of the
    # whole spine says nothing between them was cut or reordered — and
    # `test_a_copy_that_is_not_the_whole_skill_reddens_the_corpus_node` proves all four bite.
    #
    # The size is not gone from the report, only from the source. Bytes and not characters:
    # the file is full of em dashes, so a character count reads short of `wc -c`, and the
    # failure message renders `len(raw)` and `text.count(chr(10))` at the moment the assert
    # fires. A red run therefore still prints what the corpus measures and can print nothing
    # else, which is the difference between a measurement and a quotation — the thing the ten
    # entries in the ledger above kept getting wrong.
    # `test_the_witness_receipt_never_lies_about_the_corpus` and
    # `test_the_re_freeze_is_a_measurement_taken_off_the_file_it_freezes`, both below, are what
    # keep this node's receipt rendered rather than retyped.
    failure = _witness_wholeness_failure(text)
    assert not failure, (
        f"{SKILL_WITNESS.name} is {len(raw):,} B / {text.count(chr(10))} lines and is not the "
        f"whole skill file: {failure} — a partial copy would make the 0-hit greps below a "
        "coverage gap rather than a clean result")
    assert "topics/memory-md-ledger" in text and "ledger" in text.lower(), (
        f"{SKILL_WITNESS.name} does not name a ledger, so it is the wrong corpus")
    # Wholeness is a receipt for a copy, and a receipt cannot say what was written: a corpus
    # of the right shape carrying the OLD §5 wording would satisfy the anchors above and
    # still tell the nightly to remember the rule. So the corpus is named by the two strings
    # #2540 put into §5 — the refusal line the script now prints, and the framing that
    # replaced the remembered one — the way the assert above names it by
    # `topics/memory-md-ledger` and by its section spine.
    assert "disposition first, or --force" in text, (
        f"{SKILL_WITNESS.name} does not carry the #2415 refusal line §5 now quotes, so the "
        "corpus above is not the post-#2540 one it claims to be")
    assert "Disposition before retire is enforced by the script, not remembered by the " \
           "run (#2415, mechanical since #2540)" in text, (
        f"{SKILL_WITNESS.name} still frames disposition as something the run remembers")

    _assert_no_ledger_ceiling_claim("step-2a-ter-curation.md (committed witness)", text)

    # The helper's arms called from this node, on sentences built from THIS corpus's
    # vocabulary. Its own controls spell #2212's originals — the sentence it was written
    # against and the ordinary-topic sentence it must not fire on — and those two literals
    # have not moved since. What nothing has checked is the predicate against the prose this
    # re-freeze added: #2425's front-matter paragraph is the newest text in the file, it is
    # full of gate vocabulary and byte-0 talk, and if `THIRTY_TWO_K` or the ledger term were
    # ever widened it is the neighbour that would start firing. Both directions, because a
    # one-sided call would let a widened predicate through while the ban still read green.
    # The stem is taken OUT of the control sentence, never typed here: a literal
    # written by hand would be a token the assert above already guarantees (it names
    # `topics/memory-md-ledger`, which contains any bare stem), so the arm could not
    # fail and the control below would read green on a sentence this corpus never
    # contained — the vacuity #3561 clause 2's control was booked for.
    _cap_stem = re.search(r"`([^`]+)`", CAP_CLAIM_SENTENCE)
    assert _cap_stem, (
        f"{CAP_CLAIM_SENTENCE!r} no longer spells its ledger stem in backticks, so the "
        "control below has no stem to be checked against")
    assert _cap_stem.group(1) in text, (
        f"the stem {CAP_CLAIM_SENTENCE!r} is spelled with does not occur in this corpus, "
        "so the control below fires on a sentence these bytes could never have contained")
    assert _states_a_ledger_cap_at_32768(CAP_CLAIM_SENTENCE), (
        "the predicate no longer fires on the banned sentence spelled with this corpus's "
        "own stem, so the 0-hit above proves nothing about the drifted text")
    assert not _states_a_ledger_cap_at_32768(FRONT_MATTER_PROSE), (
        "the predicate fires on #2425's front-matter prose, which states no cap at all — "
        "the over-broad ban SM_20261006_015104 refused this file for, re-imported by the "
        "drift it now reads")

    assert "split owed" not in text, (
        "the completion-note instruction is back to telling a curator to split a live "
        "ledger, which `LEDGERS` reads only one file per index")
    # The figures the corrected prose states (#3282 clause 4): the three names of the
    # derivation, and no retired product. This arm exists because a 0-hit ban is satisfied
    # by prose that simply dropped every cap sentence, and the derivation is what the
    # curator has to be left with to go and ask for the number.
    for figure in ("LEDGER_MULTIPLIER", "memory_ceiling", "ledger_ceiling"):
        assert figure in text, (
            f"the witness never states {figure!r}, so the bans above could be reading "
            "prose that dropped every cap sentence — a coverage gap reporting itself as "
            "a clean bill of health, which is the failure #3015 is about")
    # The sentence #2284's own re-freeze carried into this corpus. It retires nothing the
    # ban cares about and states no cap, so it is safe to pin — and pinning it is what
    # makes "we kept the prose rather than reverting it" a fact about these bytes.
    assert ("Row coverage, not the byte cap, is what gates retirement on `MEMORY.md`"
            in text), (
        "the bullet vault `e45a6b6c` added to §2a-ter is not in the witness, so this "
        "corpus is the pre-#2284 text: the freeze was made by reverting the skill, which "
        "is the disposition this item explicitly did NOT take")

    # Both hunks vault `5c6793be` (#2425) added to the skill and #2468 re-froze here: §3's
    # front-matter paragraph for a CREATED `lloyd/reviews/` file, and the Archive bullet's
    # clause pointing a curator at that block when it creates `memory-md-retired.md`. Pinned
    # by name for the reason the bullet above is, plus one that only appears at a gate: the
    # node which proves these bytes are the live ones carries `live_vault` and the gate
    # deselects it, so inside a gate a literal is the only thing that can tell a re-freeze
    # that carried the prose forward from a freeze made by reverting the skill. Neither
    # states a cap or a ledger bound — fencing a created archive is the vault-wide OKF gate's
    # business — which is both what made them safe to pin and what let the ban be
    # re-adjudicated as intact over the new corpus rather than weakened by it.
    assert ("**A file you *create* under `lloyd/reviews/` opens with the `---` "
            "front-matter block its fenced siblings carry**" in text), (
        "section 3's #2425 front-matter paragraph is not in the witness, so this corpus is "
        "the pre-#2425 text again — the same regression #2284 was filed against, one freeze "
        "later")
    assert ("if it does not exist yet, §3's front-matter block above" in text
            and "created by the same hand and scanned by the same gate" in text), (
        "the Archive bullet never gained its #2425 clause, so the witness still sends a "
        "curator to create `lloyd/reviews/memory-md-retired.md` without the block section "
        "3 now requires — the unfenced archive that turned the vault-wide OKF gate red")

    # The two sentences vault `acede7e9` (#2626) added and #2626's re-freeze carried in:
    # §4's rule that an `orphan rows:` after-figure THIS run caused is its own work to
    # finish, and §5's that an over-width `anchor:` is a typo to re-point. Pinned by name
    # for the reason given above — the wholeness anchors alone would be satisfied by the old
    # text at any length, and the node that could tell the two apart is the
    # `live_vault` one the gate deselects. Neither states a cap: the first is about who
    # owes a disposition, the second about a field the joining function can never emit, so
    # pinning them leaves the ban's corpus the same one it re-adjudicated over.
    assert ("An `orphan rows:` after-figure this run caused by rows it wrote itself is "
            "this run's work to finish before the `curation:` block is filed" in text), (
        "section 4 never gained its #2626 paragraph, so this corpus is the pre-`acede7e9` "
        "text padded to the new size — a freeze made by editing the copy rather than by "
        "copying the skill")
    assert ("An `anchor:` field longer than 60 characters is a typo to re-point, not "
            "coverage owed (#2626)" in text), (
        "section 5 never gained its #2626 over-width-anchor ruling, so the witness still "
        "sends a curator to file a ledger bug over a 3-character authoring typo")

    # §5's retirement bullet as vault `c04c2241` (#3561) rewrote it, pinned by name for the
    # same reason #2626's two sentences are. What it replaced was the 2026-09-25 `8a414797`
    # instruction that a retired line's topic file "stays where it is … never touch the
    # file": followed, it leaves the file on disk with no index line, which is the exact
    # state `validate_memory_index.py`'s unlinked arm reports — two nightly commits were
    # red on it, and the skill was telling every later curator to produce more. The bullet
    # states no cap and no ledger bound, so pinning it leaves the ban re-adjudicating over
    # the corpus it was cleared against. It is pinned on the bullet's opening and on its
    # replacement clause rather than on its grep sentences, which are the part #3561's own
    # review found published a false witness and rewrote: a pin on prose another round is
    # still correcting is a freeze that cannot land (#3719 clause 4).
    assert ("**A retirement never leaves its topic file unlinked (#3561).**" in text
            and "This bullet replaces the 2026-09-25 instruction" in text), (
        "section 5's retirement bullet is the pre-#3561 text, so this corpus still orders a "
        "curator to retire a line while leaving its topic file under `lloyd/memory/` "
        "unlinked — the instruction that reddened `validate_memory_index.py` twice")

    # The same bullet's MEASUREMENT, as vault `8b0c88ee1` corrected it (#3561's follow-up,
    # #3896 clause 1). The two asserts above deliberately stopped short of the bullet's grep
    # sentences: #3719 clause 4 ruled "a pin on prose another round is still correcting is a
    # freeze that cannot land", and at that moment the sentence was wrong — it published the
    # retired-topics grep as answering nothing in `~/lloyd` when it answers one file. That
    # reason expired with the correction, so the pin now reaches the measurement itself, on
    # both halves of what `8b0c88ee1` wrote, and on the absence of the claim it replaced. The
    # absence is the load-bearing one: a witness of the right shape carrying the old wording
    # would satisfy every byte and shape pin in this node and still teach the nightly a
    # measurement that was measured against a different tree — and the cheapest way to turn
    # the `live_vault` drift node green is to revert the vault line, which is the disposition
    # #3896 refuses because #3855 falsified it.
    assert "answers exactly one file" in text and (
            "`tests/fixtures/step_2a_ter_curation_witness_2212.md`" in text), (
        "section 5's retirement bullet no longer states that the retired-topics grep answers "
        "exactly one file and names it as this witness, so the corpus is the pre-`8b0c88ee1` "
        "text — the one that published the grep as empty and made this very fixture the "
        "reason it was not")
    assert ("**Its disposition is settled (#3855):" in text
            and "is not to be emptied, moved or trashed**" in text), (
        "section 5's retirement bullet never gained its #3855 disposition sentence, so this "
        "corpus still leaves a run reading the retired-topics directory as something its "
        "retirement has to clean up")
    assert "is empty in `~/lloyd`" not in text, (
        f"{SKILL_WITNESS.name} still carries the falsified retired-topics claim, which is "
        "the sentence vault `8b0c88ee1` exists to remove — re-freezing to bytes while the "
        "stale measurement rides along is a green size pin over a corpus that lies")


def test_a_copy_that_is_not_the_whole_skill_reddens_the_corpus_node(tmp_path, monkeypatch):
    """#3904 clause 3: the number-free witness has to bite, or the ban lost its guard.

    Retiring the byte pin is only safe if the anchors that replaced it fail on the same mistake
    the pin failed on. A partial copy IS that mistake: the 0-hit greps that follow the wholeness
    assert in the corpus node are satisfied by any copy that happens to omit the banned line, so
    a witness that is not the whole file turns a clean result into a coverage gap — the exact
    failure the retired pin's own message named.

    Asserting on the helper's return value would prove only that a helper is strict, so this node
    runs the GATE-RUN node itself: `SKILL_WITNESS` is redirected at a copy under `tmp_path` and
    `test_the_curation_skill_witness_carries_no_ledger_cap_at_the_topic_ceiling` is called, which
    is what `pytest -m 'not live_vault and not fault_injection'` does of it. The four cases are
    the four ways a copy can be incomplete. The middle-deletion one is the case #3904's first
    gate was refused over: a copy with §3 cut out still opens with `## 0` and still ends on the
    ledger section, so the two ENDS of the spine clear it, and the assert after the loop pins
    which anchor owns it — the spine's equality, because at the anchor level that copy is
    otherwise indistinguishable from the whole skill. (The corpus node additionally reddens it on
    §3's #2425 prose pin, an independent second catch; the point here is that the WHOLENESS assert
    no longer needs a figure to reject it.) The first assert below is this node's negative
    control — pointed at the real fixture, the corpus node must NOT raise — so no red case can be
    vacuous by way of a corpus node that always raises. Nothing is written to the tracked fixture,
    so the node stays green whatever the skill grows to.
    """
    corpus = SKILL_WITNESS.read_text(encoding="utf-8")
    module = sys.modules[__name__]

    def corpus_node_verdict(text: str) -> str:
        """The corpus node's own report on `text`: its failure message, or `""` when the node
        passes. The node reads one thing — `SKILL_WITNESS` — so redirecting that name at a
        temporary file runs the real node, its anchors and greps and all, over a synthetic
        corpus."""
        copy = tmp_path / "synthetic-corpus.md"
        copy.write_text(text, encoding="utf-8")
        monkeypatch.setattr(module, "SKILL_WITNESS", copy)
        try:
            test_the_curation_skill_witness_carries_no_ledger_cap_at_the_topic_ceiling()
        except AssertionError as exc:
            return str(exc)
        finally:
            monkeypatch.undo()
        return ""

    assert corpus_node_verdict(corpus) == "", (
        "the corpus node fails on the real frozen corpus, so every red case below would pass for "
        "the wrong reason")

    cases = {
        # A copy that stopped partway: everything up to, but not including, the last section.
        "truncated before its last section": corpus[: corpus.rindex(WITNESS_LAST_HEADING)],
        # A copy taken from the middle: the body from its first heading down, front matter gone.
        "started inside the file": corpus[corpus.index(WITNESS_FIRST_HEADING):],
        # A copy that lost a section from between the spine's two ends: both ends intact.
        "lost a middle section":
            (corpus[: corpus.index("## 3. Archive, never delete")]
             + corpus[corpus.index("## 4. Report"):]),
        "a whole-file replacement of unrelated prose":
            "---\nsegment: skills\n## 0. When it runs\n\nunrelated\n",
    }
    for label, partial in cases.items():
        assert corpus_node_verdict(partial), (
            f"a copy {label} passed the corpus node, so "
            "test_the_curation_skill_witness_carries_no_ledger_cap_at_the_topic_ceiling's 0-hit "
            "greps are a coverage gap that reports itself as clean again — if a number has to "
            "come back here, it is measured off the file, never typed")

    # Which anchor owns the interior case. The corpus node has prose pins that a §3 deletion
    # would trip anyway, so the MESSAGE is checked: the whole-file witness has to be what spoke,
    # or the anchors are still ends-only and the gap this node exists to close is open.
    interior = corpus_node_verdict(cases["lost a middle section"])
    assert "section spine" in interior, (
        f"the corpus node rejected the middle-deletion copy with {interior!r}, which does not "
        "name the section spine — so the wholeness witness is not what caught it, and a copy "
        "that lost a section from between the first and last headings is still passing")

    # Which anchor owns an interior omission. The middle-deletion copy clears the front matter
    # and both ENDS of the spine — that is exactly what makes it the hard case — so if the
    # anchor-level verdict on it ever stops naming the section spine, the spine equality has been
    # dropped and the gap #3904 closed is open again with no whole-file witness behind it.
    interior = _witness_wholeness_failure(cases["lost a middle section"])
    assert "section spine" in interior, (
        f"the whole-file witness answered the middle-deletion copy with {interior!r}, which is "
        "not the section-spine anchor, so nothing in the corpus node now rejects a copy that lost "
        "a section from between its first and last headings")


def test_the_witness_receipt_never_lies_about_the_corpus():
    """#3719 clause 3, restated for the receipt #3904 left behind: a measured figure cannot
    lie, so this node's job is to keep the figure measured.

    `test_the_curation_skill_witness_carries_no_ledger_cap_at_the_topic_ceiling` used to
    state the frozen copy's size in four places — its docstring bullet, the measurement
    comment, the assert literal, and inside its own failure message. #3719's triage found
    the fourth site in an item that named only three, and the ten re-freezes this file
    records (#2284, #2415, #2468, #2540, #2628, #3282, #3440, #3719, #3764, #3896) each had
    to move every one of them by hand. The failure that kept coming back was not a stale
    value but a quoted one: #3282's triage found a freeze carrying a byte count copied out of
    an item's prose, and #3719 closed `done` on a literal a later freeze then left stale. A
    red message quoting a number the assert never checked leaves a reader unable to tell a
    bad corpus from a bad test, which is the #3070 class this file keeps running into.

    So the claim is still about AGREEMENT and still names no byte count, which is what keeps
    it a guard rather than a fifth site a re-freeze has to remember. What it grades changed
    with the receipt: the corpus node no longer has four figures to reconcile, it has one
    rendering and no literals. Seed a typed size into that node — the retired assert, or a
    size written into its prose — and this goes red. That is the half the four digit-requiring
    anchors used to buy, and the reason they could be retired rather than merely deleted.
    """
    src = inspect.getsource(
        test_the_curation_skill_witness_carries_no_ledger_cap_at_the_topic_ceiling)
    typed = typed_size_statements(src)
    assert not typed, (
        "the node that freezes the witness has a hand-typed size in it again ("
        + named_typed_sizes(typed)
        + f") — and {SKILL_WITNESS.name} is whatever the last copy left it, so that figure is "
        "a receipt this file has to remember to re-measure, which is how #3282's and #3719's "
        "freezes came to quote an item instead of the file")
    assert "raw = SKILL_WITNESS.read_bytes()" in src, (
        "the corpus node no longer reads the witness's own bytes into `raw`, so the size its "
        "failure message prints cannot be a measurement of this file")
    for rendering in ("{len(raw):,}", "{text.count(chr(10))}"):
        assert rendering in src, (
            f"the corpus node's failure message no longer renders {rendering!r} out of the "
            "bytes it just read, so a red run is quoting a figure from somewhere else")


def test_the_re_freeze_is_a_measurement_taken_off_the_file_it_freezes():
    """#3896 clause 3, restated for what #3904 left behind: the corpus's size may be
    measured by two instruments, but it may be typed by none.

    Every recurrence item on this witness — #2284, #2468, #2542, #2626, #2628, #3719, #3764,
    #3896 — ended with the same instruction, "re-measure the byte pin in the same change", and
    every one of them was written by a round that had just measured a number. The instruction
    was never the missing thing; the missing thing was a check able to tell a MEASURED figure
    from a QUOTED one. No check can do that while the figure is a bare literal: the same token
    came out of `wc -c` on the corpus and out of the byte count in an item's prose, which is
    how #3719 closed `done` on a literal a later freeze left stale, and — once the witness was
    byte-identical to the live skill — `diff -q` could not tell those two freezes apart
    either, because both are green. #3904 retired the literal, which retires the ambiguity
    with it. Three claims remain, each taken from the file by an instrument other than the one
    the frozen node uses, so a single bad read cannot satisfy all of them:

      * `wc -c` on the witness equals `len(SKILL_WITNESS.read_bytes())` — one corpus counted
        by two programs, which is what makes the figure the corpus node prints in its failure
        message a measurement of the file rather than a restatement of this one;
      * the node that freezes the corpus types no size of any shape, in code or in prose.
        `test_the_witness_receipt_never_lies_about_the_corpus` grades the same property from
        the other side — that the receipt renders — and a byte literal seeded into the corpus
        node reddens both, which is the guard this node used to buy with arithmetic on the
        previous freeze's delta;
      * no spelling of the corpus's current size — plain, comma-separated, or underscored —
        appears anywhere in this file. That arm used to name the SUPERSEDED figure, computed
        as the current size minus the delta of the previous freeze, because naming a stale
        number outright would have put another receipt in the file it polices. With no
        current figure typed anywhere there is no successor to chase either, and the
        generalisation is what stops the next freeze typing one. If a future freeze's size
        happens to collide with an unrelated number in this file, this arm goes red quoting
        its own measurement — a clearer failure than a stale one.

    This is the portable half of the pairing. The `live_vault` node further down is the same
    byte comparison against the OTHER copy and is what no automod gate can run
    (`scripts/automod/gate.py::TESTS_MARK_EXPR` deselects the marker, as that node's own
    docstring records), which is the reason an eighth drift of this file reached a nightly
    pre-flight instead of a promotion gate.
    """
    real = len(SKILL_WITNESS.read_bytes())
    counted = subprocess.run(["wc", "-c", str(SKILL_WITNESS)],
                             capture_output=True, text=True, check=True).stdout.split()[0]
    assert int(counted) == real, (
        f"{SKILL_WITNESS.name} measures {counted} B under `wc -c` and {real} B under "
        "`len(read_bytes())` — two instruments disagreeing about one corpus makes the receipt "
        "in this file a claim about neither of them")

    corpus_src = inspect.getsource(
        test_the_curation_skill_witness_carries_no_ledger_cap_at_the_topic_ceiling)
    typed = typed_size_statements(corpus_src)
    assert not typed, (
        "the node that freezes the witness has a hand-typed size in it again ("
        + named_typed_sizes(typed)
        + f"), and {SKILL_WITNESS.name} is whatever the last copy left — a figure written "
        "into this file is a figure the next re-freeze has to remember, which is the defect "
        "#3282 and #3719 each found a freeze had committed")

    whole_file = (ROOT / "tests" / "test_memory_ledger_bound.py").read_text(encoding="utf-8")
    for spelling in (str(real), f"{real:,}", f"{real:_}"):
        assert re.search(rf"(?<![\d.,_]){re.escape(spelling)}(?![\d.,_])", whole_file) is None, (
            f"{spelling!r} is typed somewhere in this file and it is {SKILL_WITNESS.name}'s own "
            f"current size ({real:,} B), so this file holds a receipt it did not take: the only "
            "size it may state is the one the corpus node renders when its assert fires, and a "
            "freeze's figure belongs to `git log -p` on this file — this one's included")


#: The shape of a completion-note at-ceiling template: `ledger: at ceiling (<bytes> /
#: <denominator>)`. Only the denominator is adjudicated below — the numerator is the run's
#: own byte count, which is the half that is always right.
AT_CEILING_TEMPLATE = re.compile(r"at ceiling \([^/)]*/([^)]*)\)")

#: A byte figure written into that denominator: 4+ digits, comma or no comma. Deliberately
#: looser than the two retired literals, because the defect is a cap REMEMBERED into a
#: template, not the particular number — the next multiplier bump makes `128,000` in a
#: template just as stale as `76,800` became six days after #3015.
BARE_BYTE_FIGURE = re.compile(r"\d[\d,]{3,}")


def _denominator_remembered_a_cap(denominator: str) -> bool:
    """True if an at-ceiling template's denominator states a byte figure of its own.

    The predicate #3282 clause 2 needs, kept as a function so the node below can prove it
    fires. §1's and §5's templates both carried one (`/ 76800 for `memory-md-ledger`,
    49152 for `user-md-ledger`` and `/ 76800 B`), which is how a §4 completion note ends up
    publishing a bound the guard stopped measuring against — the note is written from the
    template, not from the refusal.
    """
    return bool(BARE_BYTE_FIGURE.search(denominator))


def test_the_completion_note_templates_quote_the_guard_rather_than_a_remembered_cap():
    """#3282 clause 2: neither at-ceiling template may hand the §4 note a cap of its own.

    §1's `ledger: at ceiling (<bytes> / <that file's cap — 76800 …>)` and §5's
    `(<bytes> / 76800 B)` are the only route by which a cap reaches a completion note, and
    both hardcoded the figure #3015 retired on 2026-10-19. The harm is dated, not
    hypothetical: `memory-md-ledger` measured 75,906 B on 2026-10-25 — 894 B short of the
    RETIRED 76,800 and 26,494 B short of the 4 x 25,600 B bound the guard enforced then
    (128,000 B since #4881) — so the next pass
    that fills that gap files `at ceiling` against a number nobody checks it against,
    while 26 KB of room stands open. That is #3015's own false-at-ceiling class, reproduced
    one level down: prose corrected in #2212 and a template left quoting the old product.

    Five arms, in falsifiable order:
      * the predicate fires on §5's retired denominator, quoted from the frozen file's own
        template — the positive control that makes the 0-hit below a result, not a typo
        (this is `_assert_no_ledger_ceiling_claim`'s discipline, applied to the new ban);
      * the template exists, TWICE, so a pass cannot be bought by deleting the templates —
        §1 and §5 each contribute one, and the denominators are read out of them rather
        than restated here;
      * neither denominator states a byte figure;
      * and each names where its number comes from (the guard, the refusal, or the command
        it quotes), so the ban cannot be satisfied by a denominator that says nothing;
      * the predicate stays silent on the corrected denominators themselves, which is the
        over-broad-ban direction SM_20261006_015104 refused this file for.

    Read over the committed witness, like clause 5's gate node: `live_vault` byte-equality
    is what makes these bytes the live skill's, and this node is gate-visible precisely so
    a round that breaks the template is caught without a vault to open.
    """
    assert _denominator_remembered_a_cap("76800 B for `memory-md-ledger`"), (
        "the predicate does not fire on §5's retired denominator, so the 0-hit below "
        "proves nothing about the template this item exists to fix")
    assert _denominator_remembered_a_cap(
        "<that file's cap — 76800 for `memory-md-ledger`, 49152 for `user-md-ledger`>"), (
        "the predicate does not fire on §1's retired denominator either, so the ban is "
        "reading only one of the two places the figure was written")

    text = SKILL_WITNESS.read_text(encoding="utf-8")
    denominators = AT_CEILING_TEMPLATE.findall(text)
    assert len(denominators) == 2, (
        f"{SKILL_WITNESS.name} carries {len(denominators)} at-ceiling templates, not the "
        "two §1 and §5 each contribute — a corpus stripped of the templates would satisfy "
        "every absence below by having nothing to check")

    remembered = [d for d in denominators if _denominator_remembered_a_cap(d)]
    assert not remembered, (
        f"an at-ceiling template still hardcodes the figure to report: {remembered[0]!r} "
        "— a §4 completion note written from it states a bound the guard does not enforce")

    for denominator in denominators:
        assert re.search(r"guard|refusal|command|printed", denominator, re.I), (
            f"the template denominator {denominator!r} names no source for its number, so "
            "the ban above could be satisfied by prose that dropped the instruction too")
        assert not _denominator_remembered_a_cap(denominator), (
            f"the predicate fires on the corrected denominator {denominator!r}, which "
            "states a source and no figure — the over-broad ban this file refuses")


# ── #3440: the bytes ONE `checked:` re-stamp may leave on a row ────────────────
#
# §2 item 2 told a curator to "Run each `check` and set `checked:` to today" and bounded
# only WHICH rows get stamped (10 a night), never what one stamp WRITES. Each of those 10
# stamps therefore appends rather than replaces, and the ledger pays for it on every row
# it touches: measured 2026-10-30, a row's `checked:` value averages 300.9 B over 91 rows
# and the file is 86,023 B of the bound `ledger_ceiling('memory-md-ledger')` answers,
# where a date plus one short note is ~40 B. That is #3015's durable fix, named in
# `app/memory_ceiling.py` and left unlanded by #3282.

#: The two halves of the bound, matched loosely on purpose. The defect this pins is a
#: bound that is ABSENT, not one spelled a particular way: the next item that re-wraps the
#: sentence must not have to edit this pattern to be seen by it.
CHECKED_NOTE_CAP = re.compile(r"at most one\b.{0,80}?\b160[- ]char", re.S)
CHECKED_ONE_EARLIER_DATE = re.compile(r"at most one[^.]{0,120}?— earlier:", re.S)


def _states_the_checked_stamp_bound(prose: str) -> bool:
    """True if this stretch of §2 prose bounds what one `checked:` re-stamp may leave.

    Three halves, all required: it is about `checked:` at all, it caps the one note the
    stamp may keep, and it caps the retained history at one earlier-date. Two of the three
    present is the regression this exists to catch — #3282 landed the re-stamp instruction
    without the byte bound, and a predicate satisfied by either half alone would have
    called that green.
    """
    return ("checked:" in prose
            and bool(CHECKED_NOTE_CAP.search(prose))
            and bool(CHECKED_ONE_EARLIER_DATE.search(prose)))


def _skill_check_item(rel: str, text: str) -> str:
    """§2's item 2 line — the one place the bound can live.

    Sliced, not searched over the whole file, for the same reason `_module_docstring`
    slices a docstring: a corpus-wide "is the bound anywhere" is satisfied by a sentence
    about something else, and the rule's whole point is that the run which stamps 10 rows
    tonight meets it by reading the line that tells it to stamp them. Three guards make
    the slice honest, because an empty or mis-taken one hands the assert below back for
    free: the item is found exactly once, it is a real sentence rather than a heading
    fragment, and it is about `checked:` — the subject the bound bounds.
    """
    items = [ln for ln in text.splitlines() if ln.startswith("2. **Check**")]
    assert len(items) == 1, (
        f"{rel} has {len(items)} lines opening `2. **Check**`, not the one §2 item 2 — "
        "the bound is pinned to the instruction that does the stamping, so a slice that "
        "cannot say which line that is proves nothing about it")
    item = items[0]
    assert len(item) > 60, (
        f"{rel}'s §2 item 2 is {len(item)} chars, which is a fragment rather than a "
        "sentence — an empty or truncated slice would hand the bound assert below a "
        "vacuum to pass in. The floor is deliberately below the 115 chars the UNBOUNDED "
        "instruction ran at before this item: a taller floor would be a claim about how "
        "long a bounded rule must be, and the predicate, not the length, is the judge")
    assert "checked:" in item, (
        f"{rel}'s §2 item 2 never names `checked:`, so it is not the re-stamp instruction "
        "and the bound assert below is reading the wrong line")
    return item


def test_the_witness_bounds_what_one_checked_stamp_may_leave_on_a_row():
    """#3440 clause 4: §2 item 2 of the frozen corpus bounds a re-stamp's own bytes.

    `_assert_no_ledger_ceiling_claim`'s shape, for the reason that helper carries its
    controls: the assertion here is that a rule IS present, and a substring search is
    worth nothing until someone has shown the string it looks for can be missing. So the
    positive control fires the predicate on a sentence of exactly the shape §2 now
    requires, and the negative control proves it silent on the instruction this item
    replaced — quoted verbatim from the corpus #3282 re-froze. A pattern that matched the
    old line too would report green on the text that has no bound in it, which is the
    0-hit that reads as a clean bill of health.

    What is asserted about the slice, in falsifiable order: the predicate fires on it
    (`_states_the_checked_stamp_bound` needs all three halves, so the assert cannot be
    bought by one of them); each half is then named separately, so a later edit that keeps
    the note cap and drops the earlier-date cap fails with a message saying which; the
    prose says what a re-stamp DISCARDS, since a "replace the note" rule that never says
    the older clauses go is the rule that gets read as an append; and the slice states no
    ledger cap figure, which is #3282's ban applied to the new text rather than a rule
    this item invented.

    Read over the committed witness, like clause 5's node: the `live_vault` byte-compare
    below is what makes these bytes the file the nightly loads.
    """
    assert _states_the_checked_stamp_bound(
        "Set `checked:` to today, with at most one 160-char note that replaces the note "
        "the row carried, and at most one bare — earlier: <YYYY-MM-DD>"), (
        "the predicate does not fire on a sentence carrying the whole bound, so the "
        "assert below is a pattern nobody has shown can fire")
    assert not _states_the_checked_stamp_bound(
        "Run each `check` and set `checked:` to today."), (
        "the predicate fires on the instruction this item replaced, which bounded nothing "
        "— the green below would be readable on the unbounded text")

    raw = SKILL_WITNESS.read_bytes()
    assert raw, f"{SKILL_WITNESS.name} is empty, so the slice below proves nothing"
    item = _skill_check_item(SKILL_WITNESS.name, raw.decode("utf-8"))
    assert _states_the_checked_stamp_bound(item), (
        f"{SKILL_WITNESS.name} §2 item 2 does not bound one `checked:` re-stamp: "
        f"{item[-200:]!r}")

    assert CHECKED_NOTE_CAP.search(item), (
        "§2 item 2 lost the cap on the note a re-stamp may keep — the replacing note is "
        "where the bytes actually go (300.9 B mean over 91 `checked:` values measured "
        "2026-10-30), so a bound on retained history alone is not this rule")
    assert CHECKED_ONE_EARLIER_DATE.search(item), (
        "§2 item 2 lost the one-earlier-date cap, so history still accumulates one clause "
        "a night however short each night's note is")
    assert "drop every older" in item, (
        "§2 item 2 caps what may be kept without saying the older clauses are dropped, "
        "which is the reading that turns a replace rule into an append rule")
    _assert_no_ledger_ceiling_claim(
        "step-2a-ter-curation.md §2 item 2 (committed witness)", item)


#: §1's ban on shortening the ledger, both scopes. `OLD_...` is how §1 spelled it from
#: #1881 until #3440, quoted from the corpus this round re-froze over; it survives here
#: only so the absence below is a result rather than a typo.
OLD_SHORTER_REWRITE_BAN = "do not rewrite the ledger shorter to fit another row"
NEW_SHORTER_REWRITE_BAN = "do not rewrite the ledger shorter to fit a row past a refusal"


def _shorter_rewrite_ban_line(rel: str, text: str) -> str:
    """The one line of §1 that carries the "Never make room" ban.

    Sliced to that line because clause 2 is narrow by design: the ban GAINS a scope and is
    otherwise unchanged, and the three bans it must keep are in the same sentence. Reading
    the whole file would let the scope land anywhere and the surviving bans be deleted from
    the ban they belong to. Two guards, both directions of the slice being wrong: exactly
    one line carries the phrase (zero is the removed-ban case, two is the wrong corpus),
    and that line names the anchors and fields the same sentence protects.
    """
    lines = [ln for ln in text.splitlines() if "Never make room:" in ln]
    assert len(lines) == 1, (
        f"{rel} carries `Never make room:` on {len(lines)} lines, not the one §1 ban — "
        "clause 2 scopes one sentence, so a corpus that cannot show which one is the "
        "wrong slice and every assert below is free")
    assert "anchor" in lines[0] and "drop fields" in lines[0], (
        f"{rel}'s `Never make room:` line does not carry the anchor and field bans, so it "
        "is not §1's sentence and the asserts below are reading the wrong corpus")
    return lines[0]


def test_the_witness_scopes_the_shorter_rewrite_ban_to_a_refusal():
    """#3440 clause 2: §1's ban now says WHICH shortening it forbids, and keeps the rest.

    The unscoped ban is what made #3015's fix un-followable: a re-stamp that replaces a
    long note with a short one does make the ledger shorter, and §1 read as though that
    were the room-making #1881 banned. Both readings were defensible from the sentence, so
    the run that stamped 10 rows tonight took the safe one and appended. The scope is
    therefore a two-direction assert, and each direction is a positive control for the
    other: the old scope must be GONE, and the new scope must be PRESENT in the same
    sentence — a substring search that cannot find the new phrase is not reading the line,
    which is exactly how the 0-hit above would be bought.

    Then the three bans clause 2 says are "otherwise unchanged", quoted as §1 spells them.
    A scope edit made by rewriting the sentence would satisfy the first two asserts and
    silently drop the anchor protection #1730 exists for; these three are what stop that.
    """
    ban = _shorter_rewrite_ban_line(SKILL_WITNESS.name,
                                    SKILL_WITNESS.read_text(encoding="utf-8"))
    assert NEW_SHORTER_REWRITE_BAN in ban, (
        f"§1's ban does not carry the scope {NEW_SHORTER_REWRITE_BAN!r}: {ban[-260:]!r}")
    assert OLD_SHORTER_REWRITE_BAN not in ban, (
        f"§1 still bans shortening in general ({OLD_SHORTER_REWRITE_BAN!r}), which is the "
        "reading that left #3015's bounded-stamp fix un-followable for eleven days")
    for kept in ("do not shorten or re-wrap anchors", "do not drop fields",
                 "do not start a second *live* ledger file"):
        assert kept in ban, (
            f"§1's ban no longer reads {kept!r} — clause 2 scopes one phrase and leaves "
            "the other three standing exactly as #1730/#1881 wrote them")


#: Same reason as the gate node, opposite question: is the file the nightly reads still
#: the file that was frozen? A frozen corpus with no drift check pins yesterday's prose
#: and reports it as today's.
@pytest.mark.live_vault
def test_the_live_curation_skill_has_not_drifted_from_the_witness_the_ban_reads():
    """Clause 5, the live half — and the node that makes the freeze above honest.

    Run it explicitly: `pytest tests/test_memory_ledger_bound.py -m live_vault`. The
    automod gate deselects `live_vault` (`scripts/automod/gate.py:TESTS_MARK_EXPR`)
    precisely because there is no vault at a round home, so this is a node about the
    machine it runs on, marked as one rather than skipping like one.

    Three asserts. The live skill's bytes equal the frozen corpus: if a later nightly,
    promotion or human edit puts a ledger-cap sentence back, or corrects the prose further,
    this goes red and the witness gets re-frozen by whoever changed it — a drift is then a
    decision somebody made, not a gap nobody noticed. #2425's vault commit `5c6793be` is
    exactly that decision, made on 2026-10-08 and left un-frozen for a day; #2468 re-froze
    the witness to those bytes in the same change that moved the shape pin above, and the
    two hunks are named in the gate node so the pairing survives review there. The equality
    below is what tells the NEXT mover, before it commits to the vault, that it owes the same
    pairing — `scripts/util/witness_fixture_findings.py` prints both sides' byte and newline
    counts on the vault-commit door for the same reason.

    Then the ban re-runs over the live text, so the reading of "no line states a ledger cap
    at 32,768 B" is checked against the file that is actually loaded into the nightly's
    prompt, not only against this tree's copy — and the third check asks the opposite
    question of that same text, that it still STATES the derivation the ban left behind
    (`LEDGER_MULTIPLIER`, `memory_ceiling`, `ledger_ceiling`, and no `split owed`). The ban
    alone cannot answer it: prose stripped of
    every cap sentence passes a 0-hit, which is a coverage gap reporting itself as a clean
    bill of health, and after #2468's re-freeze the live corpus is the only copy a gate
    cannot open.
    """
    assert SKILL.is_file(), (
        f"{SKILL} is not on this box. The node carries `live_vault`: it reads the live "
        "vault, and the gate deselects it because a round home has no ~/obsidian. If you "
        "are running it deliberately, the vault must be mounted")
    live = SKILL.read_text(encoding="utf-8")
    assert live == SKILL_WITNESS.read_text(encoding="utf-8"), (
        f"{SKILL} has drifted from {SKILL_WITNESS.name}: the ban in the node above is "
        "reading a corpus that is no longer what the nightly reads. Re-freeze the witness "
        "in the same change that moved the prose, and re-measure the byte pin there — "
        "#2284, #2415 and #2468 each had to move both, and a copy that moves only one "
        "trades this green for the node above going red.")
    _assert_no_ledger_ceiling_claim("step-2a-ter-curation.md (live vault)", live)
    # The same three figures the gate node names — the derivation's three names, not the
    # products #3015 retired — asserted against the live corpus: byte equality makes the
    # two copies one text, but only this copy is the one the nightly loads, and a 0-hit ban
    # says nothing about prose that was simply dropped.
    for figure in ("LEDGER_MULTIPLIER", "memory_ceiling", "ledger_ceiling"):
        assert figure in live, (
            f"the live corpus no longer states {figure!r}, so the bans above could be "
            "reading prose that dropped every cap sentence — a coverage gap reporting "
            "itself as a clean bill of health")
    assert "split owed" not in live, (
        "the live completion-note instruction is back to telling a curator to split a "
        "live ledger, which `LEDGERS` reads only one file per index")


def test_the_vault_write_lane_measures_a_ledger_against_the_derived_bound(tmp_path, monkeypatch):
    """The third lane onto a ledger path refuses at the derived bound, in process.

    `agent_mcp/vault.py`'s `_vault_write` is how a session writes a vault file whole,
    and a ceiling enforced on `memory_add` but not on this lane is a ceiling the
    writer can step around by choosing a different tool — which is the same property
    #1010/#507 was about when the nightly grew USER.md to 95,302 B through an
    ungated lane. The two calls differ only in byte count, so the pair attributes the
    difference in outcome to the bound and not to the content: at 40,000 B the ceiling
    does not refuse at all, and one byte past `ledger_ceiling()` it refuses, naming the
    derived bound — which is 128,000 B since #4881 raised the multiple, so a lane still
    refusing at 76,800 B would be this node's failure.

    Both `VAULT` and `MEMORIES_DIR` are redirected together because the guard decides
    "is this a topic file?" by realpath against the memories root; patching only the
    lane's root would leave the path outside the guard's corpus, where every size is
    permitted and this node would pass while measuring nothing.
    """
    import agent_mcp.vault as V
    root = tmp_path / "lloyd"
    (root / "memory").mkdir(parents=True)
    monkeypatch.setattr(V, "VAULT", tmp_path)
    monkeypatch.setattr(ceiling, "MEMORIES_DIR", root)
    rel, pad = "lloyd/memory/memory-md-ledger.md", "# lloyd/MEMORY.md ledger\n\n- "
    written = root / "memory" / "memory-md-ledger.md"

    small = V._vault_write({"path": rel, "content": pad + "x" * 40_000})
    assert "ceiling" not in str(small.get("error", "")).lower(), (
        f"the vault_write lane still refuses a 40,000 B ledger write: {small}")
    accepted = written.stat().st_size
    assert accepted == len(pad) + 40_000, (
        f"the accepted half must actually write, or the assertion above is an "
        f"unreached branch: {accepted} bytes on disk")

    over = ceiling.ledger_ceiling("memory-md-ledger") + 1
    big = V._vault_write({"path": rel, "content": pad + "x" * over})
    err = str(big.get("error", ""))
    assert "128,000" in err, f"a ledger over its bound must name the bound: {big}"
    assert "32,768" not in err, err
    assert written.stat().st_size == accepted, (
        "a refused write must enter the vault nowhere; the guard returns before the "
        "lock and the ledger, so a partial write here is a different bug")


def test_the_ledger_script_stops_calling_itself_a_32768_byte_topic_file():
    """Clause 5, second half — prose the item did not name, found by reading what
    the change makes false. `scripts/memory/memory_ledger.py`'s module docstring used
    to say a ledger "sits under the 32,768 B topic-file ceiling"; it is the text a
    person reads first, and it is now wrong for both files the script manages.

    `memory_ledger.py` is a repo file, so the corpus is proven here rather than
    assumed: it is tracked in git and has bytes, and the same pattern that must not
    match it is demonstrated to match a sentence of the same shape. The slice is the
    docstring, not the file: see `_module_docstring` for why the wider ban would be a
    trap, and that helper's own asserts are what stop the narrower slice from being an
    empty region that trivially has no hits.
    """
    assert LEDGER_SCRIPT.is_file() and LEDGER_SCRIPT.stat().st_size > 4_000
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
                              "scripts/memory/memory_ledger.py"],
                             capture_output=True, text=True)
    assert tracked.returncode == 0, f"not tracked: {tracked.stderr.strip()}"
    doc = _module_docstring("scripts/memory/memory_ledger.py")
    _assert_no_ledger_ceiling_claim("scripts/memory/memory_ledger.py (module docstring)",
                                    doc)


# ── clause 6: the gate report this item's history is written from has bytes ────
#
# Round SM_20261005_044345 is the round every claim on this item descends from — "died
# at the `tests` rung on 44 skips, zero failures, no `review` rung, both attempts
# unspent" — and those bytes lived only in one machine's state directory, which nothing
# commits. Clause 6's durable home is the vault copy at
# `~/obsidian/backlog/data/2026-10-06.2212-SM_20261005_044345.gate-witness.jsonl` (vault
# commit `09c4df26`, one JSONL row per rung, copied verbatim, the `tests` row carrying
# that rung's own `data` dict). The file below holds the same bytes for the reason
# #2119, #2240 and #2255 each wrote down in `tests/fixtures/.gitignore`: the gate runs
# with HOME at the round home, where `~/obsidian` does not exist, so a node that opened
# only the vault copy could not run on the rung that grades this item — and a node that
# skipped when it was missing is what the review of SM_20261006_015104 refused for test
# honesty above.

WITNESS = Path(__file__).parent / "fixtures" / \
    "2026-10-06.2212-SM_20261005_044345.gate-witness.jsonl"

#: Clause 6's archive is per-item on purpose. `backlog/data/gate.json` is #1883's
#: witness for round SM_20260930_063800 (vault commit `cfe9a113`), and the amended
#: clause moved this item off that path because clobbering it was the one thing the
#: clause's own last sentence forbade.
NO_CLOBBER = "backlog/data/gate.json"
NO_CLOBBER_LINES, NO_CLOBBER_BYTES = 34, 1_143

#: The six files that round gated, from its own report — the same change this branch
#: continues, so a witness for a different diff is a different round's witness.
ROUND_HEAD = "31d2b1141f097ffa60d07ae1fbc145590b420dcb"
ROUND_BASE = "506e250af9302a55534c43da2c559b50f8325be8"
ROUND_PATHS = ["app/memory_ceiling.py", "scripts/memory/memory_ledger.py",
               "scripts/memory/validate_memory_index.py", "tests/test_memory_index_cap.py",
               "tests/test_memory_ledger.py", "tests/test_memory_ledger_bound.py"]


def test_the_archived_gate_report_still_says_the_round_refused_on_skips_not_review():
    """Clause 6: re-derived by JSON from committed bytes, never by line count and never
    from the live state directory that keeps being rewritten.

    Six rows. Row 0 is the provenance header (`_witness`, `round_id`, `head`, `base`,
    `changed_paths`, `ok: false`); rows 1-5 are that round's rungs verbatim — and the
    whole report the item quotes falls out of them:

    1. `tests` is `ok: false` with `detail` "44 tests skipped (limit 40) …", while
       `data.tests_skipped` is 44 and `data.failed` is 0. Both numbers are read from one
       artifact and compared to each other, so the count in the sentence cannot move
       away from the count in the data — and a refused rung with zero failures is a
       suite-wide rail, not this diff. That pairing is the item's premise for being
       re-offered, and it is the claim that had no bytes behind it.
    2. There is NO `review` row. The five rung names are exactly
       preflight/vet/static/frontend/tests, so no clause was ever graded on that round
       and its two review attempts were unspent. An absent rung is the finding here, so
       the list is asserted as a list: a rung appended later fails the node, which is
       correct — this is a frozen report of one round, not a log.
    3. The `tests` row still carries `pin_findings` naming the 10 dashboard pins that
       did not execute — #2214's mechanism, which is why a later round of the same
       change gated at 33 skips and reached review.

    The vault copy is checked byte-for-byte against this one whenever `~/obsidian` is
    reachable, so no digest is quoted as a fact nobody verified; and #1883's witness at
    `backlog/data/gate.json` is still 34 lines / 1,143 B there, which is the no-clobber
    half of the amendment. Under the gate `~/obsidian` is not there — and that costs this
    node nothing, because every figure it refuses on is asserted from the committed bytes
    above, not from that comparison. The vault branch is a corroboration, never the
    substance: which is the difference between this node and the copy-compare the review
    of round SM_20261006_015104 refused as a hidden skip.
    """
    assert WITNESS.is_file(), (
        f"{WITNESS.name} is the committed witness; without it every figure this item "
        "quotes about round SM_20261005_044345 is a claim about a file nobody can read")
    raw = WITNESS.read_bytes()
    text = raw.decode("utf-8")
    assert len(raw) == 2_723 and text.count("\n") == 6, (
        f"{WITNESS.name} is {len(raw)} B / {text.count(chr(10))} newlines; the frozen "
        f"copy is 2,723 B / 6 lines, so `wc -c` and `wc -l` no longer answer the "
        "figures this node's asserts were written against")
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert len(rows) == 6, f"the extract holds {len(rows)} rows, not the 6 archived rungs"

    head = rows[0]
    assert head.get("round_id") == "SM_20261005_044345", head.get("round_id")
    assert head.get("ok") is False, "the header no longer records the round as refused"
    assert head.get("head") == ROUND_HEAD and head.get("base") == ROUND_BASE, (
        f"this is not the report of {ROUND_HEAD[:8]} on {ROUND_BASE[:8]}: "
        f"{head.get('head')} / {head.get('base')}")
    assert head.get("changed_paths") == ROUND_PATHS, head.get("changed_paths")
    assert "_witness" in head and "SM_20261005_044345/gate.json" in head["_witness"], (
        "the provenance line that says where these rows were copied from is gone")

    rungs = rows[1:]
    assert [r.get("rung") for r in rungs] == ["preflight", "vet", "static", "frontend",
                                             "tests"], (
        "the rung list moved, so this is no longer the frozen report of one round — and "
        "in particular a `review` row here would contradict the finding below")
    assert all(r["ok"] for r in rungs[:4]), [r["rung"] for r in rungs if not r["ok"]]
    assert "review" not in [r.get("rung") for r in rungs], (
        "the item's whole re-offer rests on this round never reaching review; if a "
        "review row exists, the report is not the one the triage read")

    tests = rungs[-1]
    assert tests["rung"] == "tests" and tests["ok"] is False, tests["detail"]
    data = tests.get("data") or {}
    assert data.get("tests_skipped") == 44 and data.get("failed") == 0, (
        f"the refusal was a count, not a failure: {data.get('tests_skipped')} skipped "
        f"against {data.get('failed')} failed")
    assert data.get("passed") == 16_127 and data.get("collected") == 16_172, data
    # One artifact, both readings: the count the sentence prints must be the count the
    # data holds, or the rung's prose and its payload are two numbers drifting apart.
    stated = re.search(r"^(\d+) tests skipped \(limit (\d+)\)", tests["detail"])
    assert stated and int(stated.group(1)) == data["tests_skipped"], (
        f"`detail` no longer states the count its own data carries: {tests['detail']!r}")
    assert int(stated.group(2)) == 40, (
        f"the refusal text names limit {stated.group(2)}, not the 40 this item quotes; "
        "the frozen report and the quoted number have parted company")
    assert "a round that skips its way to green is not a round that passed" in \
            tests["detail"], tests["detail"]
    assert any("DASHBOARD_PINS_NOT_EXECUTED" in p for p in data.get("pin_findings", [])), (
        "the rung's own diagnosis of whose rail this was is gone from the witness, and "
        "with it the evidence that the skips were not this diff's")

    vault = Path.home() / "obsidian" / "backlog" / "data" / WITNESS.name
    if vault.is_file():
        assert vault.read_bytes() == WITNESS.read_bytes(), (
            f"the committed copy and {vault} are no longer the same bytes, so one of "
            "them is no longer the report this item quotes")
        other = Path.home() / "obsidian" / NO_CLOBBER
        assert other.is_file(), (
            f"{NO_CLOBBER} is #1883's witness and is gone — clause 6's archive was "
            "amended off that path precisely so it would survive")
        other_bytes = other.read_bytes()
        assert (other_bytes.count(b"\n"), len(other_bytes)) == (NO_CLOBBER_LINES,
                                                               NO_CLOBBER_BYTES), (
            f"{NO_CLOBBER} is no longer the 34 lines / 1,143 B that round's witness "
            "was, so the no-clobber half of the amendment no longer holds")


# ── #2467: the multiplier block carries the ruling, not the question it retired ──
#
# The `#:` block above `LEDGER_MULTIPLIER` is the surface a future curator of the bound
# reads. Through `ff3e5a89` it ended with "Whether the multiplier or the index budget moves
# at that point is dream-consolidation's (#47) tightening call, deliberately not decided
# here." — a carried 'still owed' line: the decision had been made on 2026-10-09, in
# #2212's `owed_settled` entry 3, and had never crossed into the repo. That entry reads, in
# full — and it is the text the block now paraphrases, which is why the phrasing below is
# quoted rather than paraphrased twice:
#
#   LEDGER_MULTIPLIER stays at 3 and the index budget does not move: shrinking MEMORY.md's
#   ceiling to force pairing would shrink loaded memory, the thing the guard protects, and
#   there is no measured gain today to touching the multiplier. Re-open trigger: if a
#   nightly ever finds memory-md-ledger > 70,000 B while MEMORY.md < 24,000 B, raise the
#   multiplier to 4 (still bounded, still derived).
#
# The trigger is NOT met, measured over the live vault on 2026-10-09 with the two commands
# the block now names: `memory-md-ledger` 21,605 B of its 76,800 B bound, 32 rows at a
# 672.3 B mean; `MEMORY.md` 19,151 B of 25,600 B, 85 index lines at a 196.8 B mean. So the
# block records "stays at 3" — and the numbers it quotes are re-derivable by the next
# reader instead of inherited from a run that had already moved on. The stale pair it
# carried before (~113 rows at a 675 B mean row, ~127 index lines at a 202 B mean, both
# measured 2026-10-05) was refreshed in place to 672 B / 197 B for the same reason.
#
# #3015, 2026-10-19: the trigger FIRED, on its own terms and with the same two commands.
# `memory-md-ledger` 75,863 B (> 70,000) while `MEMORY.md` 20,449 B (< 24,000), 89 rows at
# an 847.5 B mean, one curation pass having stamped 10 `checked:` fields for +2,235 B. The
# multiple is 4 as that ruling pre-authorized, and the block below says so. What the note
# above still owns is the 2026-10-09 measurement, which is not being rewritten: a dated
# reading stays in the log, and the paragraph above it says "on 2026-10-09" for that reason.

#: Both halves of the retired claim, exactly as `app/memory_ceiling.py` spelled them at
#: `ff3e5a89`. The first is clause 1's phrase; the second is the RECOMMENDATION that phrase
#: produced, and a rail on the first alone would let the instruction come back standing on
#: its own with no false claim beside it to contradict.
RETIRED_MULTIPLIER_CLAIMS = ("not decided here", "tightening call")

#: The line the block is the header of — and the string clause 5 requires to still hit.
#: #3015 raised it to 4 and #4881 to 5, each on its trigger; this is the constant's
#: repo, which is what makes the grep below a positive control rather than a tautology.
MULTIPLIER_DECL = "LEDGER_MULTIPLIER = 5"

#: The sentence that carried the retired claim, quoted from `app/memory_ceiling.py` at
#: `ff3e5a89`. It exists here only as the positive control below: the ban is a 0-hit, and a
#: pattern that matches nothing also returns a 0-hit.
OLD_MULTIPLIER_SENTENCE = ("Whether the multiplier or the index budget moves at that point"
                           " is dream-consolidation's (#47) tightening call, deliberately"
                           " not decided here.")


def _multiplier_block() -> tuple[str, str]:
    """The `#:` run above `LEDGER_MULTIPLIER`, as lines and flattened onto one line.

    Flat as well as lined because the asserts read PROSE, and re-wrapping a comment is not
    a change of meaning: read lined, a 12-word ruling would fail on whoever reflowed it at
    column 84. Three guards make the slice honest, because an empty or mis-taken region
    hands back every 0-hit below for free — the coverage gap that reads as a clean bill of
    health:

      * `MULTIPLIER_DECL` is a whole line exactly once, so the anchor is the constant and
        not the prose mention of the multiplier inside the block itself;
      * the region is non-empty and runs right up to that line;
      * the region says "multiplier", which catches a slice taken from one of the module's
        OTHER `#:` runs — the failure where a check about one paragraph passes because it
        looked at a paragraph that never discussed the subject.
    """
    src = (ROOT / "app" / "memory_ceiling.py").read_text(encoding="utf-8")
    lines = src.splitlines()
    decl = [i for i, line in enumerate(lines) if line == MULTIPLIER_DECL]
    assert len(decl) == 1, f"{MULTIPLIER_DECL!r} is a whole line {len(decl)} times, not once"
    start = decl[0]
    while start > 0 and lines[start - 1].startswith("#:"):
        start -= 1
    block = lines[start:decl[0]]
    assert block, (f"nothing above {MULTIPLIER_DECL!r} is a '#:' comment, so every 0-hit "
                   "below would be a slice of nothing")
    assert "multiplier" in " ".join(block).lower(), (
        "the '#:' run above the constant never says 'multiplier' — that is the wrong "
        "region, and a 0-hit inside it proves nothing about the sentence clause 1 retires")
    return "\n".join(block), " ".join(line.lstrip("#:").strip() for line in block)


def test_the_still_owed_sentence_is_gone_from_the_module_that_carried_it():
    """Clause 1: the guard's own header no longer tells a reader the question is open.

    Scoped to `app/memory_ceiling.py`, deliberately not to the repo: "not decided here" is
    ordinary English that five unrelated comments elsewhere use about their own undecided
    things, and a repo-wide ban would be the over-broad guard this file already refuses
    twice (see `_states_a_ledger_cap_at_32768` for the same narrowing).

    Three things make the 0-hit mean what it says. The literals are proven to be spelled as
    the file spelled them, by matching them against the quoted sentence they retired — a
    pattern with a typo in it returns the same clean answer as a real absence. The module
    read is proven non-trivial, so the absence is not an empty file. And the same `git grep`
    a human would re-run is run twice against the same pathspec: once for the retired
    phrase, which must not hit, and once for `LEDGER_MULTIPLIER = 3`, which must — that
    second call is the positive control, and it is also clause 5's half of this item, the
    constant having survived the prose rewrite.
    """
    rel = "app/memory_ceiling.py"
    src = (ROOT / rel).read_text(encoding="utf-8")
    assert len(src) > 10_000 and "LEDGER_MULTIPLIER" in src, (
        f"{rel} reads as {len(src)} B, which is not the guard this clause is about")
    for retired in RETIRED_MULTIPLIER_CLAIMS:
        assert retired in OLD_MULTIPLIER_SENTENCE, (
            f"{retired!r} is not a fragment of the sentence it retired, so the ban below "
            "is a pattern nobody has shown can fire")
        assert retired not in src, (
            f"{rel} carries {retired!r} again — the block is the only place a curator "
            "looks to learn whether the multiplier question is open, and 'still owed' "
            "there is the sentence this item exists to retire")

    gone = subprocess.run(["git", "grep", "-n", RETIRED_MULTIPLIER_CLAIMS[0], "--", rel],
                          cwd=ROOT, capture_output=True, text=True)
    assert gone.returncode == 1 and not gone.stdout.strip(), (
        f"`git grep -n {RETIRED_MULTIPLIER_CLAIMS[0]!r} -- {rel}` should answer nothing; "
        f"it answered rc={gone.returncode} {gone.stdout!r}{gone.stderr!r}")
    still = subprocess.run(["git", "grep", "-n", MULTIPLIER_DECL, "--", rel],
                           cwd=ROOT, capture_output=True, text=True)
    assert still.returncode == 0 and MULTIPLIER_DECL in still.stdout, (
        f"the same grep, the same pathspec, must find {MULTIPLIER_DECL!r} — if it cannot, "
        f"the 0-hit above is a broken invocation and not an absence: rc="
        f"{still.returncode} {still.stdout!r}{still.stderr!r}")


#: The sentence #3440 removed from the multiplier block, quoted as `app/memory_ceiling.py`
#: wrote it at `68425af5` (the commit this round branched from), where it closed the
#: stability paragraph: "... a vault-side change, which §1 of that skill currently forbids
#: (...), so it needs its own authorized ruling rather than being folded in here." It
#: survives here only as the positive control below. The review of this round's FIRST
#: attempt refused the diff because no test named the retired sentence at all: an absence
#: nobody can show was ever written is indistinguishable from a paragraph that never said
#: anything, and the node that supposedly covered the clause asserted only phrases from
#: paragraphs this round never touched.
OLD_STABILITY_DEFERRAL = ("it needs its own authorized ruling rather than being"
                          " folded in here")

#: Where clause 5 says the bound now lives, and the CLASS of sentence it forbids. A class,
#: not `OLD_STABILITY_DEFERRAL`, because the sentence a future edit restores is a
#: REWORDING: a literal-match ban lets "the fix requires a separate ruling" back in with the
#: suite green, which is the same hole wearing a different font.
SKILL_LANDING = "step-2a-ter-curation.md"
AUTHORITY_DEFERRAL = re.compile(
    r"\b(needs|requires|awaits|lacks)\b[^.]{0,80}?\b(authorized ruling|authorisation"
    r"|authorization|sign-off|ruling|vault decision|human decision)\b", re.I)

#: A headroom restated FROM a measurement: a byte figure and the date it was measured, in
#: one sentence. The VALUES are deliberately not pinned — the ledger grows on every nightly
#: pass, and a node that reddens because a vault file got longer is a false alarm filed
#: against somebody else's change. What is pinned is that the figure came from a measurement
#: at all, which is what clause 5 asked for in place of the retired "~12 nights" estimate.
MEASURED_RECEIPT = re.compile(
    r"\b\d{1,3}(?:,\d{3})+ B\b[^.]{0,160}?\b20\d\d-\d\d-\d\d\b"
    r"|\b20\d\d-\d\d-\d\d\b[^.]{0,160}?\b\d{1,3}(?:,\d{3})+ B\b")


def _landed_bound_paragraph() -> str:
    """The one paragraph of the multiplier block that says where the stamp rule landed.

    Sliced paragraph by paragraph rather than asserted over the block, because the block
    ALREADY carries a dated byte figure two paragraphs up — #3015's firing record, "75,863 B
    against a 20,449 B budget" on 2026-10-19 — so a block-wide "does it cite a measurement"
    is satisfied by a sentence this item never touched. Two guards, one for each direction
    the slice can be wrong: the landing pointer sits in exactly one paragraph (zero hits IS
    clause 5's failure — the paragraph having been deleted), and that paragraph is about
    `checked:`, so a stray path mention cannot stand in for the receipt.
    """
    block, _flat = _multiplier_block()
    paras: list[str] = []
    cur: list[str] = []
    for line in block.splitlines():
        if line.strip() in ("", "#:", "#"):
            if cur:
                paras.append(" ".join(ln.lstrip("#:").strip() for ln in cur))
            cur = []
        else:
            cur.append(line)
    if cur:
        paras.append(" ".join(ln.lstrip("#:").strip() for ln in cur))
    hits = [p for p in paras if SKILL_LANDING in p]
    assert len(hits) == 1, (
        f"the multiplier block names the landed bound in {len(hits)} paragraphs, not one: "
        f"{SKILL_LANDING!r} is where clause 5 says the rule lives, and a corpus that cannot "
        "point at the paragraph carrying it makes every assert below free")
    para = hits[0]
    assert "checked:" in para, (
        f"the paragraph naming {SKILL_LANDING!r} never names `checked:`, so it is not the "
        "stamp rule's own receipt and the asserts below would be reading the wrong text")
    return para


def test_the_module_records_the_stamp_bound_as_landed_not_owed_an_authorization():
    """#3440 clause 5: the guard says the bound LANDED, and cannot say it is owed one.

    `test_the_still_owed_sentence_is_gone_from_the_module_that_carried_it` retires a
    different claim — the multiplier's. Nothing pinned this one, and the review said so:
    putting "it needs its own authorized ruling" back, or any rewording of it, left the
    suite green. Three parts, each falsifiable on its own:

      * the pattern FIRES — on the retired sentence exactly as the module wrote it, and on
        four rewordings, since the sentence that would return is not the sentence that left.
        And it stays quiet on the two sentences the block keeps that speak of authorization
        legitimately, because a ban that also forbids the correct prose gets paid for by
        deleting the true sentence rather than the false one (the over-broad ban #3282's own
        node refuses);
      * the retired sentence and the class are absent — from the sliced paragraph, the block
        lined and flat, and the whole module lined and flat. Module-wide on purpose: the
        block is one paragraph from the constant, and a deferral edited one paragraph down
        is still a deferral a curator reads before writing a row;
      * what replaced it is IN that paragraph: the skill the bound landed in, the section of
        it, and a byte figure tied to the date it was measured.
    """
    assert AUTHORITY_DEFERRAL.search(OLD_STABILITY_DEFERRAL), (
        "the pattern misses the sentence this item actually removed, so every 0-hit below is "
        "a pattern nobody has shown can fire")
    for reworded in ("the fix requires a separate ruling before it can be written",
                     "the bounded-stamp rule awaits an authorization from the vault lane",
                     "this needs a vault decision, not a self-mod round",
                     "the rule lacks sign-off from the guard"):
        assert AUTHORITY_DEFERRAL.search(reworded), (
            f"the pattern misses the rewording {reworded!r} — the ban below is then a "
            "literal match, and a paraphrase restores the deferral for free")
    for kept in ("So 4 is the pre-authorized multiple the ruling named, and this constant is "
                 "that decision made on its own terms: still bounded, still derived, and "
                 "MEMORY.md's ceiling unmoved.",
                 "The tighten input is a ceiling the loader admits, not a size that merely "
                 "happens to be smaller."):
        assert not AUTHORITY_DEFERRAL.search(kept), (
            f"the pattern fires on {kept!r}, which the block states correctly today — the "
            "ban is over-broad, and only deleting true prose would clear it")

    rel = "app/memory_ceiling.py"
    block, flat = _multiplier_block()
    para = _landed_bound_paragraph()
    src = (ROOT / rel).read_text(encoding="utf-8")
    src_flat = " ".join(line.strip() for line in src.splitlines())
    assert OLD_STABILITY_DEFERRAL not in src_flat, (
        f"{rel} carries the retired deferral again: {OLD_STABILITY_DEFERRAL!r}")
    for where, text in ((f"{rel} §stability paragraph", para), (f"{rel} multiplier block", block),
                        (f"{rel} multiplier block flattened", flat), (rel, src),
                        (f"{rel} flattened", src_flat)):
        hit = AUTHORITY_DEFERRAL.search(text)
        assert hit is None, (
            f"{where} defers the stamp rule to an authorization again: {hit.group(0)!r} — the "
            "bound landed in the vault on 2026-10-30, so the module states WHERE it landed, "
            "not what it is still waiting for")

    assert SKILL_LANDING in para and "§2 item 2" in para, (
        "the paragraph no longer says WHERE the bound landed, which is the half of clause 5 "
        f"that replaces the retired deferral ({SKILL_LANDING!r}, '§2 item 2'): {para[-220:]!r}")
    assert MEASURED_RECEIPT.search(para), (
        "the paragraph's headroom is not restated from a measurement — a byte figure and the "
        "date it was measured — so a reader cannot tell it from the estimate this item "
        f"replaced: {para[-220:]!r}")
    assert not MEASURED_RECEIPT.search(
        "At the measured +2,235 B a night the new headroom is ~12 nights, and the durable fix "
        "is a bounded-history rule for the `checked:` stamp in the curation skill's §2."), (
        "the receipt pattern fires on the estimate this item replaced, which quotes a rate "
        "and no date — the assert above would then be true of the old text too")


def test_the_multiplier_block_states_the_ruling_the_trigger_and_the_commands():
    r"""Clauses 2, 3 and 4 together: what replaced the claim, in the block that holds it.

    Asserted as prose spans against the flattened block, in the order a reader meets them.

    Clause 2 — the ruling AS RULED, not the question: `the multiplier stays at 3 and
    MEMORY.md's index budget does not move`, with the reason the ruling gave (`lowering the
    audited file's ceiling ... would shrink loaded memory, the thing this guard protects`).
    A block that merely dropped the old sentence would pass a bare absence check while
    leaving the declaration of 4 unjustified — the same defect, one sentence shorter.
    After #3015 that ruling's own words sit inside the block under "held that", because the
    block's first job is still to say why a multiple is a multiple; what #3015 adds is that
    the ruling's trigger then fired, which is the assert group below it.

    Clause 3 — the re-open trigger as the ruling's OWN numbers (`memory-md-ledger over
    70,000 B while MEMORY.md is under 24,000 B raises the multiplier to 4`) and attributed
    to them (`#2212's owed-check ruling of 2026-10-09`), so a later reader knows a trigger
    is a decided conditional and not somebody's guess. Both numbers are read as the pair
    they are: the ledger crossing 70,000 B is only half of it.

    Clause 4 (#3015) — the trigger's own firing recorded, with its date and its two
    measured bytes, and the multiple it authorized named as the one in force. Then the two
    commands that re-derive the means the block quotes, `wc -c` over `lloyd/MEMORY.md` and
    the mean-row `awk` over `lloyd/memory/memory-md-ledger.md`. The `awk` program's own
    pattern (`^- \[`) is pinned because it is what makes the mean a mean of ROWS; a block
    that named `awk` and some program would leave the figure with no way back to the file.

    The last asserts are the ones that make this more than a text search: the number the
    comment states is the number the code holds. Raise `LEDGER_MULTIPLIER` without editing
    the block, or edit the block to say 4 while the constant stays 3, and this is the node
    that notices the two have parted company. Where the behaviour literals moved is pinned
    by its own node:
    `test_the_ledger_bound_is_the_multiple_times_the_ceiling_of_the_file_it_audits` now
    reads 128,000 B and 81,920 B, and `test_the_input_that_restores_32768_is_the_audited_file_ceiling`
    is the node that still pins the fallback under the shared topic ceiling, unchanged.
    """
    block, flat = _multiplier_block()
    assert "fixed multiple, not a derivation" in flat, block

    assert ("the multiplier stays at 3 and MEMORY.md's index budget does not move") in flat, flat
    assert ("lowering the audited file's ceiling to force a pairing would shrink loaded "
            "memory, the thing this guard protects") in flat, flat

    assert "#2212's owed-check ruling of 2026-10-09" in flat, flat
    assert ("memory-md-ledger over 70,000 B while MEMORY.md is under 24,000 B raises the "
            "multiplier to 4") in flat, flat

    # #3015 clause 4: the block must say which side of that trigger the code is on. A
    # block that quotes a conditional without saying it fired leaves `= 4` unjustified and
    # reads as an unexplained widening — the shape #2467 retired the "still owed" sentence
    # for. So: the firing is attributed, dated, carries the two measured figures, and
    # names the multiple now in force beside the constant it authorizes.
    assert "#3015 is the nightly that found both" in flat, flat
    assert "2026-10-19" in flat, flat
    assert "75,863 B" in flat and "20,449 B" in flat, flat
    assert ("#3015 raised it to 4" in flat or "4 is the pre-authorized multiple" in flat), flat

    assert "wc -c lloyd/MEMORY.md" in flat, flat
    assert "awk" in flat and r"^- \[" in flat, flat
    assert "s += length($0)+1" in flat and "END {print n, s/n}" in flat, flat
    assert "lloyd/memory/memory-md-ledger.md" in flat, flat

    assert ceiling.LEDGER_MULTIPLIER == 5, (
        "the block records #4881 authorizing 5; the constant says otherwise, and one of "
        "the two is a claim nobody checked")
    assert ceiling.ledger_ceiling("memory-md-ledger") == 128_000
    assert ceiling.ledger_ceiling("user-md-ledger") == 81_920


# ── #3729 clause 5: one owner for the anchor rule, shared by both readers ─────

def test_representable_has_exactly_one_definition_in_the_tree():
    """The word `representable` is defined once, in the module both readers import.

    Before #3729 the predicate lived in `scripts/memory/memory_ledger.py` and nothing
    under `app/` could reach it: `memory_ledger.py:103` already imports
    `app.memory_ceiling`, so `app/memory_ceiling.py` importing `memory_ledger` back at
    module scope is a cycle — the same reason `MEMORY_LEDGERS` is duplicated at
    `app/memory_ceiling.py` (that file's own comment says so). A duplicated predicate
    is what lets the write guard and `status` disagree about what is unrepresentable,
    which is the load-bearing disagreement of this whole item: the guard would wave a
    line through that the report then calls unretirable, or refuse one the report
    counts as covered.

    A `git grep` over tracked files, not a walk of `sys.modules`: the failure mode is
    a second COPY in a file nobody imports yet.
    """
    # Tracked files, so this node reads the COMMITTED tree: the gate runs it from the
    # round's commit, and an untracked file would be invisible to `git grep` and read as
    # "no owner" rather than "not committed yet".
    out = subprocess.run(
        ["git", "grep", "-l", r"^def representable", "--", "*.py"],
        cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert out == ["app/ledger_anchor.py"], (
        f"`representable` must be defined exactly once, in the shared module; found "
        f"definitions in {out}")
    out2 = subprocess.run(
        ["git", "grep", "-l", r"^def anchor_of", "--", "*.py"],
        cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert out2 == ["app/ledger_anchor.py"], (
        f"`anchor_of` must have one owner too, or the two readers compute different "
        f"anchors for one line; found {out2}")


def test_the_write_guard_and_the_report_are_the_same_function_objects():
    """Identity, not equality: `app.memory_ceiling` and `memory_ledger` import it.

    `ml` is `scripts/memory/memory_ledger.py` loaded by path (the way the commit door
    loads it), `ceiling` is `app.memory_ceiling`, which is where the write-path arm
    lives. `is` is the assertion: two modules that each hold a function answering the
    same way today are still free to diverge tomorrow, and this node would stay green.
    The entry population is pinned the same way, because a shared predicate over two
    different line populations is the same disagreement one level up.
    """
    from app import ledger_anchor

    assert ml.representable is ceiling.representable is ledger_anchor.representable
    assert ml.anchor_of is ceiling.anchor_of is ledger_anchor.anchor_of
    assert ml.loaded_entries is ceiling.loaded_entries is ledger_anchor.loaded_entries
    assert ledger_anchor.FIELD_SEP == "|" and ledger_anchor.ANCHOR_CHARS == 60
    # The constants are pinned at their DEFINITION, not on an importer: `memory_ledger`
    # names neither (it reads rows, it never joins or builds one), and requiring the import
    # would keep a dead name alive just to satisfy this node.
    for const in ("FIELD_SEP", "ANCHOR_CHARS"):
        found = subprocess.run(["git", "grep", "-l", rf"^{const} = ", "--", "*.py"],
                               cwd=ROOT, capture_output=True, text=True).stdout.split()
        assert found == ["app/ledger_anchor.py"], f"{const} has more than one owner: {found}"

    ledger_src = (ROOT / "scripts" / "memory" / "memory_ledger.py").read_text()
    ceiling_src = (ROOT / "app" / "memory_ceiling.py").read_text()
    assert "from app.ledger_anchor import" in ledger_src, "the report re-owns the rule"
    assert "from app.ledger_anchor import" in ceiling_src, "the guard re-owns the rule"
    assert "def representable" not in ledger_src, "the report kept a copy"
    assert "def representable" not in ceiling_src, "the guard grew a copy"


def test_the_shared_module_imports_nothing_from_either_reader():
    """The cycle the item warns about stays broken.

    `memory_ledger.py` imports `app.memory_ceiling` at module scope, so the shared
    module may import from neither side or the pair closes into a loop that fails at
    import time — a failure that would surface as every vault landing's `land()` being
    unable to import its own rung.
    """
    # The module's REAL import statements, read off its AST: the docstring NAMES both
    # readers to explain why the file exists, so grepping lines for "from " matches a
    # prose sentence and grepping for "memory_ledger" reports a passing file as a cycle.
    src = (ROOT / "app" / "ledger_anchor.py").read_text()
    mods = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    assert mods == {"__future__", "re"}, (
        f"the shared anchor rule must depend on the standard library alone; it imports "
        f"{sorted(mods)} — importing either reader at module scope closes the cycle "
        f"`memory_ledger` -> `app.memory_ceiling` -> back, which fails at import time and "
        f"would surface as every vault landing unable to import its own rung")
    assert "def representable" in src


#: ---------------------------------------------------------------------------
#: #4881 — A RAISE MOVES EVERY FIGURE IT DERIVED, AND THE JUSTIFICATION CARRIES
#: THE MEASUREMENT THAT FORCED IT.
#:
#: #3015 left the bound it retired in prose and in this file's own literals, and the
#: literals were the dangerous half: a number in a test is not a comment, it is what the
#: suite asserts, so a stale one is a passing witness for a bound nothing enforces. This
#: section turns that hunt into a check (clause 3) and puts the raise's measurement in the
#: block a curator reads before raising again (clause 4).
#: ---------------------------------------------------------------------------

#: Every spelling of the bound the RETIRED multiple derived, in one character class for
#: the same reason `RETIRED_LEDGER_CAPS` is a class: a ban written as a literal cannot
#: state itself, because the ban's own line then contains the figure it bans.
RETIRED_MULTIPLIER_BOUND = re.compile(r"102[,_ ]?400")

#: The assertion form of the same retired figure: a test that pins the multiple rather
#: than its product pins the policy that was superseded on 2026-12-05.
RETIRED_MULTIPLIER_DECL = re.compile(r"LEDGER_MULTIPLIER ==? 4")


def _git_grep_paths(pattern: re.Pattern) -> list[str]:
    """Tracked files whose text `pattern` matches, as repo-relative paths.

    `git grep` over tracked files, not a walk of the working tree: the failure this
    measures lives in committed tests, an untracked scratch file would flatter the result,
    and a check that reads files the next reader cannot see is not a check.
    """
    out = subprocess.run(
        ["git", "grep", "-l", "-E", pattern.pattern, "--", "*.py", "*.sh"],
        cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode in (0, 1), out.stderr  # 1 is "no matches", a real answer here
    return sorted(out.stdout.split())


def test_no_tracked_file_still_pins_the_bound_the_raise_retired():
    """Clause 3 — the retired bound left no pin anywhere in the tracked tree.

    `LEDGER_MULTIPLIER = 5` makes 128,000 the bound and its 4 x product a retired figure,
    so any tracked file still matching `102[,_ ]?400` in any of its three spellings, or
    asserting the retired multiple itself, is a suite that has agreed with itself about two
    different bounds. The scan is tree-wide over `.py` and `.sh` because #3015's own miss
    was in prose outside the file that raised the constant, and the vault-commit rung's
    ledger warning is `.sh`: the raise has to reach every file that quotes what it derived.

    Two controls, because an absence from a grep is only evidence if the grep works. The
    live-side control runs the same tool against the CURRENT declaration and must find it
    in `app/memory_ceiling.py`, so a clean result cannot be a broken pattern. The
    retired-side control feeds a synthetic tracked-tree spelling through the SAME pattern,
    so the class is proven to match before the tree is asserted clean.
    """
    retired_spelling = "102" + "_400"
    assert RETIRED_MULTIPLIER_BOUND.search("retired control: " + retired_spelling), (
        "the retired-side control did not match its own synthetic spelling")
    declaration_spelling = "LEDGER_MULTIPLIER " + "=" + " " + "4"
    assert RETIRED_MULTIPLIER_DECL.search("retired control: " + declaration_spelling), (
        "the declaration control did not match its own synthetic spelling")
    assert _git_grep_paths(RETIRED_MULTIPLIER_BOUND) == [], (
        "the retired bound is still written down somewhere in the tracked tree, in a "
        "spelling a reader could take for the live bound. It survives only as a "
        "character CLASS inside the two bans that refuse it, which is the point of "
        "writing the ban that way")
    assert _git_grep_paths(RETIRED_MULTIPLIER_DECL) == [], (
        "#4881 raised the multiple to 5; an `== 4` or `= 4` assertion left behind means "
        "two tests in this tree disagree about the bound")
    assert _git_grep_paths(re.compile(r"^LEDGER_MULTIPLIER = 5$")) == [
        "app/memory_ceiling.py"
    ], ("the live-side control: `git grep` must still find the CURRENT declaration, or "
        "the two absences above would only prove the pattern is broken")


def test_the_multiplier_block_carries_the_measurement_that_moved_it_to_five():
    """Clause 4 — the `#:` block states 5, the state that forced it, and the next pair.

    The block used to stop at the previous firing. #2212's ruling makes the bytes the
    decision, so the bytes that decided THIS one belong beside the number they decided,
    not only in a closed backlog item a future curator will not have open at 02:00. Each
    figure below is quoted from the acceptance check, measured 2026-12-23:

      * `memory-md-ledger` at 100,939 B against its former 4 x bound — 1,461 B of
        headroom across 112 rows, with `without a row: 0` so coverage was complete while
        the write path was refusing;
      * `retire --dry-run` archiving 0 rows and keeping 112, which is the escape the
        filing named, measured empty, and why this needed a raise rather than a curator;
      * ~522 B/day over the file's git history (81,994 B on 2026-10-27, 96,816 B on
        2026-11-25) — a raise without its interval is the claim #2212 refused to make,
        so the block carries 27,061 B and ~52 days;
      * the pair that re-opens the knob a third time, in bytes (120,000 B over, 24,000 B
        under, multiple to 6) with the two commands that re-derive both halves.

    And the block must not restate the retired bound as though it were live — the class
    #3357 caught one raise earlier — so the same character class is refused inside the
    block, which is the sentence a curator reads.
    """
    block, flat = _multiplier_block()

    assert "Five now" in flat, block[:300]
    assert "5 x MEMORY.md's ceiling" in flat, block[:300]
    assert "pre-authorized pair that re-opens the knob" in flat, block[:300]
    for figure in ("100,939 B", "1,461 B headroom", "112 rows", "retire --dry-run",
                   "archiving 0", "~522 B/day", "81,994 B", "96,816 B",
                   "2026-10-27", "2026-11-25", "27,061 B", "52 days",
                   "120,000 B", "24,000 B", "-> 6"):
        assert figure in flat, f"{figure!r} is not in the block above the constant: {flat[:200]}"
    for command in ("wc -c lloyd/MEMORY.md", "lloyd/memory/memory-md-ledger.md",
                    "awk", r"^- \[", "s += length($0)+1", "END {print n, s/n}"):
        assert command in flat, f"the re-derive command lost {command!r}"
    assert not RETIRED_MULTIPLIER_BOUND.search(block), (
        "the justification above the constant quotes the retired bound, so a curator "
        "reading the reason for 5 reads a retired figure as the live one")
    for banned in RETIRED_MULTIPLIER_CLAIMS:
        assert banned not in block, f"{banned!r} restored: {block[:400]!r}"
