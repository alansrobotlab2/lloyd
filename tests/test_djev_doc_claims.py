"""What the djev prose is allowed to say about the seams it describes.

Three items live here, each because a description was read as a fact. The first
is `architecture/djev.md`'s record of the #1324 shadow-log leak: the behaviour
that closes the leak is pinned in `tests/test_djev_shadow_isolation.py`, and
this file pins the *other* half — what the doc may now say, and the numbers
inside that prose.

The second is #1372: `app/djev_shadow.py`, `agent_mcp/vault.py` and
`config.yaml` all described the `rerank` seam as a live one production passes
through, while since #1336 the dispatch has made it unreachable except under
the kill switch. Those assertions sit at the bottom of this file because they
are the same shape as the ones above: they read words out of files rather than
running code, so they need no daemon, no engine and no fixture, and every
needle is a string a later reader can `grep` to re-measure.

The third is #3326: the two comments that size the shadow queue — `config.yaml`'s
`shadow.queue_max` and `djev_shadow.DEFAULTS` — each justified the bound with a
rate counted over three seams, while `djev_shadow.SEAMS` has held four since
2026-09-25 and the fourth writes 99.5% of the log. Those nodes sit with the #1372
ones for the same reason and refuse the same two shapes: a seam count that is not
`len(SEAMS)`, and a calibration that asserts a relation the log refutes.

It matters because the doc is where the item came from. §11 carried "Test runs
write to production's shadow log" as an open gap and named #1324, so any
architecture review that read §11 after the fix would have re-filed the item
from the doc's own text — an open-gap list is a to-do list, and a stale entry in
one is worse than no entry, because it looks like a decision. The same section
now carries counts (36 of 44 `dedupe` rows, 27 of 32 `rerank`, 63 fixture rows
left in the log) that name a fixture by its title; if that title is renamed in
`tests/test_backlog_dedupe.py` the counts silently stop meaning anything, so
those titles are pinned against the module that defines them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent_mcp import vault

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "architecture" / "djev.md"

#: The fixture title in `tests/test_backlog_dedupe.py:61` whose 32 rows the doc
#: counts, and the one in `tests/test_backlog_spawn_loop.py:792` that accounts
#: for 4 more. Both are asserted against those modules below, so a rename that
#: would make the doc's counts unfalsifiable fails a test.
FIXTURE_DEDUPE = "http_fetch error body says only the status code on a quarter of calls"
FIXTURE_SPAWN = "graph_refresh is advertised but never called by any tool"

CLOSED_HEADING = "### Closed 2026-09-21 — test runs wrote to production's shadow log (#1324)"


def _section(text: str, heading: str) -> str:
    """From `heading` to the next `## ` line — one section, sliced out."""
    i = text.index(heading)
    j = text.find("\n## ", i + len(heading))
    return text[i: j if j != -1 else len(text)]


def _closed_record(text: str) -> str:
    """The Closed subsection of §11. Asserts its own absence, so a doc that
    dropped the record fails here instead of at some `[1]` index."""
    body = _section(text, "## 11. Known gaps")
    assert CLOSED_HEADING in body, (
        "§11 has no closed record for the shadow-log leak, which means its open-gap "
        "list is still describing #1324 as live — the exact state that re-files it")
    return body.split(CLOSED_HEADING, 1)[1]


def test_the_open_gaps_no_longer_describe_the_shadow_log_leak():
    """Clause 3, first half: `architecture/djev.md` §11 stops listing "Test runs
    write to production's shadow log" as an open gap, and stops pointing at the
    item that closed it.
    """
    open_part = _section(DOC.read_text(), "## 11. Known gaps").split(CLOSED_HEADING, 1)[0]
    assert "Test runs write to production's shadow log" not in open_part, (
        "§11 still lists the leak as an open gap")
    assert "#1324" not in open_part, "the open gaps still point at the item that closed it"
    assert "fixture" not in open_part.lower(), (
        "the open gaps still carry the fixture-row complaint this item closed")


def test_the_open_gaps_no_longer_advertise_the_drift_message_flag_gap():
    """#3113 closed the half of this item that is prose: §11 used to carry
    "`SchemaDrift`'s message names `replay.py --calibrate`, which does not
    exist" as an OPEN gap, and a page that keeps advertising a gap the code no
    longer has is what makes the next arch review re-file the item.

    The changelog line that filed #3113 is history and stays, so the test pins
    both halves: `--calibrate` must survive on this page exactly once, on the
    changelog line that names #3113, and must appear nowhere among the open
    gaps. Without the count the assertion is only half a rail — deleting the
    open bullet AND the changelog line would otherwise pass it.
    """
    text = DOC.read_text()
    open_part = _section(text, "## 11. Known gaps").split(CLOSED_HEADING, 1)[0]
    assert "--calibrate" not in open_part, (
        "§11 still lists the invented `--calibrate` flag as an open gap (#3113)")
    assert "SchemaDrift" not in open_part, (
        "§11's open gaps still name the SchemaDrift message #3113 fixed")
    mentions = [ln for ln in text.splitlines() if "--calibrate" in ln]
    assert len(mentions) == 1, (
        f"`--calibrate` should remain on this page only as the changelog line "
        f"that filed #3113; found {len(mentions)} mentions")
    assert "#3113" in mentions[0], (
        "the surviving mention is not the changelog line that filed #3113, so "
        "the fix has no record of where the claim came from")


def test_the_closed_record_carries_the_mechanism_the_check_and_the_residue():
    """Clause 3, second half: the replacement has to be usable, not merely
    present. Each needle is something a later reader needs and cannot re-derive:
    which fixture the counts refer to, why the paths are redirected instead of
    muted (reverting to `LLOYD_DJEV_SHADOW=0` would make
    `test_djev_rerank_arm.py::test_the_eval_mutes_the_shadow_recorder` pass with
    the `eval/run_eval.py` line under it deleted), why the session fixture never
    restores (a restore at session end is the drain window), the command that
    shows the leak is gone, and the rows still in the file poisoning
    `eval/djev/replay.py --floors`.
    """
    closed = _closed_record(DOC.read_text())
    for needle in ("`tests/conftest.py::_isolate_djev_shadow`",   # the fix, by name
                   "does not restore them",                       # the mechanism that matters
                   FIXTURE_DEDUPE,                         # the fixture the counts name
                   "Paths are redirected rather than",            # the decision…
                   "`LLOYD_DJEV_SHADOW=0` set",                   # …and its reason
                   "test_the_eval_mutes_the_shadow_recorder",     # the test a mute would vacuate
                   "$FH/.local/state/lloyd-djev/shadow.jsonl",    # the check
                   "**does not exist**",                          # its expected result
                   "**What is left, and it is a person's call.**"):  # the residue, still owed
        assert needle in closed, f"the closed record no longer carries {needle!r}"


def test_the_closed_record_still_names_the_two_things_reading_the_log():
    """Closing the leak does not clean the corpus, and the doc must not read as
    if it had. Two writers survive this change: the fixture rows already in the
    file, and the automod gate's tests rung, which runs pytest with `HOME` set to
    the real home — `scripts/automod/gate.py::_child_env` redirects the automod
    and guardian state dirs and sets no djev path (`grep -n DJEV
    scripts/automod/gate.py` → 0 hits). Under the gate a repointed `SHADOW_LOG`
    proves nothing about `Path.home()`, because `Path.home()` is the real home
    there; the property that holds is the line count of the real file across the
    run. Either fact goes missing and the next reader of §9.3 step 5 gets a
    fixture-dominated floor or a false clean bill.
    """
    closed = _closed_record(DOC.read_text())
    assert "63" in closed, "the closed record no longer says how many fixture rows are still in the log"
    assert "replay.py --floors" in closed, "the closed record no longer names what the residue poisons"
    assert "_child_env" in closed, "the closed record no longer names the gate as the un-repointed runner"


def test_the_calibration_procedure_points_at_the_quarantine_first():
    """§9.3 step 5 is where a practitioner goes looking, not §11. It now says the
    floor comes *after* quarantining the pre-fix rows, so the calibration
    procedure cannot be followed in the order that produces a fixture-dominated
    floor.
    """
    doc = DOC.read_text()
    step = doc[doc.index("### 9.3 Adding a seam"):doc.index("### 9.4 Turning a schema")]
    assert step.count("#1324") == 1, "§9.3 step 5 no longer points at the quarantine the floor needs first"
    assert "fixture" in step, "§9.3 step 5 no longer says why quarantine precedes --floors"


def test_the_fixture_titles_the_doc_counts_still_exist():
    """The doc's counts are only checkable while the titles they name are still
    the titles the fixtures write. `tests/test_backlog_dedupe.py` and
    `tests/test_backlog_spawn_loop.py` write the first string into `meta.name`
    and the second into the backlog `name` of every row their dedupe seam
    shadows, which is how 36 of the log's 44 `dedupe` rows are attributable.
    Rename either and the doc's numbers become prose nobody can re-measure.
    """
    doc = DOC.read_text()
    closed = _closed_record(doc)
    assert FIXTURE_DEDUPE in closed, "the closed record no longer names the fixture it counts"
    assert FIXTURE_DEDUPE in (ROOT / "tests" / "test_backlog_dedupe.py").read_text(), (
        f"{FIXTURE_DEDUPE!r} is no longer the fixture title in test_backlog_dedupe.py, "
        "so the row counts in the closed record are no longer checkable")
    assert FIXTURE_SPAWN in (ROOT / "tests" / "test_backlog_spawn_loop.py").read_text(), (
        f"{FIXTURE_SPAWN!r} is no longer the fixture title in test_backlog_spawn_loop.py")


# ── #1372: the rerank seam's prose says when it can fire ────────────────────
#
# The item was filed from prose, not from code, and what follows is four
# PROBE-TIME readings (2026-09-23), not a present-state claim. At that probe
# `app/djev_shadow.py` opened with "Three seams call this — reranking in
# `agent_mcp/vault.py`", `config.yaml` called the hook "The lead seam: both
# `vault_recall` and `memory_ops.recall` pass through it", and
# `architecture/djev.md` said the seam runs "on every recall". Since #1336 none
# of those is true: djev IS the recall's ranker, so the hook sits under an `elif`
# the first arm never reaches. Two things have moved since, which is exactly why
# neither may be kept here as a fact: #1628 re-worded that `config.yaml` comment
# to name the firing condition instead of a rank (which is what lets the guard
# below cover the file at all), and the row stream is a log that grows — what the
# probe read was `rerank` newest at 2026-09-21T08:57:40Z with `dedupe` and
# `entity` still flowing, and the live figure is whatever `djev_status`'s
# `shadow.seam_log` reports per seam, which §6.1 now points to rather than
# restating. A description that presents a structurally dark seam as a live one
# is what makes its silence unreadable — so the descriptions are asserted, not
# just corrected once.

SHADOW_SRC = ROOT / "app" / "djev_shadow.py"
VAULT_SRC = ROOT / "agent_mcp" / "vault.py"
#: The live config. Its `shadow.seams` comments are the seam description no round
#: can repair: `config.yaml` sits in `scripts/automod/spec.py`'s `DENIED_GLOBS`,
#: so a self-modification round that read a wrong sentence in it would have to
#: hand the fix to a human, while the same sentence in `vault.py` is one edit
#: away. That asymmetry is the reason to guard the file, not a reason to skip it —
#: and #3084 is the second item filed from this prose after #1628, so the needle
#: is the reader.
CONFIG_SRC = ROOT / "config.yaml"


def _module_docstring(path: Path) -> str:
    """The module docstring of `path`, by splitting on the delimiters rather
    than importing: this test is about the words, and it must not need a live
    qmd daemon or djev engine to read them."""
    text = path.read_text()
    body = text.split('"""', 2)
    assert len(body) >= 3, f"{path.name} no longer opens with a module docstring"
    return body[1]


def test_the_shadow_docstring_names_when_the_rerank_seam_can_fire():
    """Clause 3. The replacement has to carry the condition, not just drop the
    claim: the kill switch pulled to `qmd` with the engine still answering, and
    structurally dark while djev is the ranker."""
    head = _module_docstring(SHADOW_SRC)
    assert "Three seams call this" not in head, (
        "the module still opens by naming three live callers, one of which "
        "cannot reach the recorder while djev is the recall's ranker")
    for needle in ("kill switch", "qmd", "dark"):
        assert needle in head, (
            f"the module docstring no longer says the rerank seam is dark "
            f"except under the kill switch to qmd — it lost {needle!r}")


#: Every file that describes the seams: the recorder, the caller, the doc the
#: #1324 record above is guarded in, and the live config. #1372 is a defect about
#: descriptions, so the scan covers every surface that carries one rather than
#: only the two the clause names — and the config is the surface a round cannot
#: edit, which is where a description is most likely to be found stale and least
#: likely to be fixed.
SEAM_DESCRIPTIONS = [SHADOW_SRC, VAULT_SRC, DOC, CONFIG_SRC]

#: The claims that make a structurally dark seam read as a live one: a rank
#: ("lead") and a frequency ("on every recall" / "the three shadow seams" — a
#: count of live callers). Both were in the prose #1372 was filed from, and both
#: describe volume where the truth is a condition.
LIVE_SEAM_NEEDLES = ["lead seam", "the three shadow seams"]


def _assert_no_live_seam_claims(text: str, *, where: str, frequency: bool = True) -> None:
    """Refuse any text that describes the rerank seam by a rank or a frequency.

    A helper rather than a node body because the check has two callers proving
    different things: the parametrised node runs it over every guarded file, and
    `test_the_needle_check_refuses_the_sentence_it_exists_to_refuse` feeds it the
    sentence it exists to refuse. A guard whose only green path is "the corpus
    happens to contain no match" cannot be told apart from one that cannot match
    anything, and the file that most needs this one is the file no round may edit.

    `frequency=False` is `vault.py`'s exemption, stated by the node that asks for
    it: it says "on every recall" about the #1335 latency of the graph arm, which
    is true of it.
    """
    lowered = text.lower()
    needles = list(LIVE_SEAM_NEEDLES) + (["on every recall"] if frequency else [])
    for needle in needles:
        assert needle not in lowered, (
            f"{where} still says {needle!r} about the rerank seam. While "
            "djev is the recall's ranker the dispatch never reaches it, so state "
            "the condition it fires under instead of a volume or a rank.")


@pytest.mark.parametrize("path", SEAM_DESCRIPTIONS,
                         ids=["djev_shadow", "vault", "djev.md", "config.yaml"])
def test_no_djev_description_calls_rerank_a_seam_production_reaches(path):
    """Clause 2, second half. "Lead seam" was the phrase in two of these files —
    `app/djev_shadow.py`'s eval-muting paragraph and
    `vault._djev_shadow_rerank`'s own docstring ("The lead seam of the three,
    because every `vault_recall` passes through it") — and "on every recall" was
    in the doc, two sections from the one that knew better (§8.1: "The shadow
    seam does not run when djev ranks"). Those are the claims that make a dark
    seam read as a quiet one, so the needles are asserted, not just corrected
    once: a rank or a frequency is where a stale seam description shows up.

    `config.yaml`'s case was the gap #3084 closes: its `shadow.seams` comment
    carried the lead-seam sentence until #1628, and nothing in the suite read the
    file, so the correction was invisible to every later round."""
    _assert_no_live_seam_claims(path.read_text(), where=path.name,
                                frequency=path != VAULT_SRC)
    if path is VAULT_SRC:
        import inspect
        hook = inspect.getsource(vault._djev_shadow_rerank).lower()
        for needle in ("on every recall", "passes through it", "unconditional"):
            assert needle not in hook, (
                f"`_djev_shadow_rerank` still claims it happens {needle!r}, "
                "which is the sentence that made the seam look live")


def test_the_needle_check_refuses_the_sentence_it_exists_to_refuse():
    """The guard's red side, which is the only thing distinguishing it from a
    no-op. `config.yaml` is in `DENIED_GLOBS`, so the way the lead-seam sentence
    gets back into it is a human edit no round ever sees, and the sole evidence
    the guard would leave is a green parametrisation — which is what #1372's
    correction had for company until now. So the helper is fed the sentence it was
    written for (the one the comment block above quotes, and what
    `config.yaml`'s `shadow.seams.rerank` comment replaced it with in #1628), and
    the assertion is on the needle that bit, not merely on raising.

    The paired green half is the same file's real text: without it, this node
    would only prove the helper is noisy."""
    lead_seam_comment = ("# Reranking, the lead seam: both `vault_recall` and "
                         "`memory_ops.recall` pass through it.")
    with pytest.raises(AssertionError) as raised:
        _assert_no_live_seam_claims(lead_seam_comment, where="config.yaml")
    assert "lead seam" in str(raised.value), (
        f"it raised, but not on the phrase — the needles have moved and the "
        f"parametrised node is now guarding something else: {raised.value}")
    _assert_no_live_seam_claims(CONFIG_SRC.read_text(), where="config.yaml")


#: Both places that size the shadow queue with a frequency sentence: the live
#: config and the recorder's own `DEFAULTS`. #3326 found the same stale claim on
#: each — `config.yaml`'s "a few hundred times a day" and `djev_shadow.py`'s
#: "140-300 times a day" — so one parametrised trio guards both, and a third such
#: comment inherits the three rather than escaping them.
QUEUE_MAX_COMMENTS = [CONFIG_SRC, SHADOW_SRC]

#: The probe #3326 landed on and the three readings it took from
#: `djev_status`'s `shadow.seam_log`: the aggregate over the seven full UTC days
#: 2026-10-18..2026-10-24 (9,241 rows, ~385 an hour), and `action_review`'s share
#: of the store (303,434 of 304,832 rows). Pinned as literals on purpose: these
#: sentences are readings, and a re-read that updates either comment has to move
#: the date and the figures here with it, which is the one thing that keeps a
#: dated rate from quietly becoming a present fact.
SEAM_PROBE_DATE = "2026-10-25"
SEAM_ROWS_PER_DAY = "9,241"
SEAM_ROWS_PER_HOUR = "385"
SEAM_DOMINANT_SHARE = "99.5%"

#: The rates the two comments shipped with. Named because both are refused over
#: the comment's whole text, and a third spelling of "we did not measure" would
#: otherwise slip through the pair.
STALE_QUEUE_MAX_RATES = ("few hundred", "140-300")

#: The calibration sentence #3326 refutes, by its own words: it asserted the
#: bound outlasts an hour of traffic, and a measured hour (~385 rows) has been
#: larger than `queue_max` since the fourth seam's first row, 2026-09-25T18:45Z.
OLD_HOUR_CLAIM = "deep enough to hold an hour"

_DAY_FIGURE = re.compile(r"\b([\d,]+) rows/day\b")
_HOUR_FIGURE = re.compile(r"\b([\d,]+) rows/hour\b")
_PROBE_DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")


def _queue_max_comment(path: Path) -> str:
    """The comment block sitting directly above a `queue_max` declaration.

    Located from the value and walked backwards over comment lines, so re-wrapping
    the prose or inserting a key above it moves the window along rather than
    leaving the check reading a neighbour's comment. Both surfaces put their
    justification in exactly this position; the recorder's `#:` and the config's
    `#` strip to the same prose, which is wrapped in places and so is flattened
    before any figure is read out of it.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    at = [i for i, ln in enumerate(lines)
          if ln.strip().startswith(("queue_max:", '"queue_max"'))]
    assert at, f"`queue_max` is gone from {path.name}, so this check has no subject"
    end = at[0]
    start = end
    while start > 0 and lines[start - 1].strip().startswith("#"):
        start -= 1
    prose = " ".join(ln.strip().lstrip("#").lstrip(":").strip()
                     for ln in lines[start:end])
    prose = " ".join(prose.split())
    assert prose, (
        f"nothing above `queue_max` in {path.name} justifies the bound any more. "
        "The comment that did was the subject of #3326")
    return prose


def _assert_a_dated_probe(flat: str, *, where: str) -> None:
    """Clause 1: a rate a reader can re-measure, not a rate to trust.

    Three things, no more: the unmeasured claim is gone, the reading carries the
    day it was taken, and it names `shadow.seam_log` as the place to re-take it.
    The date and the per-day figure are both pinned, because a sentence that keeps
    a date while swapping the number under it is how a dated reading becomes a
    present fact again — which is the failure this whole item is about.
    """
    for stale in STALE_QUEUE_MAX_RATES:
        assert stale not in flat, (
            f"{where} sizes `queue_max` by {stale!r} again. That figure was #3326: "
            "read `shadow.seam_log`, then write the measurement with its date.")
    dated = _PROBE_DATE.search(flat)
    assert dated, (f"{where}'s `queue_max` comment states a rate with no probe date, "
                   "so no reader can tell how stale the rate is")
    assert dated.group(0) == SEAM_PROBE_DATE, (
        f"{where}'s comment is dated {dated.group(0)} but still quotes the "
        f"{SEAM_PROBE_DATE} readings. Either re-measure or name which probe ran")
    assert "seam_log" in flat, (
        f"{where}'s comment quotes a rate without naming `shadow.seam_log` to "
        "re-measure it against, so the sentence cannot be checked")
    day = _DAY_FIGURE.search(flat)
    assert day, (
        f"{where}'s `queue_max` comment states no `N rows/day` figure, so there is "
        "no rate here to re-measure against `seam_log` — #3326's complaint was a "
        "frequency nobody could re-check, not a frequency nobody liked")
    assert day.group(1) == SEAM_ROWS_PER_DAY, (
        f"{where}'s comment quotes {day.group(1)} rows/day while the "
        f"{SEAM_PROBE_DATE} probe read {SEAM_ROWS_PER_DAY} over "
        "`shadow.seam_log`. The item's own ~28-40/day is refused here: it counted "
        "three of the four seams")


def _assert_the_seam_count_and_its_owner(flat: str, *, where: str) -> None:
    """Clause 2: the comment counts the seams the recorder declares.

    Read with the same `_SEAM_COUNT` that pins §6.1 of `architecture/djev.md` and
    compared against `len(djev_shadow.SEAMS)` — never against a literal four — so
    a fifth seam makes these comments wrong rather than making this check agree
    with them quietly. An absent count is a failure here even though the doc's own
    node lets a page name the set uncounted: for a queue bound, the count IS the
    argument, and a count of three sat unexamined in this comment for a month.
    """
    from app import djev_shadow

    seams = tuple(djev_shadow.SEAMS)
    found = _SEAM_COUNT.findall(flat)
    assert found, (
        f"{where}'s `queue_max` comment puts no count beside `shadow seams`, so it "
        f"cannot be checked against `SEAMS` = {seams}")
    counted = [int(digits) if digits else _NUMBER_WORDS[word.lower()]
               for digits, word in found]
    stale = [c for c in counted if c != len(seams)]
    assert not stale, (
        f"{where}'s comment counts {stale} shadow seams while `SEAMS` holds "
        f"{len(seams)}: {seams}. The comment that sizes the queue has to count the "
        "seams that fill it")
    assert "action_review" in flat, (
        f"{where}'s comment names no dominant seam. `action_review` writes "
        f"{SEAM_DOMINANT_SHARE} of the store, and a rate quoted without it is the "
        "error #3326 was filed on")
    assert SEAM_DOMINANT_SHARE in flat, (
        f"{where}'s comment names `action_review` without its {SEAM_DOMINANT_SHARE} "
        "share, which is the figure that makes it the dominant seam rather than a "
        "fourth name on a list")


def _assert_the_bound_is_a_reporting_bound(flat: str, bound: int,
                                          *, where: str) -> None:
    """Clause 3: no sentence may claim the bound outlasts an hour of traffic.

    Arithmetic against the live `queue_max`, not a phrase match, because the
    failure to catch is the one #3326 nearly shipped: an hour figure small enough
    to leave the old story standing. The day figure has to be a day OF the hour
    figure, so a three-seam rate and a four-seam rate cannot share a sentence, and
    what the bound is actually for — reporting overflow rather than absorbing it —
    has to survive as a reading on the probe's date.
    """
    assert OLD_HOUR_CLAIM not in flat, (
        f"{where}'s comment reasserts that `queue_max` outlasts an hour of traffic. "
        f"A measured hour ({SEAM_ROWS_PER_HOUR} rows, {SEAM_PROBE_DATE}) is larger "
        f"than {bound}, which is the whole finding")
    hour = _HOUR_FIGURE.search(flat)
    assert hour, (
        f"{where}'s comment no longer states an `N rows/hour` figure, so the bound's "
        "calibration is back to an unstated rule of thumb")
    assert hour.group(1) == SEAM_ROWS_PER_HOUR, (
        f"{where}'s comment quotes {hour.group(1)} rows/hour while the "
        f"{SEAM_PROBE_DATE} probe read {SEAM_ROWS_PER_HOUR}")
    hourly = int(hour.group(1).replace(",", ""))
    day = _DAY_FIGURE.search(flat)
    assert day, f"{where}'s comment states an hour with no day beside it"
    daily = int(day.group(1).replace(",", ""))
    assert daily >= 24 * hourly, (
        f"{where}'s comment puts {daily} rows/day beside {hourly} rows/hour, and "
        f"{daily} is not a day of that hour ({24 * hourly}): the two figures are "
        "from different readings, which is how a three-seam rate and a four-seam "
        "rate end up in one sentence")
    assert hourly > bound, (
        f"{where}'s comment quotes {hourly} rows/hour against a `queue_max` of "
        f"{bound} and so still leaves the bound looking deeper than an hour. If the "
        "log really does run under it again, rewrite this calibration rather than "
        "quietly shrink the figure")
    assert "overflow" in flat, (
        f"{where}'s comment dropped what the bound is for: shallow enough that a "
        "real backlog reports overflow instead of absorbing it")


@pytest.mark.parametrize("path", QUEUE_MAX_COMMENTS,
                         ids=["config.yaml", "djev_shadow"])
def test_the_queue_max_comment_states_a_dated_probe_not_a_frequency(path):
    """Clause 1, on both surfaces (and so clause 5 for the recorder's `DEFAULTS`
    comment, whose "140-300 times a day" is the same defect spelled twice).

    The comment exists to justify a number, and until #3326 it justified it with a
    frequency nobody had measured: "a few hundred times a day" was 5-7x high for
    the three seams it named and ~230x low for the four that actually run. What
    replaces an unmeasured claim has to be a measurement plus the way back to it,
    which is the date and the source."""
    _assert_a_dated_probe(_queue_max_comment(path), where=path.name)


@pytest.mark.parametrize("path", QUEUE_MAX_COMMENTS,
                         ids=["config.yaml", "djev_shadow"])
def test_the_queue_max_comment_counts_the_seams_the_recorder_declares(path):
    """Clause 2. Both comments counted three seams; `SEAMS` gained its fourth on
    2026-09-25 and has carried it for a month, during which the fourth wrote
    303,434 rows to the store's 304,832.

    The count is derived from `djev_shadow.SEAMS` through the regex §6.1's node
    already uses, so this node cannot be kept green by a comment that learned to
    say "four" today and means three after the next seam lands."""
    _assert_the_seam_count_and_its_owner(_queue_max_comment(path),
                                         where=path.name)


@pytest.mark.parametrize("path", QUEUE_MAX_COMMENTS,
                         ids=["config.yaml", "djev_shadow"])
def test_the_queue_max_comment_no_longer_claims_the_bound_outlasts_an_hour(path):
    """Clause 3, on both surfaces. The calibration's own words were the item's
    stronger half: "a queue deep enough to hold an hour of traffic would hide the
    overflow this bound exists to report" asserts that 256 exceeds an hour, and a
    measured hour is ~385 rows.

    The bound is read live — `DEFAULTS` for the recorder, the parsed document for
    the config — so this is also the check that refuses a re-tune done under cover
    of a comment: move `queue_max` and the relation this asserts moves with it."""
    from app import djev_shadow

    if path is SHADOW_SRC:
        bound = int(djev_shadow.DEFAULTS["queue_max"])
    else:
        import yaml
        bound = int(yaml.safe_load(path.read_text(encoding="utf-8"))
                    ["djev"]["shadow"]["queue_max"])
    _assert_the_bound_is_a_reporting_bound(_queue_max_comment(path), bound,
                                          where=path.name)


def test_the_probe_sits_in_comments_and_no_value_moved():
    """Clause 4: the entire edit is prose the YAML scanner never sees.

    Three witnesses, because what is being asserted is a landing route. Every line
    carrying one of the probe's figures is a whole-line comment. The bound the
    loader sees is still the recorder's default, so nothing was re-tuned on the way
    past the comment. And `comment_only_change` — the real one, the same call
    `COMMENT_ONLY_GLOBS`'s promotion route makes — has to call this file
    comment-only against its own comment-stripped body, which is where prose that
    had leaked into a quoted scalar or a block string would change the token
    stream and fail. Without that third witness the claim "this needed no human"
    rests on this round's diff alone and proves nothing about the shipped file.
    """
    import yaml

    from app import djev_shadow
    from scripts.automod.spec import COMMENT_ONLY_GLOBS, comment_only_change

    text = CONFIG_SRC.read_text(encoding="utf-8")
    assert CONFIG_SRC.name in COMMENT_ONLY_GLOBS, (
        "`config.yaml` left `COMMENT_ONLY_GLOBS`, so a comment here is a human "
        "edit again and this item's route is gone")
    for ln in text.splitlines():
        if any(needle in ln for needle in (SEAM_PROBE_DATE, "seam_log",
                                           SEAM_ROWS_PER_DAY, SEAM_ROWS_PER_HOUR,
                                           SEAM_DOMINANT_SHARE)):
            assert ln.strip().startswith("#"), (
                f"a probe figure reached outside a whole-line comment: {ln!r}")
    bound = int(yaml.safe_load(text)["djev"]["shadow"]["queue_max"])
    assert bound == int(djev_shadow.DEFAULTS["queue_max"]), (
        f"`config.yaml` now sets `queue_max` to {bound} while the recorder defaults "
        "to a different number. #3326 excludes re-tuning the bound")
    assert f"queue_max: {bound}" in text, (
        "`queue_max` no longer reads as a bare integer, so the value moved")
    stripped = "\n".join(ln for ln in text.splitlines()
                         if not ln.strip().startswith("#"))
    ok, why = comment_only_change(stripped, text)
    assert ok, (f"`config.yaml` does not survive its own comment-only test: {why}")


def test_the_queue_max_prose_check_refuses_the_rates_it_exists_to_refuse():
    """The red side of all three guards, and the only thing telling their greens
    apart from silence. Two seeds, both real text rather than straw.

    The first is the shipped comment as #3326 found it, quoted verbatim from
    `config.yaml` at base 414868f5: the guard must refuse it on the stale rate by
    name. The second is #3326's OWN clause 1 — the "~28-40/day" its triage
    refuted, which carries a date, carries `seam_log` and carries a per-day
    figure, and is still wrong by ~230x because it counts three of four seams.
    Only the count and the hour relation catch that one, which is exactly why
    those two checks are not folded into the first. The paired green half is the
    shipped comment itself, so a guard that had gone deaf would fail here too.
    """
    shipped = ("Small on purpose. The three seams fire a few hundred times a day "
               "between them and a decision is ~40 ms plus prefill, so a healthy "
               "backlog is single digits; a queue deep enough to hold an hour of "
               "traffic would hide the overflow this bound exists to report.")
    with pytest.raises(AssertionError) as stale_rate:
        _assert_a_dated_probe(shipped, where="config.yaml")
    assert "few hundred" in str(stale_rate.value), (
        f"it raised, but not on the stale rate — the needles have moved: "
        f"{stale_rate.value}")
    with pytest.raises(AssertionError) as hour_claim:
        _assert_the_bound_is_a_reporting_bound(shipped, 256, where="config.yaml")
    assert OLD_HOUR_CLAIM in str(hour_claim.value), (
        f"it raised, but not on the calibration it exists to refuse: "
        f"{hour_claim.value}")

    item_own_clause = ("Sized 2026-10-25 from `shadow.seam_log`: the three shadow "
                       "seams write 40 rows/day, so a queue deep enough to hold an "
                       "hour of traffic would hide the overflow this bound reports.")
    with pytest.raises(AssertionError) as wrong_rate:
        _assert_a_dated_probe(item_own_clause, where="config.yaml")
    assert SEAM_ROWS_PER_DAY in str(wrong_rate.value), (
        f"the item's own ~28-40/day got past the figure check: {wrong_rate.value}")
    with pytest.raises(AssertionError) as wrong_count:
        _assert_the_seam_count_and_its_owner(item_own_clause, where="config.yaml")
    assert "SEAMS" in str(wrong_count.value), (
        f"the three-of-four seam count got past the count check: {wrong_count.value}")
    with pytest.raises(AssertionError) as wrong_hour:
        _assert_the_bound_is_a_reporting_bound(item_own_clause, 256,
                                               where="config.yaml")
    assert OLD_HOUR_CLAIM in str(wrong_hour.value), (
        f"the hour-of-traffic calibration got past the relation check: "
        f"{wrong_hour.value}")

    for path in QUEUE_MAX_COMMENTS:
        _assert_a_dated_probe(_queue_max_comment(path), where=path.name)
        _assert_the_seam_count_and_its_owner(_queue_max_comment(path),
                                             where=path.name)


def test_the_seam_section_states_the_row_stream_it_left_behind():
    """§6.1 has to carry the SHAPE of the stream, not its readings, because
    "dark" is only checkable against something and a typed count is not: the
    numbers a reader needs are what `djev_status`'s `shadow.seam_log` reports per
    seam off `shadow.jsonl` itself, and that route can be re-measured while a
    figure in prose cannot.

    The node used to assert the literal `2026-09-21T08:57:40`, which inverted the
    guard: it passed on a doc asserting 34 rows and a newest row that had since
    moved (a `rerank` row landed 2026-10-11T17:44:09Z, so the rollback window
    reopened after the stated end), and it would have failed an honest correction.
    So what stays pinned is what cannot go stale — that the seam is unreachable
    rather than idle, what would lift it, and the pointer to the live source."""
    text = DOC.read_text()
    section = text[text.index("### 6.1"):text.index("### 6.2")]
    assert "structurally dark" in section, (
        "§6.1 no longer says the seam is unreachable rather than idle")
    assert "kill switch" in section, "§6.1 no longer names what would lift it"
    assert "shadow.seam_log" in section, (
        "§6.1 lost the pointer to the live row stream, and with it the only way a "
        "reader can check what §6.1 says about rows — every count typed here is a "
        "dated probe, and an undated one reads as a present state")
    assert "djev_status" in section, (
        "the pointer has to name the route that answers, not just the key inside it")
    probe = "probe 2026-09-23"
    assert probe in section.lower(), (
        f"{probe!r} no longer labels the figures in §6.1, so the 34/145/46 "
        "readings are back to being present-state claims a rerank row can falsify")


def test_the_shadow_hook_says_it_runs_only_under_the_other_ranker():
    """`vault._djev_shadow_rerank` is the one function a reader of the dispatch
    lands on, so its docstring carries the firing condition."""
    import inspect
    doc = inspect.getsource(vault._djev_shadow_rerank)
    assert "qmd" in doc, "the hook's docstring no longer names the ranker it needs"
    assert "djev is the recall's ranker" in doc or "djev ranks" in doc, (
        "the hook's docstring no longer says it is dark while djev ranks")


def test_the_stats_docstring_names_only_a_reader_that_exists():
    """`stats()` says the tool route is its only production reader, and used to
    name `/state` as a second one that never read it — the small version of this
    item's whole shape, a description carrying a consumer nobody wired up. So
    the sentence is pinned: add a reader and the test tells you to say so."""
    import inspect

    from app import djev_shadow
    doc = inspect.getsource(djev_shadow.stats)
    assert "djev_status" in doc, "stats() no longer names the route that reads it"
    assert "/state" not in doc, (
        "stats() advertises /state as a reader again. Grep for its call sites "
        "before adding a consumer back — the claim, not the consumer, is what "
        "has to be true here.")
    assert "djev_shadow.stats()" in (ROOT / "agent_mcp" / "djev.py").read_text(), (
        "the named reader stopped calling stats(), so the docstring is now the "
        "false half")
    readers = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "app").rglob("*.py")
                     if p.name != "djev_shadow.py" and "djev_shadow.stats()" in p.read_text())
    assert readers == [], (
        f"stats() gained a reader under app/ that its docstring does not name: {readers}")


def test_the_rerank_arm_says_it_applies_only_under_qmd_ranking():
    """Clause 2, first half, on the code side: the arm's own docstring and the
    note a caller gets must both name the ranker that lets it run."""
    import inspect
    assert "qmd" in inspect.getsource(vault._djev_rerank_pool), (
        "`_djev_rerank_pool` no longer says it is reached only when qmd ranks")
    assert "qmd" in vault.RECALL_ARM_UNUSED_NOTE, (
        "the unused-knob note no longer tells the caller which ranker would "
        "have applied its knob")


def test_the_recall_schema_does_not_advertise_the_arm_knobs():
    """Clause 2, schema half, as it stands after `d1b2f8e` took the seven eval
    knobs out of the `vault_recall` schema: an undeclared knob is now reported
    as stripped rather than silently obeyed, and the schema itself offers
    neither arm knob. If one is re-added it has to carry the condition in its
    own description — a parameter whose description promises an effect the
    dispatch cannot produce is how this item got filed."""
    import asyncio

    tool = next(t for t in asyncio.run(vault.list_tools()) if t.name == "vault_recall")
    props = tool.input_schema["properties"]
    for knob in ("djev_rerank", "djev_rerank_top"):
        assert knob not in props, (
            f"{knob} is advertised as a `vault_recall` parameter again, and its "
            "description cannot promise an effect the dispatch refuses whenever "
            "djev is the ranker — which is the sentence #1372 was filed from. "
            "It belongs in RECALL_EVAL_KNOBS, where a client that sends it gets "
            "told the knob was stripped.")
        assert knob in vault.RECALL_EVAL_KNOBS, (
            f"{knob} left RECALL_EVAL_KNOBS, so call_tool would let a client set it")


# ── #1944: the P10 ruling, in two files, one number ─────────────────────────
#
# The module docstring and `architecture/harness.md` P10 are read by different
# audiences and were both edited in the same round, so the failure mode worth
# pinning is not "the doc is missing a sentence" but "the two disagree about the
# rate" — the item itself carried a per-day figure 1.7x too low because someone
# divided by the file's span instead of the seam's, and the corrected number only
# survives if a reader is forced to notice when the two halves drift.
AR_PY = ROOT / "app" / "harness" / "action_review.py"
HARNESS_DOC = ROOT / "architecture" / "harness.md"

#: The seam's own first row. Anything that dates the corpus earlier than this is
#: quoting a row from a different seam (the file's head is a `rerank` row).
SEAM_FIRST = "2026-09-25T18:45"
#: Unrelated positives per day, from the 2026-10-01 snapshot the ruling rests on.
PER_DAY = "180.5"


def _p10(text: str) -> str:
    start = text.index("### P10 —")
    end = text.index("### D5 —", start)
    return text[start:end]


def test_the_p10_ruling_and_the_module_agree_on_the_rate_and_the_branch():
    """Clause 4: the tree says what the report says, in both places, with the
    same per-day figure and the same branch."""
    mod = AR_PY.read_text(encoding="utf-8")
    doc = _p10(HARNESS_DOC.read_text(encoding="utf-8"))
    assert PER_DAY in mod, (
        f"the module no longer quotes {PER_DAY}/day, so the P10 ruling and the "
        "code disagree about the volume that closed the question")
    assert f"**{PER_DAY} / day**" in doc, (
        f"`harness.md` P10 no longer quotes {PER_DAY}/day in its own table. It "
        "must be the same figure the module docstring quotes — the whole point of "
        "the ruling is that one measurement produced both.")
    assert "shadow permanently" in mod, "the module stopped naming the branch"
    assert "shadow permanently" in doc, "P10 stopped naming the branch"
    enum = re.search(r"harness\.action_review\.mode:\s*([\w|]+)", doc)
    assert enum and set(enum.group(1).split("|")) == {"off", "shadow"}, (
        f"P10 documents the reviewer's mode enum as {enum and enum.group(1)!r} "
        "while `MODES` in the code has no `warn` — the doc telling someone to set "
        "a mode the code will not accept is the drift this pins")


#: The write-up clause 3 asks for. It lives in the vault because every other
#: knowledge note does; the point of pinning it from here is that the prose and
#: the code are not allowed to drift apart.
MEASUREMENT_NOTE = (Path.home() / "obsidian" / "knowledge" / "ai" /
                    "action-review-threshold-measurement.md")

#: What clause 3 enumerates, in the exact words the note's own figure list uses.
#: A figure the note drops stops being a figure the ruling rests on, and the
#: sentence that fails says which one went.
NOTE_FIGURES = {
    "the branch": "Branch **(b)**",
    "positives over the corpus, per day, over the seam's own span":
        "**963** of **57,325** rows = **180.5/day**",
    "the span itself": "**5.335 days**",
    "the seam's first row, not the file's": "**2026-09-25T18:45:16Z**",
    "the would-fire rate": "**929** positives that ran = **174.1/day**",
    "the tier split": "**961** at tier 1",
    "the tier >= 2 rate": "**0.2/day**",
    "the injected count": "argmax in **0** of 57,325 rows",
    "the hook-denial overlap": "**35 `consistent` + 1 `unrelated`**",
    "the transcript window": "archived at **30 days**",
    "the corpus's own retention": "nothing rotates `shadow.jsonl`",
}


def test_the_measurement_note_states_every_figure_the_ruling_rests_on():
    """Clause 3: the measurement is written up WITH the counts that produced it.

    Six surfaces can state a ruling; only one of them is the write-up, and a
    grader that found the figures in `harness.md` and the module docstring
    correctly declined to credit the note for them. So this node opens the note
    and asks it for each figure by name — branch, per-day rate over the seam's
    own span, the injected count, the hook-denial overlap with its true counts,
    and the retention window the run sat inside — and then checks that the note
    and the tree quote the SAME per-day figure, since one measurement produced
    both. `tests/test_action_review_calibration.py::
    test_the_ruling_reproduces_from_the_committed_extract_with_no_transcripts`
    is what pins those same numbers against the bytes; this one pins them
    against the prose.
    """
    note = MEASUREMENT_NOTE.read_text(encoding="utf-8")
    assert "action_review" in note
    # A figure wrapped across two lines of markdown is the same figure, so the
    # note is matched with its wrapping collapsed and its bold markers intact.
    flat = " ".join(note.split())
    for what, needle in NOTE_FIGURES.items():
        assert needle in flat, (
            f"the write-up no longer states {what} as `{needle}` — clause 3 is "
            "the counts, not the conclusion")
    assert PER_DAY in note, (
        f"the note and `harness.md` P10 must quote the same per-day rate "
        f"({PER_DAY}); one measurement produced both")
    # The item's headline error, kept unrepeatable in prose too: 2026-09-21 is the
    # FILE's head row, not this seam's, and every legitimate mention of it says so.
    for line in note.splitlines():
        if "2026-09-21" in line:
            assert ("rerank" in line or "file" in line.lower()
                    or "missing" in line), (
                "the note dates a row of THIS seam to 2026-09-21, which is the "
                "file's head row and five days before the seam existed — the exact "
                "reading that produced the item's 92/day and the wrong span")


def test_no_claim_dates_the_seam_earlier_than_its_first_row():
    """The item's headline error, made unrepeatable: 92/day came from dividing by
    the file's span, whose first row is a `rerank` row five days before the seam
    existed. The corpus's earliest `action_review` row is 2026-09-25T18:45Z."""
    mod = AR_PY.read_text(encoding="utf-8")
    doc = _p10(HARNESS_DOC.read_text(encoding="utf-8"))
    for name, text in (("action_review.py docstring", mod), ("harness.md P10", doc)):
        assert SEAM_FIRST in text, (
            f"{name} no longer names the seam's own first row ({SEAM_FIRST}), "
            "which is the only anchor that keeps a per-day rate honest")
        early = [d for d in re.findall(r"2026-\d\d-\d\d", text) if d < SEAM_FIRST[:10]]
        assert not early, (
            f"{name} dates something in the seam's history to {early[0]}, before "
            "the first `action_review` row at 2026-09-25 — a row dated earlier "
            "than that belongs to another seam")


# ── #2699: the roster has one owner, and this page restates it twice ─────────

#: `SEAMS` in `app/djev_shadow.py` is the only place the roster is written — the
#: recorder iterates it, `stats()` reports per it, §9.4 counts its gated subset,
#: and §9.3 sends a contributor to it — but this page states the set twice more in
#: prose: a count in the frontmatter `summary:`, and the names in the opening
#: diagram. Neither was graded by anything. `grep -c SEAMS` on this file read 0
#: while five modules read `SEAMS` for behaviour, so the doc agreed with its owner
#: by luck. That is the state that reproduces the defect by itself:
#: `architecture/index.md` carried "three shadow seams" — the number from the
#: commit that first wired three, until a review deleted the integer,
#: and §9.3 step 2 never said the page also lists the set, so a contributor
#: following the procedure made it stale in two fresh places.
_NUMBER_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                 "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}

#: A number counts the seams only when the noun stands beside it, and the number
#: may be a figure or a word — the corpus writes owned counts both ways. Tab and
#: space only, never a newline: a count and its noun are one phrase, not two lines
#: of prose that happen to end and begin near each other.
_SEAM_COUNT = re.compile(
    r"\b(?:(\d{1,2})|(" + "|".join(_NUMBER_WORDS) + r"))"
    r"[ \t]+shadow[ \t]+seams?\b", re.IGNORECASE)

#: A bare lower identifier — a diagram token that can be a seam name, as opposed
#: to the prose continuations that share the visual line (`(the`, `model's`).
_BARE_NAME = re.compile(r"[a-z_][a-z0-9_]*\Z")


def _doc_text() -> str:
    """The doc, read through the module global so a control can aim it at a copy."""
    return DOC.read_text(encoding="utf-8")


def _fenced(text: str) -> str:
    """The concatenation of every ``` fenced block: the diagrams, not the prose.

    The roster is drawn in a diagram, and a node that scanned the whole file would
    meet the §6.1 heading and §9.3's step text as well, neither of which is the
    copy under test here.
    """
    return "\n".join(text.split("```")[1::2])


def _frontmatter_summary(text: str) -> str:
    """The frontmatter's `summary:` value, with its wrapped lines folded together.

    Folding is what makes the number findable: the shipped value breaks mid-list,
    so a line-scoped reader sees half a sentence and reports a clean sweep of a doc
    it never parsed.
    """
    front = text.split("---", 2)[1]
    started = re.search(r"^summary:[ \t]*", front, re.M)
    assert started, (
        "the doc's frontmatter has no `summary:` key, so the copy of the roster "
        "this node exists to grade has moved rather than been fixed")
    rest = front[started.end():]
    stop = re.search(r"^[A-Za-z_][\w-]*:", rest, re.M)
    return " ".join((rest[:stop.start()] if stop else rest).split())


def _summary_seam_counts(text: str) -> list[int]:
    """Every count the `summary:` attaches to the words `shadow seams`.

    An empty list is a passing answer, not a vacuous one: a page may name the set
    without counting it, which is what `architecture/index.md`'s Covers row does
    now, and a count that drifts can never be.
    """
    return [int(digits) if digits else _NUMBER_WORDS[word.lower()]
            for digits, word in _SEAM_COUNT.findall(_frontmatter_summary(text))]


def _roster_line(text: str, seams) -> str:
    """The fenced line that lists the seam names, found by the roster itself.

    Located through the owner rather than a literal so the line is still found after
    a seam lands or leaves: it is the line carrying the most seam names. A roster
    split across two lines then reports its missing half loudly instead of agreeing
    with a page that stopped listing.
    """
    names = set(seams)
    lines = [ln for ln in _fenced(text).splitlines() if ln.strip()]
    return max(lines, key=lambda ln: sum(1 for t in ln.split() if t in names),
               default="")


def _diagram_roster(text: str, seams) -> list[str]:
    """The seam names the diagram lists, in the order it lists them.

    Read as the run of bare identifiers from the first seam name onward, because
    the same visual line also carries prose from the columns to its left. An empty
    answer means the doc names no seam at all, which the caller reads as every seam
    missing — never as a comparison with nothing to compare.
    """
    names = set(seams)
    tokens = _roster_line(text, seams).split()
    first = next((i for i, t in enumerate(tokens) if t in names), None)
    assert first is not None, (
        "the diagram no longer names any seam, so the roster this page draws has "
        f"gone: none of {sorted(names)} appears on a fenced line. §9.3 sends a new "
        "seam to the diagram; a page listing none is not a page in agreement with "
        "`SEAMS`")
    run = []
    for token in tokens[first:]:
        if not _BARE_NAME.match(token):
            break
        run.append(token)
    return run


def test_the_doc_names_exactly_the_seams_the_shadow_recorder_declares():
    """Clauses 1 and 2: both copies on this page are the owner's set, not a memory.

    The roster is `djev_shadow.SEAMS`, so it is read and never re-typed — nothing
    below holds a seam name or a count literal. Two shapes of drift are refused. A
    count that is not `len(SEAMS)` is the defect #2699 was filed on, and a page may
    also name the set with no count at all, which is the fix `index.md` took, so an
    empty count list passes here on purpose. A name the diagram dropped, a name it
    invented, and a name it lists twice are each refused by name, because the
    diagram is the copy a reader copies the roster FROM.
    """
    from app import djev_shadow

    seams = tuple(djev_shadow.SEAMS)
    text = _doc_text()

    counts = _summary_seam_counts(text)
    stale = [c for c in counts if c != len(seams)]
    assert not stale, (
        f"the `summary:` counts the shadow seams {stale} while `SEAMS` holds "
        f"{len(seams)}: {seams}. Either agree or drop the number — the Covers row in "
        "`architecture/index.md` names the set with no integer and needs nobody to "
        "keep it true")

    roster = _diagram_roster(text, seams)
    missing = sorted(set(seams) - set(roster))
    extra = sorted(set(roster) - set(seams))
    twice = sorted({t for t in roster if roster.count(t) > 1})
    assert not (missing or extra or twice), (
        f"the diagram's seam roster {roster} is not the roster the recorder declares: "
        f"missing={missing} undocumented={extra} listed_twice={twice}. §9.3 step 2 "
        "sends a new seam to the diagram as well as to `SEAMS`")


def test_the_seam_roster_check_can_see_a_doc_that_lost_a_seam(tmp_path, monkeypatch):
    """Clause 3's control: the green above has to mean agreement, not an empty scan.

    Three seeds, each aimed at a half that could go vacuous. The summary counts one
    seam more than the owner has — built from `_NUMBER_WORDS` and the match itself,
    so the seed is derived and survives the shipped number changing. The diagram
    loses a seam, taken as `SEAMS[0]` rather than spelled, and the check has to name
    it. And the roster is widened by one name with the doc left exactly as shipped,
    which is what a real fifth seam looks like on the morning before anybody draws
    it: `index.md` sat in exactly that state for the fourth seam's whole life.
    """
    import sys

    from app import djev_shadow

    seams = tuple(djev_shadow.SEAMS)
    shipped = _doc_text()
    here = sys.modules[__name__]

    matched = _SEAM_COUNT.search(shipped)
    assert matched, (
        "the shipped summary names no seam count, so the count half of the check has "
        "nothing to seed and its green is unearned")
    wider_word = next(w for w, n in _NUMBER_WORDS.items() if n == len(seams) + 1)
    bumped = matched.group(0).replace(matched.group(1) or matched.group(2),
                                      wider_word)
    over = tmp_path / "over.md"
    over.write_text(shipped[:matched.start()] + bumped + shipped[matched.end():],
                    encoding="utf-8")
    monkeypatch.setattr(here, "DOC", over)
    seeded = _summary_seam_counts(_doc_text())
    assert seeded == [len(seams) + 1], (
        f"a summary seeded to count {wider_word} shadow seams read as {seeded!r}: "
        "the count in the frontmatter is not being read at all")

    dropped = seams[0]
    line = _roster_line(shipped, seams)
    thinned = tmp_path / "thinned.md"
    thinned.write_text(shipped.replace(line, line.replace(dropped, "", 1), 1),
                       encoding="utf-8")
    monkeypatch.setattr(here, "DOC", thinned)
    lost = set(seams) - set(_diagram_roster(_doc_text(), seams))
    assert lost == {dropped}, (
        f"a diagram seeded without `{dropped}` read as {lost!r}: the roster in the "
        "diagram is not being read")

    widened = seams + (f"seam_{len(seams) + 1}",)
    assert set(widened) - set(_diagram_roster(shipped, widened)) == {widened[-1]}, (
        "a roster widened by one name with the doc unchanged went unreported, so a "
        "real fifth seam would land green")
    assert _summary_seam_counts(shipped) != [len(widened)], (
        "the shipped count matched a roster the owner does not have")


#: What §9.3 step 2 must name, as the step words them: the two places on this page a
#: new seam has to be written into. Fragments rather than a whole sentence, so the
#: pin survives rewording and dies on losing the instruction.
STEP2_PLACES = ("summary:", "diagram")


def _procedure(text: str) -> str:
    """§9.3 "Adding a seam", up to §9.4 — the procedure, not the chapter.

    Bounded on both sides because `tests/conftest.py` cites §9.3 by step NUMBER, so a
    step inserted above the one it names silently re-points that citation at different
    instructions.
    """
    return _section(text, "### 9.3 Adding a seam").split("\n### 9.4")[0]


def _step(text: str, number: int) -> str:
    """One numbered step, cut at the next one — so a neighbour cannot vouch for it."""
    started = re.search(rf"^{number}[.] ", text, re.M)
    assert started, f"the procedure has no step {number}: {text[:80]!r}"
    rest = text[started.end():]
    nxt = re.search(rf"^{number + 1}[.] ", rest, re.M)
    return rest[:nxt.start()] if nxt else rest


def test_the_seam_procedure_sends_a_new_seam_to_the_page_as_well_as_the_code():
    """Clause 4: the procedure is why the defect recurs, so the procedure gets pinned.

    Step 2 always said to add the name to `djev_shadow.SEAMS`; it never said this page
    lists the set too, which is how a contributor who followed §9.3 exactly still left
    the count and the diagram behind — the shape #2699 records. The pin is that the two
    places are NAMED, plus the test that enforces them, so the instruction cannot be
    shortened back to its code-only half unnoticed. The step's LENGTH is not pinned and
    its neighbours are not renumbered: conftest cites step 5, and step 5 is still step
    5.
    """
    step = _step(_procedure(_doc_text()), 2)
    assert "`djev_shadow.SEAMS`" in step, (
        f"step 2 no longer sends a new seam to `SEAMS` at all: {step!r}")
    for place in STEP2_PLACES:
        assert place in step, (
            f"step 2 no longer names {place!r}, one of the two places on this page a "
            "new seam must be written into. Losing it is how #2699 happened: the step "
            f"read {step!r}")
    assert "test_djev_doc_claims.py" in step, (
        "step 2 no longer says which test enforces the page's two copies, so the next "
        f"contributor has no way to find the red they just caused: {step!r}")


def test_the_index_parity_check_still_never_reads_a_rosters_owner():
    """Clause 5's boundary, pinned from this file rather than by editing #2700's.

    `tests/test_architecture_index_parity.py` owns `_OWNED_COUNT` and #2700 is widening
    it to number words; two rounds editing that constant would collide, and nothing
    here touches it. What is asserted instead is the reason this node cannot live
    there: that check counts words in `index.md` and never reads a code owner, so it
    can never answer "does the page still match `SEAMS`". And `index.md`'s live rows
    must not regain a count of their own — the integer there was deleted by the
    `arch-review: doc:index — stale` commit, whose own Review-log quotation of "three
    shadow seams" is the record of doing it, and that file's verbatim log test keeps
    the quotation in place.
    """
    parity = (ROOT / "tests" / "test_architecture_index_parity.py").read_text(
        encoding="utf-8")
    assert "import djev_shadow" not in parity, (
        "the index parity check now reads the seam owner, which is this node's job; "
        "two places reading one owner is how this round and #2700 collide")

    index = (ROOT / "architecture" / "index.md").read_text(encoding="utf-8")
    live = index.split("## Review log")[0]
    hit = _SEAM_COUNT.search(live)
    assert hit is None, (
        f"index.md's live text counts the shadow seams again "
        f"({hit.group(0)!r}) after the doc:index review deleted it; an unowned count "
        "is what this item is about — name the set instead")
    assert "three shadow seams" in index, (
        "the Review-log entry recording that deletion has gone, and "
        "`test_architecture_index_parity.py` forbids rewriting the log")


# ── #3114: §6.2 may not say a dedupe row's null is unreadable ────────────────
#
# §6.2 is what #3114 was filed FROM: it recorded that a `dedupe` shadow row
# cannot tell "never eligible to merge" from "the merge was declined", called
# that unrecoverable, and named the two item numbers that owed the fix. The
# writer now passes `judged`, `spawn_write`, `forced` and the normalized `tags`
# into `meta`, so the paragraph is not free to keep the conclusion — an open gap
# left in a page's live text is a to-do list a later reader re-files, which is
# exactly how #934 came back as #3114. Same shape as `test_the_fixture_claim_
# matches_the_fixture`, one heading over: the prose must state what runs.

#: The keys §6.2 states as recorded, backticked exactly as the section writes
#: them. `name` and `candidates` belong to the set the section names, and the
#: whole set is what `tests/test_djev_shadow_isolation.py::
#: test_an_eligible_spawn_create_records_why_its_merged_into_is_null` asserts
#: against the row, so a key added or renamed in the writer fails here too.
DEDUPE_META_KEYS = ("`name`", "`candidates`", "`judged`", "`spawn_write`",
                    "`forced`", "`tags`")

#: The conclusion, and the measurement it was drawn from. Both are strings a
#: reader can grep to check this node, which is why they are needles and not
#: para-phrases. The wrap is the doc's own: the shipped paragraph broke "cannot
#: be" from "recovered" across a line.
STALE_DEDUPE_CLAIMS = ("the row does not record", "cannot be recovered",
                       "cannot be\nrecovered", "('candidates', 'name')")

#: An item number in a section's live text reads as an open gap. The Review log
#: at the foot of the page keeps both numbers as the record of when they were
#: filed and closed; §11's fixture entry above is the same failure, one heading
#: over, with the same remedy.
OPEN_ITEM_REFS = ("#934", "#3114")


def _dedupe_section(text: str) -> str:
    """§6.2 alone, bounded on BOTH sides.

    Sliced rather than searched whole-page: §6.3 is a different seam, so a
    "`judged`" satisfied by its prose would be a green earned from the wrong
    section — and §6.2 is the only paragraph this item was filed from.
    """
    started = text.find("### 6.2")
    assert started >= 0, (
        "architecture/djev.md has no §6.2 for the dedupe seam any more, so the "
        "prose this node exists to check is not where the item left it")
    end = text.find("### 6.3", started)
    assert end > started, "§6.2 no longer ends where §6.3 begins, so this is not one section"
    return text[started:end]


def _dedupe_problems(text: str) -> list[str]:
    """Every way §6.2 can be wrong about what a `dedupe` row records. Returned,
    not asserted, so the seed below can be run through the same code."""
    section = _dedupe_section(text)
    problems = [f"§6.2 no longer names {k} as recorded in `meta`"
                for k in DEDUPE_META_KEYS if k not in section]
    problems += [f"§6.2 still says {needle!r}" for needle in STALE_DEDUPE_CLAIMS
                 if needle in section]
    problems += [f"§6.2 still points at {ref} as though the gap were open"
                 for ref in OPEN_ITEM_REFS if ref in section]
    return problems


def test_section_6_2_states_the_eligibility_the_dedupe_row_records():
    """Clause 4: §6.2 names `judged`, `spawn_write`, `forced` and `tags` as
    recorded in `meta`, and has neither the "the row does not record which it
    was" sentence, the `('candidates', 'name')` measurement it came from, nor the
    sentence pointing at #934/#3114 as an open gap.

    The keys are then checked against the writer rather than against another
    paragraph, in this file's tradition of reading words out of files: `meta`
    must contain each key the prose names, and `_dedupe` must pass it in — a page
    that names a key the hook never receives is the claim that made this item.
    """
    problems = _dedupe_problems(_doc_text())
    assert not problems, "; ".join(problems)

    import inspect

    from agent_mcp import backlog

    hook = inspect.getsource(backlog._djev_shadow_dedupe)
    caller = inspect.getsource(backlog._dedupe)
    for key in ("judged", "spawn_write", "forced", "tags"):
        assert f'"{key}"' in hook, (
            f"§6.2 says the row records `{key}` and the hook never puts it in `meta`")
        assert f"{key}={key}" in caller, (
            f"`_dedupe` does not pass `{key}`, so the value in the row is a default "
            "or an accident — which is the defect, renamed")


def test_the_dedupe_prose_check_refuses_the_paragraph_it_exists_to_refuse():
    """Red side, for the same reason every other node here runs it: the check is
    not a word list copied off the shipped page. The seed below is §6.2 as it
    stood before this change, word for word, and it is refused on every count the
    clause names. The green half then rides the shipped file."""
    stale = (
        "### 6.2 Backlog dedupe — `agent_mcp/backlog.py::_dedupe`\n\n"
        "The hook sits at the `backlog_write_task` caller that holds `name` and\n"
        "`description`, **not** at `merge_target`. That function is handed rows of\n"
        "`{id, title, status, score, lexical, shared, created, source}` and no body text\n"
        "at all, so the one thing a language model needs to answer the question is the\n"
        "one thing it has never seen. It asks one `same_finding` `choice` per candidate\n"
        "(the top three) in a single canvas. The candidate heads are read by the worker.\n"
        "`actual` is what production did (`merged_into`, `rule`). The shadow fires for\n"
        "every create that has candidates, including human, `force`, `blocker` and\n"
        "`umbrella` writes that were never eligible to merge. For those, `merged_into:\n"
        "null` means \"not eligible\", not \"merge declined\", and the row does not record\n"
        "which it was — and unlike the first draft of this section, that bit cannot be\n"
        "recovered afterwards: `meta` carries `name` and `candidates` and nothing else\n"
        "(measured 2026-09-21 — every `dedupe` row in the live log has the meta key set\n"
        "`('candidates', 'name')`), and the tags and `force` flag that decided\n"
        "`mergeable` — the flag is `judged` at `backlog.py:613-616` today, and `forced`\n"
        "sits beside it at `:613` — are never passed to the hook, though all three are in\n"
        "scope at its call site (`:617`). Filed as #934, and still open there as of\n"
        "2026-10-21: `_djev_shadow_dedupe(args, similar, target, cfg)` takes none of them,\n"
        "so re-filed as #3114.\n"
        "\n### 6.3 Entity SAME/DIFFERENT\n")

    problems = _dedupe_problems(stale)
    assert problems, (
        "the check accepted the paragraph it was written to refuse, so it grades nothing")
    for fragment in ("the row does not record", "('candidates', 'name')", "#934", "#3114"):
        assert any(fragment in p for p in problems), (
            f"the seed carried {fragment!r} and the check did not report it")
    assert any("`spawn_write`" in p for p in problems), (
        "a §6.2 that never names the key is not the §6.2 the clause asks for")

    assert _dedupe_problems(_doc_text()) == [], "the shipped section fails the check it defines"


# ---------------------------------------------------------------------------
# #3115 — what this page may say about the cutoff `djev_rank` judged rows by
#
# Same shape as everything above: the doc is where the item came from (§11
# carried the fixed 0.5 as an open gap), so a §11 that still carries it after
# the fix is a to-do list that re-files a closed item, and a §5.1 that names a
# number without its authority is the sentence that made the annotation read as
# calibrated. The needles are therefore the key names and values the shipped
# tool emits, read out of `agent_mcp/djev.py` rather than typed in here: if the
# code renames a key, this fails and the doc has to move with it.
# ---------------------------------------------------------------------------

RANK_CLOSED_HEADING = ("### Closed 2026-10-21 — `djev_rank`'s fixed 0.5 "
                       "cutoff (#3115)")


def _rank_return_bullet(text: str) -> str:
    """§5.1's bullet describing `djev_rank`'s returned body, up to the sample
    call that follows it."""
    i = text.index("- It returns `ranked:")
    j = text.index("\n```", i)
    return text[i:j]


def test_section_5_1_names_the_cutoff_and_the_state_that_authorises_it():
    """Clause 5, first half. The bullet used to end "`low_label_mass_indexes`:
    the indexes under 0.5" — a number with no stated authority, which is
    exactly how a leftover default reads as a judgement.
    """
    from agent_mcp import djev as tools

    bullet = _rank_return_bullet(DOC.read_text())
    for needle in ("label_mass_floor", "low_label_mass_cutoff",
                   "low_label_mass_cutoff_source", "low_trust",
                   tools.CUTOFF_UNCALIBRATED_FALLBACK, tools.CUTOFF_FROM_SCHEMA):
        assert needle in bullet, (
            f"§5.1 no longer tells a reader about {needle!r}, which the shipped "
            "tool does emit — or the tool renamed it and this page drifted")
    assert "the indexes under 0.5" not in bullet, (
        "§5.1 is back to quoting the bare 0.5 as if it were the rule")
    # The two signals are different things and the page has to say so: with no
    # measured floor `low_trust` is false on every row while the fallback list
    # can still fire, and a reader who conflates them learns the row is fine.
    assert "must not be confused" in bullet


def test_the_open_gaps_no_longer_list_the_rank_cutoff_and_the_record_owns_it():
    """Clause 5, second half: §11 stops listing it as live, and the closed
    record carries what a later reader cannot re-derive."""
    text = DOC.read_text()
    body = _section(text, "## 11. Known gaps")
    assert RANK_CLOSED_HEADING in body, (
        "§11 has no closed record for #3115, so the fixed 0.5 has no owner here "
        "even once the code is fixed — and an open-gap list with no entry for a "
        "shipped decision is the state that re-files the item")
    open_part = body.split(CLOSED_HEADING, 1)[0]
    assert "low_label_mass_indexes" not in open_part, (
        "§11 still lists the rank tool's fixed 0.5 as an open gap")
    assert "#3115" not in open_part, (
        "the open gaps still point at the item that closed it")

    record = body.split(RANK_CLOSED_HEADING, 1)[1]
    for needle in ('schemas.get("rerank")',          # the lookup, by name
                   'floor_for("tool:rank")',          # and the one rejected…
                   "BY_SEAM",                         # …because this has no such key
                   "still `None`",                    # what is NOT fixed
                   "replay.py --floors",              # the instrument, whose corpus
                                                      # is frozen since #3378
                   "0.446",                           # the spread that forbids one
                   "advisory",                        # and it still refuses nothing
                   "app/djev.py:307",                 # the 0.5 deliberately left alone
                   "git grep"):                       # how to re-check it
        assert needle in record, (
            f"the #3115 closed record no longer carries {needle!r}")


# ---------------------------------------------------------------------------
# #3378 — what the rerank floor may promise about the corpus that would set it
#
# Four surfaces told a reader that the `rerank` shadow rows would arrive and
# settle `label_mass_floor`: the comment on the field itself in
# `eval/djev/schemas.py`, the same sentence as §7.3 wraps, §11's #3115 closed
# record, and the docstring of the test whose job is to hold the reason. None of
# them could happen. `vault._djev_shadow_rerank` is the only writer of a
# `rerank` row and it sits below the ranking arm the dispatch returns from
# first (§6.1), so `djev_shadow.seam_log_stats()` answered `dark: true` for
# `rerank` at 2026-10-26T12:12Z while `dedupe`, `entity` and `action_review`
# each answered `dark: false` — the flag discriminates rather than sticks.
#
# What the log does hold is frozen, not empty: `eval/djev/replay.py --floors`
# printed 84 `label_mass` answers over 9 `rerank` requests (min 0.7546, p05
# 0.8548), 12 values on each of the seven 12-question rows and none on the two
# single-question ones, all from the 2026-09-21 and 2026-10-11 rollback windows.
# That is why the needles below are worded as they are: the retired claim misled
# in both directions, pointing a reader at a distribution that cannot grow and
# then reading, to whoever noticed it had not grown, as though there were
# nothing to measure. Whether the frozen 84 are a usable floor basis is
# calibration's ruling and stays owed; the reopen condition is a real ranker
# rollback, observable only on live traffic.
# ---------------------------------------------------------------------------

#: The schema the comment sits on, the doc that same sentence wraps across, and
#: the test file that exists to hold the reason. A fifth such comment inherits
#: the four needles rather than escaping them.
SCHEMAS_SRC = ROOT / "eval" / "djev" / "schemas.py"
SCHEMAS_TESTS = ROOT / "tests" / "test_djev_schemas.py"
FLOOR_COMMENTS = [SCHEMAS_SRC, DOC, SCHEMAS_TESTS]

#: The retired claims. Matched against whitespace-flattened text on purpose:
#: §7.3 breaks the sentence as "so they set this / one.", and a raw substring
#: check sails straight through the line break and reports a green guard over
#: the exact prose it was filed to refuse.
RETIRED_FLOOR_NEEDLES = [
    "set this one",                        # schemas.py's comment, and §7.3's
    "as it accumulates",                   # both again — the growing-corpus claim
    "set it from the seam's own rows",     # §11's #3115 closed record
    "shadow rows set it",                  # test_djev_schemas.py's docstring
]

#: The reason the corpus is frozen, which has to be stated and not merely
#: implied. Same trio as `test_the_shadow_docstring_names_when_the_rerank_seam_can_fire`:
#: the switch, the value that reaches the writer, and the state that follows.
FLOOR_REASON = ("kill switch", "qmd", "dark")

#: The frozen corpus as `seam_log_stats()` and `replay.py --floors` read it at
#: 2026-10-26T12:12Z, and the window the rows came from. Typed as literals for
#: the same reason §6.1's probe is: a reading quoted into prose has to be
#: dateable, or it becomes a present-state claim a new row can falsify — and a
#: new row can only arrive through a rollback, which is what `n` passing 84
#: would report.
FLOOR_PROBE = "probe 2026-10-26"
FLOOR_ANSWERS = "84"
FLOOR_REQUESTS = "9"
FLOOR_WINDOWS = ("2026-09-21", "2026-10-11")

#: The reopen condition, in the words §7.3 and §11 both carry.
FLOOR_REOPEN = "stops being the recall's ranker"

#: §9.3 step 5's instruction to a NEW seam. True of a live seam, and the thing
#: a round weakening the rerank prose could delete by accident.
LIVE_SEAM_STEP5 = "Let the shadow rows accumulate, then set the floor from them"


def _flat(text: str) -> str:
    """Lowercased, with `#` and whitespace collapsed, so a phrase survives both
    the doc's wrapping and a comment block's per-line `#`.

    The `#` matters as much as the newline: the sentence in `schemas.py` wraps as
    "the kill / # switch reaches", and a check that only joins lines would read
    that as the phrase being absent from the file — the same false green the
    newline alone would give, one character earlier.
    """
    return " ".join(text.lower().replace("#", " ").split())


def _assert_no_accumulating_corpus_promise(text: str, *, where: str) -> None:
    """Refuse prose that sends a reader to a corpus that cannot grow.

    A helper rather than a node body for the reason #1372's is one: the
    parametrised node runs it over every guarded file, and
    `test_the_floor_needle_check_refuses_the_sentence_it_exists_to_refuse` feeds
    it the sentences it exists to refuse. A guard whose only green path is "the
    corpus happens not to match" cannot be told apart from one that cannot
    match, and the file that most needs this one — `schemas.py` — is a file no
    item's triage thought to re-read after the seam went dark.
    """
    flat = _flat(text)
    for needle in RETIRED_FLOOR_NEEDLES:
        assert needle not in flat, (
            f"{where} still says {needle!r} about the rerank floor. The only "
            "writer of a `rerank` shadow row is the kill-switch arm to `qmd`, so "
            "while djev is the recall's ranker the seam is structurally dark and "
            "the corpus is frozen: state that, and the rollback that would "
            "reopen it.")


def _rerank_floor_comment() -> str:
    """The comment block sitting on `label_mass_floor=None` inside `RERANK`.

    Scoped to the `RERANK` assignment because `action_review`'s floor is `None`
    too, for a different reason (#1944: permanently shadow, a ruling, not an
    absent corpus), and reading the wrong one would make this guard's asserts
    pass on prose about a different seam.
    """
    text = SCHEMAS_SRC.read_text()
    start = text.index("RERANK = Schema(")
    following = re.search(r"\n[A-Z][A-Z_]+ = Schema\(", text[start + 1:])
    assert following, "no schema follows RERANK, so its block cannot be bounded"
    lines = text[start:start + 1 + following.start()].splitlines()
    hits = [i for i, line in enumerate(lines)
            if line.strip() == "label_mass_floor=None,"]
    assert len(hits) == 1, (
        f"`label_mass_floor=None` is not a single line inside RERANK "
        f"(lines {[i + 1 for i in hits]}), so this guard cannot tell which "
        "field's comment it is reading")
    end = hits[0]
    begin = end
    while begin - 1 >= 0 and lines[begin - 1].lstrip().startswith("#"):
        begin -= 1
    assert begin < end, (
        "the rerank floor has lost its comment entirely: `label_mass_floor=None` "
        "now sits under nothing, and the reason it stays None is unreadable")
    return "\n".join(lines[begin:end])


def _rank_record(text: str) -> str:
    """Everything after §11's #3115 closed heading."""
    assert RANK_CLOSED_HEADING in text, (
        "§11 has lost the #3115 closed record that this item's ruling has to be "
        "written into")
    return text.split(RANK_CLOSED_HEADING, 1)[1]


@pytest.mark.parametrize("path", FLOOR_COMMENTS,
                         ids=["schemas.py", "djev.md", "test_djev_schemas.py"])
def test_no_floor_comment_promises_a_corpus_that_cannot_grow(path):
    """Clauses 1 and 4, the absence half.

    "The SHADOW rows … set this one / `replay.py --floors` prints the
    distribution as it accumulates" was the sentence in three files, and §11's
    "has to set it from the seam's own rows" was the fourth. Each one sends the
    next reader to wait on rows that arrive only on the rollback path, which is
    the waiting that kept #3115's owed entry open after its own record closed.
    """
    _assert_no_accumulating_corpus_promise(path.read_text(), where=path.name)


def test_the_rerank_floor_comment_names_the_kill_switch_and_the_frozen_corpus():
    """Clauses 2 and 3, by presence: the reason and the real state of the
    corpus, not just the deletion of the old ones.

    The trio is the same one the shadow module's docstring is held to
    ("kill switch", "qmd", "dark"), so a rewording that keeps the sentence
    pretty but loses the mechanism fails here rather than in the next triage.
    The figures are asserted because the correction that was filed on the item
    is a measurement: the corpus is frozen at 84 answers over 9 requests, and
    prose saying it is empty is as wrong as prose saying it grows.
    """
    comment = _flat(_rerank_floor_comment())
    for needle in FLOOR_REASON:
        assert needle in comment, (
            f"the floor comment no longer names {needle!r}: it has to say that "
            "the seam is dark because the only writer is the kill switch arm to "
            "`qmd`, and not merely that the floor is unset")
    assert "_djev_shadow_rerank" in comment, (
        "the comment lost the name of the only writer, which is the half a "
        "reader follows to check the claim — the arm is findable, a prose "
        "description of 'the shadow path' is not")
    assert "frozen" in comment, (
        "the comment no longer says what the corpus is: not growing, not empty, "
        "frozen at what the two rollback windows left")
    for figure in (FLOOR_PROBE, FLOOR_ANSWERS, FLOOR_REQUESTS) + FLOOR_WINDOWS:
        assert figure in comment, (
            f"the floor comment lost {figure!r}. The 84/9 figures are a dated "
            "probe of a frozen corpus; dropping either the date or the figures "
            "leaves a reader who cannot re-measure it")
    from eval.djev import schemas
    assert schemas.RERANK.label_mass_floor is None, (
        "the comment explains why the floor is None, and it is not None — so "
        "either the seam reopened through a real rollback and the probe moved, "
        "or a round typed a number here that #3378 left to calibration")


def test_section_7_3_and_the_3115_record_carry_the_ruling_and_the_reopen_condition():
    """Clause 4, the presence half: the doc's two surfaces carry the same
    ruling as the code comment, plus the condition under which the seam records
    again.

    Both places are held to the same needles because they are read by different
    audiences — §7.3 by whoever is deciding a floor, §11 by whoever is reading
    the closed item that promised one — and one of them carrying the truth while
    the other still reads as a to-do is the shape this page's own records keep
    re-filing.
    """
    text = _doc_text()
    places = [("§7.3", text[text.index("### 7.3"):text.index("### 7.4")]),
              ("the §11 #3115 closed record", _rank_record(text))]
    for where, body in places:
        body = _flat(body)
        for needle in FLOOR_REASON:
            assert needle in body, (
                f"{where} no longer states the mechanism ({needle!r}): the floor "
                "is None because the only writer of a `rerank` row is the "
                "kill-switch arm to `qmd` and the seam is dark while djev ranks")
        assert "frozen" in body, f"{where} lost the word the corpus is: frozen"
        assert FLOOR_PROBE in body, (
            f"{where} lost {FLOOR_PROBE!r}, so the 84/9 figures are an undated "
            "present-state claim again")
        for figure in (FLOOR_ANSWERS, FLOOR_REQUESTS) + FLOOR_WINDOWS:
            assert figure in body, f"{where} lost {figure!r}"
        assert FLOOR_REOPEN in body, (
            f"{where} no longer states the reopen condition — the seam records "
            "again only if djev stops being the recall's ranker, which is the "
            "half that turns 'unset' from a dead end into a waiting state")


def test_the_floor_needle_check_refuses_the_sentence_it_exists_to_refuse():
    """The guard's red side, which is the only thing separating it from a no-op.

    Three feedings, one per retired spelling, and the middle one is the point of
    `_flat`: the doc's own sentence has the needle split across a line break, so
    a guard written as a plain substring check over the raw text is green over
    the prose it was filed to refuse. The paired green half is the real text of
    all three files — without it this node would only prove the helper is noisy.
    """
    schema_sentence = (
        "No floor read off any one of them would mean anything for the others, "
        "so the SHADOW rows, which are the seam's own requests on the seam's own "
        "corpus, set this one. `eval/djev/replay.py --floors` prints the "
        "distribution as it accumulates.")
    with pytest.raises(AssertionError) as raised:
        _assert_no_accumulating_corpus_promise(schema_sentence, where="schemas.py")
    assert "set this one" in str(raised.value), (
        f"it raised, but not on the phrase — the needles have moved and the "
        f"parametrised node is guarding something else: {raised.value}")

    doc_sentence = (
        "The shadow rows are the seam's own requests on the seam's own corpus, "
        "so they set this\none. `eval/djev/replay.py --floors` prints the "
        "distribution as it accumulates.")
    with pytest.raises(AssertionError) as wrapped:
        _assert_no_accumulating_corpus_promise(doc_sentence,
                                               where="architecture/djev.md")
    assert "set this one" in str(wrapped.value), (
        "the check did not survive the doc's line break: it saw 'set this' and "
        f"'one.' on either side of a newline and passed the sentence through — "
        f"this is the sentence §7.3 shipped. Raised: {wrapped.value}")

    with pytest.raises(AssertionError) as record:
        _assert_no_accumulating_corpus_promise(
            "`eval/djev/replay.py --floors` has to set it from the seam's own "
            "rows.", where="§11")
    assert "set it from the seam's own rows" in str(record.value), (
        f"the §11 spelling got past the needles: {record.value}")

    for path in FLOOR_COMMENTS:
        _assert_no_accumulating_corpus_promise(path.read_text(),
                                               where=path.name)


def test_the_onboarding_step_still_sends_a_new_seam_to_its_own_rows():
    """Clause 5: the rail against over-correcting.

    §9.3 step 5 tells whoever adds a seam to let its shadow rows accumulate and
    set the floor from them. That is true of a live seam, and `tests/conftest.py`
    cites the step by number as its own reason for existing, so the sentence has
    to survive this round. What #3378 retires is the claim about `rerank`, whose
    rows cannot accumulate — not the instruction the next seam needs, and a
    guard that only noticed step 5 going missing would have let a round delete
    the page's only calibration route to look consistent.
    """
    step = " ".join(_step(_procedure(_doc_text()), 5).split())
    assert LIVE_SEAM_STEP5 in step, (
        "§9.3 step 5 no longer tells a new seam to accumulate its shadow rows "
        "and set the floor from them. That is the route for a live seam; "
        "weakening the rerank prose is not a reason to delete it, and conftest "
        f"quotes this step for exactly that. Read: {step!r}")


#: Where the one `samples` measurement of the TOOL rank path is written down.
#: Three places state it — the handler's own comment, §8.1 and §11 — so one node
#: pins each and a third pins that they still say the same thing.
MEASUREMENT_NEEDLES = ("4 reads on 21/21", "323.9", "133.9", "20/21")


def _open_gaps(text: str) -> str:
    """§11's open-gap bullets, with the Closed subsection cut off, so an
    assertion about what is OPEN cannot be satisfied by the closed record."""
    return _section(text, "## 11. Known gaps").split(CLOSED_HEADING, 1)[0]


def _section_8_1(text: str) -> str:
    """§8.1 alone: the slice stops at §8.2, because `_section` runs to the next
    `## ` and would hand back §8.2 with it."""
    return text.split("### 8.1", 1)[1].split("### 8.2", 1)[0]


def test_the_open_gaps_record_both_samples_rulings_and_neither_stale_claim():
    """#3377: §11's samples bullet stops carrying two sentences that are no
    longer true and starts carrying what was actually measured.

    The two stale sentences: "No seam has measured whether one read is enough
    for its schema" — two have been since 2026-10-26 — and the claim that the
    `djev_decide` input schema "tells the model `samples` defaults to 1", which
    has been false since `7f3622ae` rewrote that description to name the engine's
    auto policy. An open-gap list is a to-do list, so a retracted claim still
    standing in one is a re-filed item waiting to happen.

    Two-sided on purpose: the bullet is about a gap that is STILL open (neither
    `ask` nor `ask_sync` defaults), so the assertions also require the word
    `samples` and both rulings to be there. Deleting the bullet would satisfy
    every absence below and fail these.
    """
    text = DOC.read_text()
    open_part = _open_gaps(text)
    assert "No seam has measured" not in open_part, (
        "§11 still says nobody measured whether one read is enough, which is "
        "the sentence that kept this item open after two seams had been measured")
    assert "defaults to 1" not in open_part, (
        "§11 still claims the djev_decide schema tells the model `samples` "
        "defaults to 1 — false since 7f3622ae rewrote that description")
    assert "Filed as #3112" not in text, (
        "the open gaps still close the #3112 half with a pointer instead of the "
        "measurement that replaced it")
    mentions = [ln for ln in text.splitlines() if "#3112" in ln]
    assert len(mentions) == 1, (
        f"#3112 belongs on this page only as the changelog line that filed it; "
        f"found {len(mentions)} mentions")
    assert "Filed #3112" in mentions[0], (
        "the surviving #3112 mention is not the changelog line, so the item's "
        "history has been rewritten rather than the open gap updated")

    assert "samples" in open_part, (
        "§11 has no samples bullet at all: the entry points still default to "
        "nothing, which is the gap that remains open")
    for needle in ("4 reads on 21/21", "323.9", "133.9", "20/21",   # rank numbers
                   "pins one read",                                  # ruling 1
                   "left on `auto`", "0/15", "~170 ms",              # ruling 2
                   "chars=1200", "#3376"):
        assert needle in open_part, (
            f"§11's samples bullet no longer carries {needle!r}, so the two "
            f"rulings cannot be told apart by a reader who never opens a diff")


def test_section_8_1_records_the_tool_rank_measurement_beside_the_recall_one():
    """Clause 5: §8.1's only `samples` datum used to be the recall ranker's
    "200 ms slower and worse". The tool path is a different canvas —
    `rank(chars=1200)`, up to 16 candidates — and it has now been measured in
    its own right, so the page must carry that number too and keep the old one:
    the recall figure is evidence for the recall shape, not a transferable
    constant, which is exactly why the tool path needed its own run."""
    text = _section_8_1(DOC.read_text())
    for needle in ("+190 ms", "4 reads on 21/21", "20/21", "9/21",
                   "323.9", "133.9", "chars=1200"):
        assert needle in text, (
            f"§8.1 no longer records the tool rank path's own measurement "
            f"({needle!r})")
    assert "200 ms slower" in text, (
        "§8.1 lost the recall figure while adding the tool one. The two are "
        "different canvases and the page has to keep both")


def test_the_three_places_that_state_the_rank_measurement_still_agree():
    """The measurement is written down three times — the handler comment in
    `agent_mcp/djev.py`, §8.1's new bullet, §11's ruling — because each is where
    a different reader looks: the author editing the call, the reviewer of the
    read budget, the arch review sweeping the open gaps. Copy it in three places
    and it drifts in three places, so every number has to appear in all three.
    """
    sources = {
        "agent_mcp/djev.py": (ROOT / "agent_mcp" / "djev.py").read_text(),
        "§8.1": _section_8_1(DOC.read_text()),
        "§11": _open_gaps(DOC.read_text()),
    }
    for name, body in sources.items():
        for needle in MEASUREMENT_NEEDLES:
            assert needle in body, (
                f"{name} no longer states {needle!r}: the tool rank path's "
                "measurement is quoted from three places and they must not "
                "disagree about it")


# ── #4141: config.yaml restates the roster in prose, and got the count wrong ──

#: The two sentences #4141 was filed on, quoted verbatim from `config.yaml` at
#: base 3923ee50. The slot header's claim about what the engine records was
#: wrapped across two comment lines and the `shadow:` block described itself the
#: same way inside its own key; both counted three seams while
#: `djev_shadow.SEAMS` had carried its fourth since 2026-09-25, and the same file
#: said four 36 lines further down. That wrapping is why a plain
#: `grep -n 'shadow seams' config.yaml` printed nothing even on the wrong file —
#: the phrase straddles a line break — so every read below folds a comment
#: paragraph onto one line before matching anything.
SHIPPED_HEADER_CLAIM = "record three production seams in shadow"
SHIPPED_BLOCK_CLAIM = "at three seams"

#: A TRUE sentence the guard must keep: three of the four seams really are
#: rounding beside `action_review`'s 99.5%. Named because the naive widening — a
#: `[num] … seams` window with no qualifier — refuses it, and a guard that refuses
#: a true sentence is a guard somebody deletes.
TRUE_OLD_SEAMS_SENTENCE = ("The three older seams are rounding beside it: over the "
                           "store's 34.6 days `dedupe` wrote 974 rows")

#: The two regions as they shipped and as this item reworded them, line for line.
#: The pair lets a test rebuild the shipped pre-image from the live file, which is
#: the only before-side a node can name: the round's own commit holds the fixed
#: text, the gate runs on a rebased head, and no test may read a stash.
OLD_HEADER_COMMENT = [
    "# three MCP tools (`djev_rank`, `djev_decide`, `djev_status`) and record three",
    "# production seams in shadow — `architecture/djev.md` is the long version.",
]
NEW_HEADER_COMMENT = [
    "# three MCP tools (`djev_rank`, `djev_decide`, `djev_status`) and record every",
    "# seam in `djev_shadow.SEAMS` in shadow — `architecture/djev.md` is the long",
    "# version. That roster owns the count, so this header names none; #4141 is",
    "# what a counted restatement of it turned into.",
]
OLD_SHADOW_BLOCK_COMMENT = [
    "  # at three seams. It changes no decision anywhere: the recorder returns",
    "  # None, drops rather than waits, and runs on its own thread.",
]
NEW_SHADOW_BLOCK_COMMENT = [
    "  # at every seam in `djev_shadow.SEAMS`. It changes no decision anywhere: the",
    "  # recorder returns None, drops rather than waits, and runs on its own",
    "  # thread.",
]

#: The two roster-claim shapes `_SEAM_COUNT` cannot see. It requires the word
#: `shadow` between the number and the noun, and measured over the shipped file it
#: returned `[]` raw and `[four]` over folded comments only, with
#: `record three production seams in shadow -> []` and `at three seams -> []`. That
#: is why the item's own proposed check — "add `config.yaml` to the existing
#: seam-roster node" — would have come out green on the wrong file, and why the
#: shapes are widened before the file they read is. Each keeps its qualifier rather
#: than degrading to a bare `[num] seams`, which would refuse the true sentence
#: above.
_PRODUCTION_SEAM_COUNT = re.compile(
    r"\b(?:(\d{1,2})|(" + "|".join(_NUMBER_WORDS) + r"))"
    r"[ \t]+production[ \t]+seams?\b", re.IGNORECASE)
_AT_SEAM_COUNT = re.compile(
    r"\bat[ \t]+(?:(\d{1,2})|(" + "|".join(_NUMBER_WORDS) + r"))"
    r"[ \t]+seams?\b", re.IGNORECASE)

#: All three spellings the claim takes, scanned together: §6.1's `N shadow seams`
#: plus the two this config writes.
_SEAM_ROSTER_SHAPES = (_SEAM_COUNT, _PRODUCTION_SEAM_COUNT, _AT_SEAM_COUNT)


def _roster_seam_counts(flat: str) -> list[int]:
    """Every seam count in folded prose, across all three shapes it is written in."""
    counts = []
    for shape in _SEAM_ROSTER_SHAPES:
        for digits, word in shape.findall(flat):
            counts.append(int(digits) if digits else _NUMBER_WORDS[word.lower()])
    return counts


def _fold_comment_prose(text: str) -> str:
    """Every whole-line comment in a YAML file, each paragraph folded onto one line.

    Reading one visual line at a time is precisely how the shipped file hid the
    claim from the module's own regex: the count shapes never cross a newline, and
    the header's sentence did. A blank line, a bare `#`, or any non-comment line
    ends a paragraph, so folding can never weld two paragraphs into a phrase that
    neither of them contains.
    """
    paragraphs, current = [], []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") and stripped.lstrip("#").strip():
            current.append(stripped.lstrip("#").strip())
            continue
        if current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    return "\n".join(paragraphs)


def _config_comment_prose(path: Path = CONFIG_SRC) -> str:
    """`config.yaml`'s comment prose, whole file and folded.

    The whole file rather than the block above one key: #4141's two wrong counts
    sat at the djev slot header and inside the `shadow:` block, and
    `_queue_max_comment` — which walks backwards from `queue_max:` over the block
    directly above it, the one window the shipped suite had — could not reach
    either. That unreachable middle is the gap this reader exists to close.
    """
    return _fold_comment_prose(path.read_text(encoding="utf-8"))


def _prose_block(needle: str, *, what: str, path: Path = CONFIG_SRC) -> str:
    """The one comment paragraph carrying `needle`.

    Located by its own words rather than by a line range, so re-wrapping the
    paragraph moves the window along instead of leaving the check reading its
    neighbour's prose. Exactly one paragraph must carry it: two would mean the
    claim was copied somewhere new, and none that it moved.
    """
    blocks = [b for b in _config_comment_prose(path).splitlines() if needle in b]
    assert len(blocks) == 1, (
        f"expected exactly one comment paragraph in {path.name} to carry "
        f"{needle!r} ({what}); found {len(blocks)}, so this window is no longer the "
        "paragraph it was written against")
    return blocks[0]


def _assert_no_stale_roster_seam_count(flat: str, *, where: str) -> None:
    """Refuse prose that counts the seams differently from the roster that owns them.

    `len(djev_shadow.SEAMS)` is read off the module on every call — never a literal
    four — so a fifth seam makes every counted copy in the corpus wrong rather than
    letting this check agree with them quietly. No count at all is a passing answer:
    the roster is nameable through `djev_shadow.SEAMS` without an integer, which is
    what #4141's own reword does. A disagreeing count is not, because the slot
    header is the first thing a reader of the slot reads — believing it,
    `action_review`, which writes 99.5% of the shadow log, reads as a seam nobody
    documented.
    """
    from app import djev_shadow

    seams = tuple(djev_shadow.SEAMS)
    counts = _roster_seam_counts(flat)
    stale = sorted({c for c in counts if c != len(seams)})
    assert not stale, (
        f"{where} counts {stale} seam(s) while `djev_shadow.SEAMS` holds "
        f"{len(seams)}: {seams}. Restate the roster through `djev_shadow.SEAMS` or "
        f"state {len(seams)} — an integer in prose is stale the day a seam lands, "
        "which is what #4141 is.")


def _config_before_4141(text: str) -> str:
    """`config.yaml` as it shipped, rebuilt by swapping the two regions back.

    Each region has to appear exactly once, or the substitution quietly rebuilds
    nothing and every before-side below reads as green.
    """
    for new_lines, old_lines in ((NEW_HEADER_COMMENT, OLD_HEADER_COMMENT),
                                 (NEW_SHADOW_BLOCK_COMMENT,
                                  OLD_SHADOW_BLOCK_COMMENT)):
        new = "\n".join(new_lines)
        assert text.count(new) == 1, (
            "the region #4141 reworded is not the text pinned here, so the "
            f"before/after pair cannot be rebuilt: {new_lines[0]!r}")
        text = text.replace(new, "\n".join(old_lines))
    return text


def test_no_config_comment_counts_seams_the_recorder_does_not_declare():
    """Clauses 1, 2 and 3 together: the file's own prose now agrees with its owner.

    Three claims, because the item is about a reader believing the wrong half of a
    file that states the count twice. The whole comment prose is scanned for any
    roster count differing from `djev_shadow.SEAMS` — not only the `queue_max:`
    block, which is as far as the shipped suite reached. The slot header, the
    paragraph a reader of the djev slot reads first, is graded on its own and has to
    name the roster through `djev_shadow.SEAMS` while carrying no count of its own;
    the `shadow:` block's self-description likewise names no integer. And #3326's
    dated probe keeps every figure — which is what makes this green mean "reworded"
    rather than "the guarded prose went missing". The probe still holds
    `TRUE_OLD_SEAMS_SENTENCE` too, the true three-count the guard above has just
    looked at and declined to refuse.
    """
    prose = _config_comment_prose()
    for figure in (SEAM_PROBE_DATE, SEAM_ROWS_PER_DAY, SEAM_ROWS_PER_HOUR,
                   SEAM_DOMINANT_SHARE):
        assert figure in prose, (
            f"`config.yaml`'s comment prose no longer carries #3326's {figure!r}, "
            "so this node's green half would be an empty file rather than a fixed "
            "one")
    assert TRUE_OLD_SEAMS_SENTENCE in prose, (
        "the true `three older seams` reading is gone from the probe, so the width "
        "of the guard below proves nothing")

    _assert_no_stale_roster_seam_count(prose, where="`config.yaml`'s comment prose")
    assert _roster_seam_counts(prose), (
        "no seam count survives anywhere in the config's prose, so the green above "
        "is silence: #3326's probe still counts the roster once")

    header = _prose_block("`djev_rank`", what="the djev slot header")
    assert SHIPPED_HEADER_CLAIM not in header, (
        "the slot header still claims what the engine records by an integer")
    assert "`djev_shadow.SEAMS`" in header, (
        "the slot header names the roster by neither its owner nor its length, so a "
        "reader still has to guess how many seams record")
    assert not _roster_seam_counts(header), (
        f"the slot header counts the seams again ({_roster_seam_counts(header)}) "
        "instead of pointing at `djev_shadow.SEAMS` — the copy that went stale is "
        "back")

    shadow = _prose_block("WOULD have decided",
                          what="the `shadow:` block's self-description")
    assert SHIPPED_BLOCK_CLAIM not in shadow, (
        "the `shadow:` block still counts its own seams")
    assert not _roster_seam_counts(shadow), (
        f"the `shadow:` block names a seam integer "
        f"({_roster_seam_counts(shadow)}); clause 2 asks it to name the roster, not "
        "a count")


def test_the_config_seam_count_check_refuses_the_two_sentences_it_exists_to_refuse():
    """Clause 4: the red side, seeded with the shipped sentences verbatim.

    Two forms, not one. The two bare sentences are what the item names; the third
    seed is the whole shipped file rebuilt around them, which is the form the guard
    actually meets — a fragment-only green could still come from a reader that
    never folds a file at all. Each raise has to name the count it refused, so a
    refusal raised by some other assertion cannot pass for the bite. The paired
    greens are the width control: the true `three older seams` reading, #3326's own
    true `four shadow seams` figure, and the reworded `at every seam` line all pass
    untouched.
    """
    for seed in (SHIPPED_HEADER_CLAIM, SHIPPED_BLOCK_CLAIM):
        with pytest.raises(AssertionError) as raised:
            _assert_no_stale_roster_seam_count(seed, where="config.yaml")
        assert "3" in str(raised.value), (
            f"it raised, but not on the count: {raised.value}")
        assert "SEAMS" in str(raised.value), (
            f"it raised without naming the roster it disagrees with: "
            f"{raised.value}")

    shipped_prose = _fold_comment_prose(_config_before_4141(
        CONFIG_SRC.read_text(encoding="utf-8")))
    assert (SHIPPED_HEADER_CLAIM in shipped_prose
            and SHIPPED_BLOCK_CLAIM in shipped_prose), (
        "the rebuilt pre-image does not carry both shipped sentences folded onto a "
        "line, so the file form of the red side is not the file #4141 was filed on")
    with pytest.raises(AssertionError) as whole_file:
        _assert_no_stale_roster_seam_count(shipped_prose,
                                           where="config.yaml (as shipped)")
    assert "3" in str(whole_file.value), (
        f"the guard read the shipped file's prose and said nothing: "
        f"{whole_file.value}")

    _assert_no_stale_roster_seam_count(TRUE_OLD_SEAMS_SENTENCE,
                                       where="the rounding reading")
    _assert_no_stale_roster_seam_count(
        f"the four shadow seams in `djev_shadow.SEAMS` wrote {SEAM_ROWS_PER_DAY} "
        "rows/day", where="#3326's probe")
    _assert_no_stale_roster_seam_count(
        "at every seam in `djev_shadow.SEAMS` it changes no decision anywhere",
        where="the reworded shadow block")


def test_the_seam_count_refuses_a_config_whose_owner_moved(monkeypatch):
    """Clause 3's other half: the number compared is the roster's, never a literal.

    `config.yaml` says four and `SEAMS` holds four, so on its own that green cannot
    tell a derived comparison from a hardcoded one. Growing the roster in-process
    must therefore make the config's own `four` wrong — the same inversion a fifth
    seam would cause for real — and putting it back must clear it. A node that only
    ever sees four agreeing with four proves nothing about which four it used.
    """
    from app import djev_shadow

    prose = _config_comment_prose()
    assert len(djev_shadow.SEAMS) == 4, (
        "the roster is no longer four deep, so this node's premise — that the "
        "config's `four` and the owner's `four` agree by luck today — has moved; "
        "re-read the length and re-pin the inversion below")
    monkeypatch.setattr(djev_shadow, "SEAMS", tuple(djev_shadow.SEAMS) + ("fifth",))
    with pytest.raises(AssertionError) as grown:
        _assert_no_stale_roster_seam_count(prose, where="config.yaml")
    assert "4" in str(grown.value), (
        "with the roster grown, the config's `four` is still accepted, so the "
        f"comparison is against a literal: {grown.value}")
    monkeypatch.undo()
    _assert_no_stale_roster_seam_count(prose, where="config.yaml")


def test_the_4141_reword_is_comment_only_and_moves_no_value_the_loader_sees():
    """Clause 5: the fix is prose, through the route #3326 shipped by.

    `config.yaml` sits in `DENIED_GLOBS`, and what lets a round land a change in it
    is `COMMENT_ONLY_GLOBS` plus `comment_only_change`'s two checks — an identical
    scanner token stream and an equal parsed document. Both are run here on a real
    before/after pair rebuilt from the shipped file, so the claim is about this edit
    rather than about the file's general shape. The two values the surrounding prose
    talks about are asserted unchanged on each side: the parsed
    `djev.shadow.queue_max`, still the recorder's own default, and `djev.enabled`.
    Then #3326's probe is re-read through the shipped window, because clause 2
    protects those figures from this round's rewording.
    """
    import yaml

    from app import djev_shadow
    from scripts.automod.spec import COMMENT_ONLY_GLOBS, comment_only_change

    after = CONFIG_SRC.read_text(encoding="utf-8")
    before = _config_before_4141(after)
    assert CONFIG_SRC.name in COMMENT_ONLY_GLOBS, (
        "`config.yaml` left `COMMENT_ONLY_GLOBS`, so a comment here is a human "
        "edit again and this item's route is gone")

    ok, why = comment_only_change(before, after)
    assert ok, f"`comment_only_change` refused the #4141 reword: {why}"

    parsed_before = yaml.safe_load(before)
    parsed_after = yaml.safe_load(after)
    assert parsed_after["djev"]["enabled"] is True
    assert parsed_before["djev"]["enabled"] == parsed_after["djev"]["enabled"], (
        "`djev.enabled` moved alongside the comments")
    assert (parsed_after["djev"]["shadow"]["queue_max"]
            == parsed_before["djev"]["shadow"]["queue_max"]
            == int(djev_shadow.DEFAULTS["queue_max"])), (
        "`djev.shadow.queue_max` moved alongside the comments, or stopped matching "
        "the recorder's default")

    for lines in (NEW_HEADER_COMMENT, NEW_SHADOW_BLOCK_COMMENT):
        for line in lines:
            assert line.strip().startswith("#"), (
                f"a #4141 line is not a whole-line comment: {line!r}")

    queue_max_now = _queue_max_comment(CONFIG_SRC)
    for figure in (SEAM_PROBE_DATE, SEAM_ROWS_PER_DAY, SEAM_ROWS_PER_HOUR,
                   SEAM_DOMINANT_SHARE):
        assert figure in queue_max_now, (
            f"the probe above `queue_max:` lost {figure!r}, which #3326 pinned and "
            "clause 2 excludes from this change")


# ---------------------------------------------------------------------------
# §15's #4410 passage: the byte cap is enforced now, so the doc may not say otherwise
# ---------------------------------------------------------------------------

def _cap_claim_problems(text: str, *, enforced: bool, prefix: str, stamp_fmt: str,
                        max_backups: int, read_through: str) -> list[str]:
    """Grade the doc's `max_log_mb` passage against the recorder's own facts.

    Every value the passage asserts is passed in from the module rather than written
    here, because the failure this exists for is the two drifting apart in either
    direction: the doc claiming a bound the code does not enforce, and the code changing
    its backup name or ceiling out from under a doc that still describes the old one.
    """
    folded = " ".join(text.split())   # the passage wraps mid-sentence
    out: list[str] = []
    # The key is written `djev.shadow.max_log_mb`, so the closing backtick is what sits
    # beside the name; the second form catches the claim however it is introduced.
    if ("max_log_mb` is a bound with no reader" in folded
            or "is a bound with no reader anywhere in the tree" in folded):
        out.append("the doc still states in the present tense that nothing reads "
                   "`max_log_mb` — #4410 is the item that made the key mean something")
    if not enforced:
        out.append("the doc says `_write` enforces the cap and `_write` does not call "
                   "`_enforce_cap`, which is exactly the claim #4410 was filed about")
    for token, why in (
            (f"`{prefix}<YYYYMMDD>`", "the dated backup name the rotation produces"),
            (f"`{read_through}()`", "where the cap is read from at write time"),
            (f"`MAX_BACKUPS` = {max_backups}", "the ceiling on accumulated backups")):
        if token not in folded:
            out.append(f"the passage no longer names {why}: {token!r}")
    if stamp_fmt not in _rotate_source():
        out.append(f"the doc writes the backup stamp as `{stamp_fmt}` but `_rotate` "
                   "no longer formats it that way")
    return out


def _rotate_source() -> str:
    import inspect
    from app import djev_shadow
    return inspect.getsource(djev_shadow._rotate)


def test_the_max_log_mb_passage_describes_the_rotation_the_code_performs():
    """#4410 clause 4: `architecture/djev.md` used to record that
    `djev.shadow.max_log_mb` "is a bound with no reader anywhere in the tree", which was
    true — `git grep -n max_log_mb` returned the `DEFAULTS` line and that sentence and
    nothing else, while the store it bounds stood at 478,739,826 bytes, 1.78x the cap the
    key declared. The bound is enforced now, so the sentence is retired and what replaces
    it is pinned to the code that has to keep it true.
    """
    import inspect
    from app import djev_shadow

    write_src = inspect.getsource(djev_shadow._write)
    problems = _cap_claim_problems(
        _doc_text(),
        enforced="_enforce_cap(" in write_src,
        prefix=djev_shadow.BACKUP_PREFIX,
        stamp_fmt="%Y%m%d",
        max_backups=djev_shadow.MAX_BACKUPS,
        read_through="config")
    assert problems == [], "the #4410 passage and the recorder disagree:\n  " + \
        "\n  ".join(problems)

    retired = ("  `djev.shadow.max_log_mb` is a bound with no reader anywhere in the "
               "tree, and")
    seeded = _doc_text().replace(
        "`djev.shadow.max_log_mb` used to be a bound with no reader anywhere in",
        retired)
    assert seeded != _doc_text(), (
        "this control's anchor moved, so the retired claim could come back and this "
        "node would still pass")
    assert _cap_claim_problems(
        seeded, enforced=True, prefix=djev_shadow.BACKUP_PREFIX, stamp_fmt="%Y%m%d",
        max_backups=djev_shadow.MAX_BACKUPS,
        read_through="config"), (
        "putting the present-tense claim back into the doc changed nothing, so the "
        "sentence #4410 retired is not actually pinned")


# ---------------------------------------------------------------------------
# §15's #4410 passage: the log's byte cap, and what the doc may claim about it
# ---------------------------------------------------------------------------

def _cap_passage(text: str) -> str:
    """The doc's own sentences about `djev.shadow.max_log_mb`, folded onto one line.

    Folded because the passage wraps mid-sentence: read a line at a time and the
    retired claim arrives split as "…is a bound with no reader anywhere in" and "the
    tree, and…", which is two strings and grades as neither.
    """
    at = text.index("max_log_mb")
    return " ".join(text[max(0, at - 400):at + 2000].split())


def _cap_passage_problems(text: str, *, enforced: bool, prefix: str,
                          max_backups: int) -> list[str]:
    """Every way the passage can stop matching the recorder, as a list of sentences.

    A function returning problems rather than a bare assert, so the control below can
    aim it at a seeded copy: a doc-claims node whose green means "the scan found
    nothing" is the instrument #1372 was filed against.
    """
    passage = _cap_passage(text)
    out: list[str] = []
    # The key is written `djev.shadow.max_log_mb`, so a leading backtick would never
    # match it — and the words that decide this claim are not the phrase at all but the
    # two in front of it: "used to be a bound with no reader" is history, "is a bound
    # with no reader" is a live assertion that the recorder ignores its own cap.
    for hit in re.finditer(r"a bound with no reader", passage):
        head = passage[max(0, hit.start() - 40):hit.start()]
        if "used to" not in head:
            out.append("the doc asserts in the present tense that nothing reads the "
                       f"cap — {head[-32:]!r} + 'a bound with no reader' — which is the "
                       "claim #4410 was filed to end")
            break
    if not enforced:
        out.append("`_write` no longer calls `_enforce_cap`, so the doc's account of "
                   "the write path is the one #4410 removed")
    for token, why in ((f"`{prefix}<YYYYMMDD>`", "the dated backup name it rotates to"),
                       ("`config()`", "where the cap is read from"),
                       (f"`MAX_BACKUPS` = {max_backups}", "the backup ceiling"),
                       ("newest row per seam", "what survives the cut")):
        if token not in passage:
            out.append(f"the passage no longer names {why}: {token!r}")
    return out


def test_the_max_log_mb_passage_describes_the_bound_the_code_enforces():
    """#4410 clause 4: `architecture/djev.md` said `djev.shadow.max_log_mb` "is a bound
    with no reader anywhere in the tree", and at filing that was exactly true — `git grep
    -n max_log_mb` returned the `DEFAULTS` line and this sentence and nothing else, while
    the store it bounds stood at 478,739,826 bytes, 1.78x the cap its own key declared.

    The key is enforced now, so the sentence has moved into the past tense and the rest
    of the passage describes the rotation. Both halves are pinned to the recorder rather
    than to copies of its constants: the name the backup is written under, the ceiling on
    how many are kept, and the fact that the write path calls the enforcement at all.
    """
    import inspect

    from app import djev_shadow

    facts = dict(enforced="_enforce_cap(" in inspect.getsource(djev_shadow._write),
                 prefix=djev_shadow.BACKUP_PREFIX,
                 max_backups=djev_shadow.MAX_BACKUPS)
    problems = _cap_passage_problems(_doc_text(), **facts)
    assert problems == [], "the doc and the recorder disagree:\n  " + "\n  ".join(problems)

    # Clause 2's other half, on the code side: the cap has to be read as MB AT WRITE
    # TIME. A constant baked into the module would keep every assertion above green.
    cfg_src = inspect.getsource(djev_shadow._cap_bytes)
    assert "1024 * 1024" in cfg_src, (
        "`_cap_bytes` no longer converts the config value from MB to bytes, so the "
        "shipped 256 would mean 256 bytes and rotate on every append")
    assert "config()" in inspect.getsource(djev_shadow._enforce_cap), (
        "`_enforce_cap` no longer reads `config()`, so the cap is a module constant "
        "again and `djev.shadow.max_log_mb` has gone back to being a comment")

    shipped = _doc_text()
    retired = shipped.replace(
        "`djev.shadow.max_log_mb` used to be a bound with no reader anywhere in\n"
        "  the tree",
        "`djev.shadow.max_log_mb` is a bound with no reader anywhere in\n  the tree")
    assert retired != shipped, (
        "the anchor this control seeds is gone from the doc, so the retired claim could "
        "come back and this node would not notice")
    assert _cap_passage_problems(retired, **facts), (
        "restoring the present-tense claim about the cap changed nothing, so the "
        "sentence #4410 retired is not actually pinned")

    over_ceiling = _cap_passage(shipped).replace(
        f"`MAX_BACKUPS` = {djev_shadow.MAX_BACKUPS}", "`MAX_BACKUPS` = 9")
    assert over_ceiling != _cap_passage(shipped), "the seed did not land"
    widened = shipped.replace(
        f"keeps at most `MAX_BACKUPS` = {djev_shadow.MAX_BACKUPS} of them",
        "keeps at most `MAX_BACKUPS` = 9 of them")
    assert _cap_passage_problems(widened, **facts), (
        "the doc could claim a backup ceiling the module does not implement and this "
        "node would stay green")

# ── #4788: the bracket ranking that was measured and rejected is on THIS page ──
#
# `architecture/retrieval.md` §4 prices a djev tournament over 64 rows at hit
# −0.046, MRR −0.035, 2.7× slower, and until this round that row was the
# mechanism's only record anywhere in the tree: `grep -ci tournament
# architecture/djev.md` returned 0 while this page carried the *other* rejection
# (#1345's canvas widening, §2.2) and every latency number a cost estimate needs.
# The reader of a "should we rank by bracket?" question opens this page, finds #1345,
# and concludes the bracket is a third mechanism, untried — which is verbatim what
# backlog #4787 wrote into its Risks section on 2026-12-02, ten weeks after the row
# landed. The cost of a rejection that lives in one table row in another file is
# therefore not cosmetic: it is a re-run of a measured experiment. #4788's fix is to
# put the rejection where the question is asked, and these nodes keep the two pages
# saying the same numbers, because a copy that drifts is how a second page becomes
# the source of a wrong answer.
#
# §7 is this page's own measurement record, and clause 2 requires it untouched; the
# last node here pins the sentences it rests on, so a "helpful" rewording in this
# round's diff that also tidied §7 goes red.

RETRIEVAL_DOC = ROOT / "architecture" / "retrieval.md"
SEC_8_1 = "### 8.1 djev ranks the recall (#1336, 2026-09-21)"
NOT_KEPT_HEADING = "## 4. What was measured and not kept"

#: The two figures of the bracket's loss, keyed by the metric they are deltas of.
_TOURNAMENT_DELTA = re.compile(r"(hit|MRR)\s*[−-]\s*(0\.\d+)", re.IGNORECASE)
_TOURNAMENT_SLOWER = re.compile(r"(\d+(?:\.\d+)?)×\s*slower")

#: Sentences §7 has always carried. They are pinned verbatim because clause 2 is a
#: "do not disturb" clause, and the only way to check one over prose is to name the
#: prose. Each is a measured quantity with its units, not a connective.
_SEC_7_MEASUREMENTS = (
    "The least-squares fit is **35.5 ms fixed + 1.2 ms per extra decision**.",
    "1,016 ms four at a time (4.0/s)",
    "Throughput falls from 6,778 to 3,732 tok/s",
    "doc_hit +0.023 (2/0), MRR +0.007",
)

#: §2.2's rejection of the wider canvas — the one this page already had, and the
#: reason a reader of a ranking question left believing the page listed its rejections.
_CANVAS_REJECTION = "**Widening `CANVAS` was measured and rejected (#1345, 2026-09-21).**"


def _flat7(text: str) -> str:
    """Whitespace-collapsed, typographic-minus-normalised prose."""
    return " ".join(text.replace("\u2212", "-").split())


def _sec_8_1(text: str) -> str:
    """§8.1 up to the next `### ` heading; asserts the heading still exists."""
    if SEC_8_1 not in text:
        raise AssertionError(f"{SEC_8_1!r} is not a heading any more, so the section "
                             "that describes the served ranker has moved")
    rest = text.split(SEC_8_1, 1)[1]
    body = rest.split("\n### ", 1)[0]
    assert body.strip(), "§8.1 has no body"
    return body


def _rejection_problems(sec81: str) -> list[str]:
    """What this page must say about the bracket, as a predicate so the control node
    can plant its absence rather than assert the same regex twice."""
    flat = _flat7(sec81)
    low = flat.lower()
    problems = []
    if "tournament" not in low:
        problems.append("§8.1 never uses the word the next proposer will grep for "
                        "('tournament')")
    if "worse on every metric" not in low:
        problems.append("§8.1 does not say the bracket lost on every metric, which is "
                        "the finding #4787 re-filed against")
    for label, figure in (("hit", "0.046"), ("MRR", "0.035")):
        if not _TOURNAMENT_DELTA.search(sec81):
            problems.append(f"§8.1 states no {label} delta for the bracket")
        elif f"{label.lower()} -{figure}" not in _flat7(sec81).lower():
            problems.append(f"§8.1's rejection does not carry {label} -{figure}")
    if not _TOURNAMENT_SLOWER.search(sec81):
        problems.append("§8.1 states the loss but not the cost, so the row cannot be "
                        "used to decline a re-run")
    if ("architecture/retrieval.md" not in sec81 or "§4" not in sec81
            or "what was measured and not kept" not in low):
        # The heading number and its title are checked apart: the page cites the
        # section as `§4 "What was measured and not kept"`, and a predicate that
        # demanded the heading's exact `4. …` spelling would grade typography.
        problems.append("§8.1 does not cross-reference the table the row lives in "
                        "(`architecture/retrieval.md` §4, What was measured and not kept)")
    return problems


def test_the_recall_ranking_page_records_the_tournament_rejection():
    """Clause 2: this page now names the bracket, its measured loss, its cost, and
    the table it came out of."""
    problems = _rejection_problems(_sec_8_1(DOC.read_text(encoding="utf-8",
                                                           errors="replace")))
    assert problems == [], "§8.1 under-reports the rejected ranking:\n  " + \
        "\n  ".join(problems)


def test_the_tournament_claim_shows_itself_failing_on_a_page_that_only_lists_the_win():
    """The control: strip the rejection paragraph and the node above bites.

    Without this, "§8.1 mentions tournaments" could be satisfied by any future
    sentence, including one advertising the bracket as untried — the exact opposite
    of what the clause is for.
    """
    doc = DOC.read_text(encoding="utf-8", errors="replace")
    sec81 = _sec_8_1(doc)
    assert _rejection_problems(sec81) == [], (
        "the real section already fails, so the control below seeds nothing")
    stripped = re.sub(r"- \*\*A bracket over the pool.*?rebuilding a reorder\.",
                      "", sec81, flags=re.DOTALL)
    assert stripped != sec81, (
        "the rejection is not the paragraph this control removes, so its deletion "
        "would go unnoticed")
    assert _rejection_problems(stripped), (
        "a §8.1 with no bracket rejection at all still passes, so the clause is "
        "pinned by nothing")


def test_the_two_pages_agree_on_the_tournament_numbers():
    """The seam: one measurement, two files, extracted from both and compared — never
    compared to a literal transcribed into this test.

    #4787 nominated MRR as the judge of a re-run, so an MRR delta that drifts
    between the table and this page is the figure a future round will price its
    re-implementation with.
    """
    doc = _flat7(_sec_8_1(DOC.read_text(encoding="utf-8", errors="replace")))
    retrieval = RETRIEVAL_DOC.read_text(encoding="utf-8", errors="replace")
    assert NOT_KEPT_HEADING in retrieval, (
        "architecture/retrieval.md no longer has the §4 table this page points at")
    row = [ln for ln in retrieval.splitlines()
           if ln.startswith("|") and "tournament" in ln.lower()]
    assert len(row) == 1, (
        f"§4 has {len(row)} tournament rows; the cross-reference has no single target")
    flat_row = _flat7(row[0])
    # Compared as SETS of (metric, figure): the §4 row states the cost twice, once in
    # its own verdict and once quoting #1353's wording, and a repeated figure is not a
    # disagreement. What must not differ is which figures are asserted at all.
    here = sorted({(m.lower(), f) for m, f in _TOURNAMENT_DELTA.findall(doc)})
    there = sorted({(m.lower(), f) for m, f in _TOURNAMENT_DELTA.findall(flat_row)})
    assert here and here == there, (
        f"the two pages disagree on the bracket's deltas: this page {here}, "
        f"§4 {there}")
    slower_here = set(_TOURNAMENT_SLOWER.findall(doc))
    slower_there = set(_TOURNAMENT_SLOWER.findall(flat_row))
    assert slower_here and slower_here == slower_there, (
        f"the two pages disagree on how much slower it was: {slower_here} vs "
        f"{slower_there}")

    planted = doc.replace("hit -0.046", "hit -0.040")
    assert planted != doc, "the seeded figure is not in this page, so it controls nothing"
    assert sorted({(m.lower(), f) for m, f in _TOURNAMENT_DELTA.findall(planted)}) != there, (
        "a page quoting a different hit delta than the table still agrees with it, "
        "so the comparison is decorative")


def test_section_sevens_measurements_and_the_canvas_rejection_are_untouched():
    """Clause 2's other half: adding a rejection to §8.1 left §7's measurements and
    §2.2's #1345 rejection exactly as they were.

    The new paragraph belongs in the section that describes the served ranker, so §7
    staying free of the word is asserted too: a second copy of the finding down in
    the measurements section is a second thing to keep in sync for no gain.
    """
    text = DOC.read_text(encoding="utf-8", errors="replace")
    sec7 = _section(text, "## 7. What the measurements said")
    flat7 = _flat7(sec7)
    missing = [s for s in _SEC_7_MEASUREMENTS if _flat7(s) not in flat7]
    assert not missing, (
        "§7 lost measurement sentences this round had no reason to touch:\n  "
        + "\n  ".join(missing))
    assert "tournament" not in sec7.lower(), (
        "the bracket rejection was written into §7 as well as §8.1; one copy is the "
        "rule, two are a drift waiting to happen")
    assert _flat7(_CANVAS_REJECTION) in _flat7(_section(text, "## 2. Serving")), (
        "§2.2's #1345 rejection is gone, and with it the one prior rejection this "
        "page has always carried")


# ---------------------------------------------------------------------------
# §7.3's reopen condition after #5330: what it counts on, and the anchor that
# keeps the `max_log_mb` guard pointed at its own passage
# ---------------------------------------------------------------------------

#: The corpus's name comes from the code, not from a literal here. The one property that
#: keeps the corpus alive is that `_prune_backups`' glob cannot name it, so the prose is
#: graded against the constant the prune actually uses: rename `BACKUP_PREFIX` to cover
#: `shadow.corpus.` and this node goes red with it.
def _corpus_constants():
    from app import djev_shadow
    return djev_shadow.CORPUS_NAME, djev_shadow.BACKUP_PREFIX


def test_section_7_3_states_the_reopen_count_as_a_corpus_count_with_its_window_dated():
    """§7.3 has to say WHICH file the reopen count comes from, and over what window.

    The reopen condition is `--floors` reporting `n` past 84. Before #5330 that number
    came from `shadow.jsonl`, which the recorder renames aside at its byte cap and refills
    with one row per seam — so `n` moved DOWN at a rotation and a rise could never be
    attributed to a rollback window, and worse, the same command printed n=48 (min 0.8572)
    or n=84 (min 0.7546, p05 0.8548) depending on which file it was pointed at, with
    nothing in the payload naming the file. A count with no file against it cannot be
    dated, and an undatable count cannot be a reopen condition.

    So the paragraph that carries the corpus name is required to carry the whole reading
    together: the count (84), the basis (`on the corpus`), the probe date, and the two
    rollback dates the 84 rows came from. Split across four paragraphs in three sections
    they would stop entailing anything, which is how §7.3 lost the provenance of its own
    figure the first time.
    """
    text = _doc_text()
    corpus_name, backup_prefix = _corpus_constants()
    heading = re.search(r"^### 7\.3 .*$", text, re.M)
    assert heading, "there is no §7.3 heading to scope to"
    body = _section(text, heading.group(0))
    flat = _flat(body)
    assert FLOOR_REOPEN in flat, "§7.3 has lost the reopen phrase itself"

    paras = [p for p in body.split("\n\n") if corpus_name in p]
    assert paras, (
        f"§7.3 never names the corpus file {corpus_name!r}, so the reopen condition is "
        "still a bare `n` past 84 with no file behind it — and the log it was counted on "
        "shrinks at every rotation, which is #5330")
    para = _flat("\n\n".join(paras))
    assert "on the corpus" in para, (
        f"the §7.3 paragraph naming {corpus_name!r} does not say the reopen count is read "
        "ON the corpus, which is the whole difference between a rising number and a "
        "number that only ever fell")
    assert re.search(r"past \*{0,2}84", para), (
        f"the reopen threshold in the corpus paragraph is no longer 84, so the figure "
        f"{FLOOR_PROBE} froze is not the one the sentence re-opens against")
    assert FLOOR_PROBE in para, (
        "the corpus paragraph dropped the probe date: a count needs the date it was read, "
        "since the corpus is now a window that grows")
    assert FLOOR_ANSWERS in para and FLOOR_REQUESTS in para, (
        "the corpus paragraph lost 84 or 9, the answers and requests of the frozen basis")
    for d in FLOOR_WINDOWS:
        assert d in para, (
            f"the corpus paragraph no longer names {d}, one of the two rollback windows "
            "the 84 answers came from; §7.3's own sentence calls a corpus without a dated "
            "window a fabrication")
    assert corpus_name.startswith("shadow.") and not corpus_name.startswith(
        backup_prefix), (
        f"the corpus name {corpus_name!r} is inside the prune prefix {backup_prefix!r}; "
        "the doc claims the prune cannot reach it, and the code would have to agree")


def test_the_max_log_mb_anchor_is_still_below_the_review_log():
    """The `max_log_mb` passage `_cap_passage` slices on has not moved.

    `_cap_passage` takes `[first index of 'max_log_mb'] - 400 : +2000`, so the FIRST
    occurrence anywhere in the document is the guard's anchor: the key name arriving in
    §6.1 or §10 would silently re-point the whole bound passage at a different paragraph,
    and the guard would grade that one and call it green. The first occurrence therefore
    has to stay where the 2026-12-20 review pass put it — inside the Review log, after its
    heading — which is a position check and not just "the guard is green today".

    The second assert runs the real guard over the current text rather than trusting this
    one: a position that moved into ANOTHER wrong passage would satisfy the index test and
    still be ungraded, and #4951's lesson is that an anchor check and the anchor's own
    check are two different instruments.
    """
    text = _doc_text()
    assert "## Review log" in text, "the Review log heading is gone; nothing anchors here"
    at = text.index("max_log_mb")
    assert at > text.index("## Review log"), (
        "`max_log_mb` now appears before the Review log heading, so the passage "
        "`_cap_passage` slices has moved off the sentences #4410's bound is described by")
    assert _cap_passage_problems(text, enforced=True, prefix="shadow.jsonl.bak-",
                                 max_backups=2) == [], (
        "the anchor test above is green but the passage it now slices no longer describes "
        "the recorder: the guard is grading a different paragraph")
