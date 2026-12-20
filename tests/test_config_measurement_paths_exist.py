"""A `config.yaml` comment that promises a dated measurement file must point at one.

The finding #5325 filed is trivially small and was caught by nothing. Fourteen
`eval/measurements/*.md` paths are named in `config.yaml` comments. Thirteen exist on
disk. The one that did not is the file's only placeholder spelling —
`eval/measurements/prefetch-followup-<date>.md`, promised by the block over
`prefetch.followup.focus_legs` and never written, because the runner that produced
those numbers prints a table to stdout and opens no file handle at all. The same block
also stated, three weeks after the run had happened twice, that the A/B "is not run
yet". A comment can therefore hold a promise open indefinitely with nothing behind it,
and `config.yaml`, its pinned test and the architecture page can all keep agreeing with
each other about a shipped value while nobody can find the evidence for it.

So this module asks the one question no guard asked: does every measurement artifact a
config comment points at actually exist? Placeholders are skipped on purpose — a name
carrying `<date>` is a template for a future run, not a claim that a file exists, and a
guard that fired on templates would be switched off the first time someone legitimately
wrote one. The corpus is measured and floored before anything is searched, in the style
of `tests/test_arch_review_config_comment_claims.py`: a zero-hit missing-list over a
corpus that quietly shrank to one name would prove nothing, which is the failure mode
this whole family of tests exists to avoid, and `test_the_existence_guard_is_not_vacuous`
is the control beside it.

The last two nodes pin the artifact #5325 published, because publishing the numbers is
what the config comment's pointer was for: the four recorded figures, the run's
provenance, the adoption rule they are judged against, and the decision status. #5325
wrote that status as "still ships `false`, ruling owed" and these nodes pinned it that
way; #5326 ruled on the numbers and turned the key, so the same nodes now pin an adoption
— with the bound the adoption came with. What this file does not do is decide the arm:
no node here re-runs the A/B or asserts which way the key should go.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config.yaml"

#: The artifact #5325 published, named by the block over `focus_legs:`.
FOLLOWUP_MEASUREMENT = REPO / "eval/measurements/prefetch-followup-2026-11-27.md"

#: The four figures #4296's owed-check recorded, spelled as its ledger row spells them.
RECORDED_FIGURES = ("0/3=0.00", "2/3=0.67", "8/9=0.89", "9/9=1.00")

#: A path in a comment: the directory, a name with the characters these names actually
#: use (digits, hyphens, dots, and `<`/`>` for a template), and `.md`. Deliberately not
#: a wildcard match on the surrounding prose — the corpus is path tokens, so a comment
#: that talks about measurements without naming a path is not a promise.
MEASUREMENT_PATH_RE = re.compile(r"eval/measurements/[A-Za-z0-9._<>-]+\.md")


def _raw() -> str:
    """The raw text of `config.yaml`, with the corpus asserted present before use.

    Bytes-then-decode like the sibling module, so a truncated read or a wrong file
    fails here rather than turning the existence check into a clean answer about
    nothing. The size floor and the `eval/measurements/` anchor are both facts about
    the bytes the search below actually reads.
    """
    assert CONFIG.is_file(), f"{CONFIG} is not a file — this test would vacuously pass"
    text = CONFIG.read_bytes().decode("utf-8")
    assert len(text) > 100_000, (
        f"config.yaml read back as {len(text)} chars; the file is well over 100 KB, so "
        "this is a truncated read or the wrong file and a zero-hit answer below would "
        "mean nothing")
    assert "eval/measurements/" in text, (
        "the corpus names no measurement artifact at all, which means the wrong file is "
        "being searched rather than a clean config")
    return text


def _concrete_names(text: str) -> list[str]:
    """Every `eval/measurements/*.md` the text names, deduped, sorted, templates out.

    Shared by the guard and by its own control, on the same rule as the sibling
    module's `_stale_hits`: a control that searches differently than the check it
    controls proves nothing.
    """
    return sorted({m for m in MEASUREMENT_PATH_RE.findall(text) if "<" not in m})


def _template_names(text: str) -> list[str]:
    """The same extraction with the templates kept — the skip, shown rather than
    asserted away."""
    return sorted({m for m in MEASUREMENT_PATH_RE.findall(text) if "<" in m})


# --- clause: a promised artifact exists --------------------------------------

def test_every_concrete_measurement_path_config_promises_exists():
    """#5325 clause 4: no config comment may point at a measurement file that was
    never written.

    The floor is the corpus's own size, measured before the search, not a guess at it:
    thirteen concrete names existed at #5325's triage and the follow-up artifact this
    item published makes fourteen. Below thirteen the corpus has shrunk — comments
    deleted, or the file truncated — and an empty missing-list would be an artifact of
    the corpus rather than a clean bill. The follow-up file is then asserted to be
    among the names searched, because a guard whose corpus had quietly stopped covering
    the one path it was written for is the exact hole this item is about.
    """
    names = _concrete_names(_raw())
    assert len(names) >= 13, (
        f"only {len(names)} concrete eval/measurements/*.md names were found in "
        "config.yaml comments (13 existed at #5325's triage, 14 with the follow-up "
        "artifact); the corpus shrank, so a zero-hit missing-list below would be about "
        "the search and not about the promises")
    assert "eval/measurements/prefetch-followup-2026-11-27.md" in names, (
        "the follow-up artifact is not in the corpus being checked, so this guard is no "
        "longer looking at the promise it was written for")
    missing = [p for p in names if not (REPO / p).is_file()]
    assert missing == [], (
        f"{len(missing)} measurement artifact(s) named in a config comment do not "
        f"exist: {missing}. Either write the artifact or delete the pointer — a comment "
        "that promises a dated measurement file nobody produced is how #5325 started")


def test_the_existence_guard_is_not_vacuous():
    """The control the corpus floor cannot provide: the extraction must FIND a path
    that does not exist, and must SKIP a template, on the same two functions the guard
    uses.

    Both halves are needed. A regex that silently matched nothing would sail through
    the guard forever, and a guard that did not skip `<date>` would go red on ordinary
    forward-looking prose and get loosened until it caught nothing — which is how a
    check like this dies in practice.
    """
    planted = ("numbers land in eval/measurements/prefetch-followup-2099-01-01.md and "
               "later in eval/measurements/some-experiment-<date>.md")
    assert _concrete_names(planted) == [
        "eval/measurements/prefetch-followup-2099-01-01.md"], (
        "the extraction no longer finds a named artifact, so the guard above would pass "
        "on a config full of dangling pointers")
    assert not (REPO / "eval/measurements/prefetch-followup-2099-01-01.md").is_file(), (
        "the planted control file exists, so the missing-list assertion in the control "
        "has stopped meaning anything")
    assert _template_names(planted) == [
        "eval/measurements/some-experiment-<date>.md"], (
        "the template half of the corpus is not being separated the way the guard "
        "assumes, so the skip is not the skip this module documents")


# --- the artifact the pointer resolves to ------------------------------------

def _followup_measurement() -> str:
    """The published artifact's text, with a floor so a stub cannot satisfy the nodes."""
    assert FOLLOWUP_MEASUREMENT.is_file(), (
        f"{FOLLOWUP_MEASUREMENT} is missing; the block over `focus_legs:` names it and "
        "the config comment's whole claim is that its numbers are there")
    text = FOLLOWUP_MEASUREMENT.read_bytes().decode("utf-8")
    assert len(text) > 2_000, (
        f"{FOLLOWUP_MEASUREMENT.name} is {len(text)} chars — too small to hold the "
        "figures, the provenance and the rule, so the assertions below would be grading "
        "a stub")
    return text


def test_the_followup_measurement_carries_the_four_recorded_figures():
    """#5325 clause 1, numbers half: the file holds what #4296's ledger row recorded.

    Both target rates and both must-be-empty denominators, spelled as the ledger spells
    them, and the empty cases are required beside the words that say what they are: a
    bare `0/2` in a table is exactly the thing a later reader will mistake for a
    measured rate, when at n=2 and n=1 it is a count of cases and #4296's own owed entry
    says to record the skills half that way.
    """
    text = _followup_measurement()
    for figure in RECORDED_FIGURES:
        assert figure in text, (
            f"{FOLLOWUP_MEASUREMENT.name} does not carry {figure}, which is one of the "
            "four figures the run came back with")
    for empty in ("0/2", "0/1"):
        assert empty in text, (
            f"the must-be-empty denominator {empty} is not in the artifact")
    assert "case outcomes, not rates" in text, (
        "the artifact states the must-be-empty lines without saying they are case "
        "outcomes, which at n=2 and n=1 reads as a rate it is not")
    assert "identical across" in text, (
        "the artifact never says the must-be-empty behaviour was identical across the "
        "arms, which is the clause of the adoption rule those cases decide")


def test_the_followup_measurement_records_provenance_the_rule_and_the_open_decision():
    """#5325 clause 1, provenance half: a reader can tell where the numbers came from
    and what they were to be judged against; #5326 clause 5, status half: that the
    judgement has been made, on what, and with what bound on it.

    The provenance tokens are the ones that make the numbers checkable rather than
    merely quoted — the commit they were run at, the date, the runner with the flag it
    accepts, the item whose ledger holds the source row, and the fact that the
    2026-11-27 figures are a transcription rather than a re-run. The status line is the
    part most likely to go stale, and #5325 said so: it used to say the arm ships
    `false` and the ruling is owed, and that if anyone ever flipped the key they must
    rewrite this line in the same commit. #5326 did flip it and did rewrite it, so what
    this node now requires of that line is the adoption itself — that the key ships
    `true`, that a named re-run made the ruling and not the commit that published the
    figures as OWED, and the vacuity bound beside it. A bare `owed` was the old match
    and it is gone deliberately: the file still owes three things at its foot, so a
    substring that loose would have kept passing over a status line that quietly went
    back to "not decided".
    """
    text = _followup_measurement()
    for token, why in (
        ("c1c64834", "the HEAD the A/B ran at"),
        ("2026-11-27", "the date of the run"),
        ("eval/run_prefetch_followup_eval.py --arm raw,focus",
         "the runner and the flag it accepts"),
        ("4296-adopt-or-reject-prefetch-followup-focus-legs-on-th.md",
         "the ledger row these figures were transcribed from"),
        ("byte-identical", "the reproducibility of the two runs"),
        ("Transcription, not a re-run",
         "that the 2026-11-27 figures are a back-transcription and not fresh evidence"),
        ("no must-be-empty case got worse", "the adoption rule's third clause"),
        ("Decision status: ADOPTED", "the current decision status"),
        ("ships `true`", "the value the key now ships"),
        ("The re-run that adopted it",
         "that a named fresh run, not the table above, made the ruling"),
        ("not `a729e8dfe`",
         "that the commit recording this ruling as OWED is not its provenance"),
        ("passed vacuously at this n",
         "the bound that the rule's third clause could not be falsified at 0/2 and 0/1"),
    ):
        assert token in text, (
            f"{FOLLOWUP_MEASUREMENT.name} is missing {token} — {why}")
