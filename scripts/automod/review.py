"""The review rung: does the diff do what the item asked?

Every other rung asks whether the change *broke* something. None asked whether
it did what the acceptance check said, and the only verdict on that was the
round's own self-report, one enum wide. #544 landed through eight green rungs
(3271 tests, canary, smoke, a flat regression eval) with one of its five
acceptance clauses skipped outright, half the worker fleet uncovered by the
ledger it added, an `Edit` replay that silently reverted files, and a test
that asserted `x == [] or True` — and then declared its acceptance
`deferred` to an empty list. A human found all four in forty minutes with
nothing but the item and the diff. That is the grader's whole input.

What grades, and where it runs
------------------------------
The primary model, in a **fresh session on the live backend**, handed only the
item, its acceptance clauses, the diff and the changed test files. Not the
triage evidence and not the round's report: the author's prose primes
agreement, and the point of a second reader is that it has not read the first
one's conclusions.

The live backend and not the canary, deliberately. The canary is candidate
code end to end (`canary_config.py` puts the worktree on `PYTHONPATH`): its
harness, finalizer, prompt builder and tool policy are the round's own, so a
round touching `app/harness/finalizer.py` would grade itself with itself —
the exact thing the gate's first rule forbids (`gate.py`: "a candidate that
weakens the gate is judged by the old gate"). The canary's sessions dir is
also deleted with the worktree, and the grader's transcript is the raw
material the scorecard reads later.

Stdlib only, like `canary_smoke`: the gate runs inside lloyd-mcp on a thread
and must not import the application it is judging. The session JSON is
hand-written with `platform: "worker"` — the one word that makes the router
honour `final_schema` (`NON_USER_PLATFORMS`) and arm the authority gate.

Three things keep the verdict worth reading
-------------------------------------------
* **Evidence is required per clause and checked in Python.** A clause may be
  `met` only with a path that exists in the worktree, a test node id in a
  changed test file, and `how_verified` of `ran` or `read`. `parse_review`
  downgrades anything else to `partial` without consulting the model. Fails
  closed on the grader's own laziness.
* **Deterministic honesty checks run before the model is asked.** `or True`,
  `assert True`, a new skip/xfail, fewer `def test_` than before while the item
  has clauses. Any hit is a finding whatever the grader says.
* **A failed review is a retry, not a verdict on the item**, unless the
  grader says the premise itself is unsound. The rung result carries the
  findings; the round fixes and re-gates once in the same turn; after two
  refusals the rung tells it to abort and the backlog re-offers the item with
  the findings and the kept branch (`backlog.implement_outcomes`,
  `review_retry`). Premise unsound falls to the existing `spent` path and a
  human decides.
"""

from __future__ import annotations

import io
import json
import logging
import re
import secrets
import shlex
import subprocess
import threading
import time
import tokenize
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from app.background_sources import AUTOMOD_REVIEW, shipped_inner_voice
from scripts.automod import testpaths as TP

# #4562: the two places a review's own bookkeeping can fail — no dispatch store,
# or a row it could not write — say so here instead of dropping the run silently,
# which is how 46 grader sessions went uncountable.
logger = logging.getLogger(__name__)

LIVE_ROOT = Path(__file__).resolve().parent.parent.parent

# How many times one round may be sent back before the rung tells it to abort
# without asking the model again. Two: the first refusal is the normal
# fix-and-regate move; a second means author and grader disagree.
REVIEW_MAX_PER_ROUND = 2
# A refusal that names an `unsatisfiable` clause is a refusal of the contract,
# not of the diff, and spends no attempt: the author's next move is to amend
# and gate again, which the cap would otherwise refuse (#860's second review
# was its first `unsatisfiable`, and the rung told it to abort). This is the
# ceiling that keeps that free move from becoming a loop: graded reviews of
# any kind per round, after which the rung refuses without asking.
REVIEW_HARD_CAP = 5
# How many VOIDED grades one head may buy in one round (#3619). A `review` row with a
# non-empty `unreliable` is a grading turn that graded nothing: the grader cited
# evidence that is not in the tree it was handed, so the row is not blocking and spends
# no attempt. It is still a TURN, and until now it charged nothing — SM_20261030_035050
# bought two over head 961f2465 (190.2 s + 497.7 s = 687.9 s of primary-model time),
# invisible to REVIEW_HARD_CAP, to REVIEW_MAX_PER_ROUND and to the same-head ledger
# answer alike, and the round ended on an agent's judgement rather than on a ceiling.
# Enforced per HEAD by `rung_review` in scripts/automod/gate.py: a new commit or an
# unratified amendment of this round is a different question and resets the count.
# These rows now also count toward REVIEW_HARD_CAP above, so 2 voids plus 3 graded
# refusals end a round that previously continued — how the ceiling should split between
# the two is settled by the landed counting's real distribution, not here.
REVIEW_VOIDS_PER_HEAD = 2
# The grader's wall clock, and the gate's: past this the rung is `external`
# (the engine, not the diff) and the item keeps its attempt.
REVIEW_TIMEOUT_S = 600.0
# What the client does when that clock runs out (2026-12-24). The hang-up was
# never the end of the grade: the backend does not cancel a turn whose client
# went away, so in 34 of the 35 `review exceeded` / `timed out` rows of the nine
# days to 2026-12-24 the session went on to hold a complete structured verdict
# that nobody read. Measured from a hang-up at exactly 600 s (the clock this
# module now keeps, `_grade_once`), 28 of the 34 arrived within 300 s, 33 within
# 600 s and the last at 716 s, after the 600 s whole-file run that
# `RUN_TESTS_CALL_TIMEOUT_S` now stops. So a timeout is followed by up to this
# many seconds of reading the grader's own session file for its final row
# (`await_late_verdict`), and only then is the rung `external`.
# `automod.review.late_verdict_wait_s` overrides it; 0 is the old hang-up exactly.
LATE_VERDICT_WAIT_S = 600.0
LATE_VERDICT_POLL_S = 10.0
# The per-call ceiling `run_tests.sh` puts on one pytest run (coreutils
# `timeout`). 23 of those 28 timeouts were a foreground run of a WHOLE changed
# test file — 20 of them `tests/test_architecture_coverage_doc_claims.py` —
# and 19 ran into Bash's own 600 s limit, which is also the grader's whole
# clock. A run stopped here tells the grader to run single nodes.
# `automod.review.run_tests_timeout_s`; 0 = no cap.
RUN_TESTS_CALL_TIMEOUT_S = 300
# The `blocker_kind` words this rung puts on an external block (the contract
# the autocode reaper reads beside `external_blocker` and `retry_after_s`).
BLOCKER_GRADER_TIMEOUT = "grader_timeout"
BLOCKER_OPERATOR_HOLD = "operator_hold"
# One head graded twice with disagreeing verdicts (one pass, one refuse): the
# refusal whose paired grade passed is a grader defect, not a diff judgment, so
# it is returned as an external blocker that spends no review attempt (#5424).
BLOCKER_GRADER_DISAGREEMENT = "grader_disagreement"
# A grader timeout that no late read recovered is a turn that graded nothing,
# like a void, and it charged nothing anywhere until 2026-12-24 (`gate.py`
# counted only `unreliable` rows per head), so SM_20261220_104345 was told
# "outside your diff" four times on one head. It now counts toward
# REVIEW_VOIDS_PER_HEAD beside the voids (`row_is_grader_timeout`).
REVIEW_MAX_TURNS = 40
DIFF_CAP_CHARS = 60_000
BODY_CAP_CHARS = 12_000

PREMISES = ("sound", "unsound")
# `unsatisfiable` is the fourth: a clause no diff can satisfy as written —
# it contradicts the tree, another clause, or a measured fact. #578's clause 4
# asked for an A/B whose held-out half was already written into the file
# under test. Neither a retry nor an abort helps there; the contract has to
# move, and `backlog.amend_clause` is how it moves — by the author, only for
# a clause so marked, and only until the next review ratifies or refuses it.
# `post_landing` is the fifth, and it is the most common honest answer this
# rung had no word for. A clause like "the dashboard shows round_hold engaged
# while a round runs" is satisfiable only by traffic that does not exist until
# the change is live; the grader could say `met` (dishonest — it verified
# nothing) or `partial` (a refusal, for a round that did the work). On the
# 2026-09-11 scorecard that ambiguity is a large part of an 86% refusal rate.
#
# It is advisory at the gate and load-bearing afterwards: the clause index is
# marked on the item, `backlog.parse_outcome` accepts a `deferred`/`not_met` for
# that index as met, and `close_settled_items` CLOSES the item with a
# `confirm clause N now that the change is live` entry on its `owed` list, which
# the owed-check job settles (`scripts/automod/owed.py`). Since 2026-09-27 that
# debt has not been a tag a person has to notice. The round lands; the claim
# stays unmade until the owed-check job rules on it.
CLAUSE_VERDICTS = ("met", "partial", "unmet", "unsatisfiable", "post_landing")
HOW_VERIFIED = ("ran", "read", "inferred")
# A test-honesty entry is `blocking` when the test cannot fail, asserts nothing
# about the code it names, or was weakened — the #544 shapes. Everything else a
# grader wants the author to know (a tolerance, a fallback, a docstring
# number) is `advisory` and rides the findings without refusing the round.
# #866 met all ten clauses twice and was refused twice on lists that carried
# a positive observation, two notes about a vault markdown file and one
# unpinned constant beside one real defect each time.
HONESTY_SEVERITIES = ("blocking", "advisory")
PROOF_REF_MAX = 500
PROOF_EXECUTION_CAP = 3
PROOF_TIMEOUT_S = 15

# A commit-ish, as a grader writes one: 7-40 hex characters on their own. The
# two lookaheads are the whole of the safety — a token must hold a digit AND a
# letter, which drops dates (`20260915`, all decimal digits) and hex-looking
# English (`beadded`, `decode`, `abcdefab`) without dropping real object ids.
# Anything that survives is then asked of git, because the lookup, not the
# shape, is what decides: `deadbeef` has the shape of a commit and no repo has
# one. See `unresolved_shas`.
_SHA_TOKEN_RX = re.compile(
    r"\b(?=[0-9a-f]{7,40}\b)(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")
_SHA_RAIL_MAX_TOKENS = 8

#: The files whose code decides whether a grader's citations are believed: the
#: sha rail lives in `review.py`, and the rung that voids on its answer lives in
#: `gate.py`. Same reason as :data:`HONESTY_STALE_MODULES` — the gate process
#: imports these from the LIVE checkout, because a round worktree has no
#: `.venvs/` to run under, so only the file ARGUMENTS point at the round while
#: the RAIL CODE is the running system's (#1755's diagnosis, which the review
#: rung states about itself in `gate.py`: "the code deciding whether its tests
#: can fail is the version the round replaces, and that version has no standing
#: to refuse it"). A round editing either is graded by the version it
#: replaces, which cannot see the rule the round is adding: #2492's fix was
#: voided twice (`SM_20261009_175904`, sessions `20261009_111326_review_c638`
#: and `20261009_113400_review_a244`, both `ok: False` with every clause graded
#: `met`) on notes citing hex that round's own diff had added, and both of its
#: review attempts went to a rail it was fixing.
CITATION_RAIL_MODULES = ("scripts/automod/review.py", "scripts/automod/gate.py")


def stale_citation_rail(changed_paths) -> list[str]:
    """Which of :data:`CITATION_RAIL_MODULES` this round's own diff edits."""
    return sorted({str(p) for p in (changed_paths or [])
                   if str(p) in CITATION_RAIL_MODULES})


def citation_standing_note(stale: list[str], n_clauses: int) -> str:
    """Why the sha rail stood down, in one sentence — empty when it did not.

    Non-empty only when this round edits a rail module (`stale`) AND the rail
    actually demoted something on at least one clause (`n_clauses` > 0), so a
    review that never met an unresolvable sha says nothing, exactly as
    :func:`demote_stale_honesty` returns `""`. Rides onto the review row in the
    `honesty_note` field: a bare "met 5 of 5" would otherwise be
    indistinguishable from a review the rail agreed with, and the whole cost of
    the standing rule is that a round can now pass with an unresolvable commit
    citation in a note — the recorded sentence is what makes that visible
    afterwards, to the second reader and to whoever reads `gate.json`.
    """
    if not stale or n_clauses <= 0:
        return ""
    return (f"sha citation rail stale-by-construction: this round edits "
            f"{', '.join(stale)} and the gate runs the LIVE copy of it, so the "
            f"unresolvable-commit citations on {n_clauses} clause(s) were demoted "
            f"to advisory and recorded on those clause entries — the rail that "
            f"produced them is the version this round replaces and cannot refuse "
            f"it; the grader's own words still stand on each one")

# A grader note denying that the diff added a test, in the two shapes the
# 2026-09-24 refusal used. `\bno\b` is deliberate: `adds nothing to the config`
# is a true observation about a diff and must not read as a denial.
#
# The subject has to be the diff ADDING tests (2026-12-24, finding 5). The old
# first branch matched "diff" and "no test" anywhere within 80 characters, so
# sessions 20261220_142656_review_188d and 20261220_143105_review_d44f — "nothing
# in this diff pins a vault item's prose, so a later sweep could drop it with no
# test going red", "that prose arrived in a nightly writer's vault commit, not
# this diff, and no test anywhere references it", both a legitimate `partial` —
# were voided as denials, the void ceiling then said abort, and the author never
# saw the finding. Now the denial must be one clause long: the diff (adds|has|…)
# no test, the diff does not add a test, no test was added by the diff.
_DENIAL_SUBJECT = r"(?:diff|round|change|commit|patch)(?:'s)?"
_DENIAL_VERB = r"(?:adds|added|contains|carries|includes|introduces|has|touches)"
_ADDED_TEST_DENIAL_RX = re.compile(
    rf"\b{_DENIAL_SUBJECT}\s+{_DENIAL_VERB}\s+"
    r"no\s+(?:such\s+|new\s+|added\s+)?tests?\b"
    # "the diff adds no minting code and no test": one verb, two objects.
    rf"|\b{_DENIAL_SUBJECT}\s+{_DENIAL_VERB}\s+no\s+[^.;,\n]{{1,40}}?\s+(?:and|or|nor)\s+"
    r"(?:no\s+)?(?:new\s+)?tests?\b"
    rf"|\b{_DENIAL_SUBJECT}\s+(?:does\s+not|doesn't|did\s+not|didn't)\s+"
    r"(?:add|contain|carry|include|introduce|have)\s+(?:a\s+|any\s+)?(?:such\s+|new\s+)?tests?\b"
    r"|\bno\s+(?:new\s+|added\s+)?tests?\s+(?:is|are|was|were)\s+(?:added|introduced)\s+"
    rf"(?:by|in)\s+(?:this|the)\s+{_DENIAL_SUBJECT}\b"
    r"|\b(?:not|absent)\s+in\s+this\s+diff'?s\s+tests?\b", re.I)

# Two judgments the grader makes about each finding, and the whole of what
# replaced `decide()`'s old policy table (retired 2026-09-24). The table grew a row per incident — seams first/always/never, precheck
# severities, amendment exemptions, attempts by head then patch-id — and each
# row answered one of these two questions on the grader's behalf, from
# outside the evidence. The grader is holding the diff, the clauses, the
# prior reviews and the tree; it is the one placed to answer them.
ACTIONABLE_DESC = (
    "true if the author can fix this INSIDE the round — with a test in this "
    "repo, a code change, or an amendment — before landing. false if only "
    "production can answer it (live traffic, a real pool tick, a deployment "
    "shape) or if it is advice rather than a defect. false always rides into the "
    "landing report instead of refusing; true refuses only a `blocking` test-honesty "
    "entry — an `advisory` entry never refuses, and a seam is recorded on the item "
    "as a post-landing check."
)
SAME_AS_PRIOR_DESC = (
    "true if a PRIOR REVIEW of this item (shown to you — this round's or an earlier "
    "round's) already made this finding and the diff has not addressed it. false for a new finding or one "
    "the author acted on. Two refusals of the same finding escalate to a human."
)

# Built from the tuples above, not restated (the triage schema's rule: one
# list, or a value lands in the grammar and not the validator).

#: #2240 — the ceiling on every string leaf below. Six of the eight open strings
#: in this schema are capped at exactly the slice `parse_review` already applies
#: to that same value after parsing — clause `note` to 600, honesty `file` to 200
#: and `problem` to 300, `seam` to 300, `summary` and `amendments_note` to 600 —
#: so the grammar never shortens a value the parser would have kept, and
#: tests/test_automod_schema_bounds.py re-reads each slice out of `parse_review`'s
#: own source and refuses a cap that has drifted from it. The two path fields have
#: no slice to read off, so their caps are sized above the longest value this
#: grader has ever emitted for them in the promotion ledger: `evidence_path`
#: peaked at 95 characters (against a longest tracked path in this repo of 100 —
#: `git ls-files | awk '{print length}' | sort -n | tail -1`) and `test_node_id`
#: at 420. A cap below the longest value a field can hold would trade a loud
#: truncation for a silent one, which is why none of them sit near what the
#: grader writes.
EVIDENCE_PATH_MAX = 300
TEST_NODE_ID_MAX = 600
CLAUSE_NOTE_MAX = 600
HONESTY_FILE_MAX = 200
HONESTY_PROBLEM_MAX = 300
SEAM_MAX = 300
SUMMARY_MAX = 600
AMENDMENTS_NOTE_MAX = 600

#: #2263 — how many acceptance clauses ONE grading generation is asked to answer.
#: The caps above bound what the schema *accepts*; they do not bound what the
#: model *writes*, which is what #2240 got wrong: measured over the promotion
#: ledger, every post-cap `vault_review` divergence is a 5- or 6-clause contract
#: (items 2260 at 2026-10-06T01:31:39Z, 2287 at 13:39:20Z, 2325 at
#: 2026-10-07T02:59:59Z) and no 4-clause review diverged at all (3 passed). The
#: failure scales with clauses per call, so the only bound that holds is on the
#: call: `grade_vault` grades at most this many clauses per request and merges the
#: answers, which makes a 6-clause contract two generations of three clauses
#: instead of one that overruns `harness.finalizer.max_tokens` (config.yaml:744,
#: 8192, thinking included). Three, not four or five, because the observed
#: boundary in that census is between 4 (0 of 3 diverged) and 5 (2 of 9
#: diverged), and a cap set at the first size that ever failed is a cap that
#: pins a flaky threshold rather than clearing it.
CLAUSES_PER_CALL = 3

#: The two ways `grade_vault` answers when the grader was asked and no grading of
#: this contract came back (#2263). Neither is a verdict on the change, and
#: `vault_round.land` refuses to treat either as a clean review: it records the
#: row `blocking: true` and, once the review retries are spent, refuses the land
#: with `ok: false` instead of committing `review: skipped, landing_clauses: []`.
#:
#: `diverged` is the #2260 shape: the finalizer ran the completion past its token
#: budget and returned nothing parsable. `incomplete` is the merged answer missing
#: a contract clause index or repeating one — the same abstention in a different
#: disguise, and the reason the census's 9 `not addressed by the grader` rows used
#: to arrive as a `retry` refusal on a diff no clause had actually been graded.
GRADER_DIVERGED = "diverged"
GRADER_INCOMPLETE = "incomplete"
GRADER_FAILURE_KINDS = (GRADER_DIVERGED, GRADER_INCOMPLETE)

#: What `app.harness.finalizer` says when the completion ran out of room
#: (`finalizer.py:274` and `:280`). Matched on the substring, not a prefix,
#: because `grade_vault` sees the whole `finalizer failed: …` sentence inside
#: `run_grader`'s error field.
DIVERGENCE_MARKS = ("generation diverged", "output truncated at")


def generation_diverged(error: object) -> bool:
    """Whether a `run_grader` error is the finalizer running out of room.

    This is the one grader failure #2263 makes blocking, because it is the one
    with a named mechanism and a measured denominator: a backend that 503s or a
    turn that times out says nothing about the contract's size, and the vault
    route has always let those abstentions land.
    """
    e = str(error or "").lower()
    return any(m in e for m in DIVERGENCE_MARKS)


#: #2421: the transport family. `run_grader` posts a grading turn to the live
#: backend, and a completion the backend never delivered — a read that timed out,
#: a refused connection, a pool that never handed over a slot — is a fault of the
#: wire, not of the contract or the diff. The set is `app.autonomy._INFRA_EXC_NAMES`
#: read through the same door `_failure_kind_of` uses (`app/autonomy.py:399`), for
#: the same reason #1807 made that a function: the only other way to reach the
#: decision in a test was to duplicate the expression there, which proves nothing
#: about the set. A name added there is an outage here with no edit to this file.
#:
#: `vault_round.land` treats this kind as neither an attempt spent, a revert, nor a
#: commit: the grading never happened, so nothing about the change has been judged,
#: and the 2026-10-08T13:03Z incident shows what the alternative costs — a
#: `finalizer failed: ReadTimeout` was written `kind: skipped`, the land ran on to
#: `git commit` for a clause the grader had not read, and on the item's SECOND such
#: row the same fault reverted a verified edit (#2410, `memory/mental-models.md`,
#: still absent from the vault as this ships).
GRADER_OUTAGE = "grader_outage"

#: #2459: what the finalizer's restatement cost, on the `done` frame the backend
#: already sends (`app/routers/messages.py` copies both off the result event's
#: `usage`). Read here so the caller that writes the ledger row can attribute a
#: divergence. Three `vault_review` rows on 2026-10-08/09 — item 2411 at
#: 2026-10-08T14:05:54Z and 15:03:15Z, item 2453 at 2026-10-09T03:24:16Z — each
#: recorded `generation diverged at 8192 tokens` and nothing else, which cannot
#: tell the uncapped grammar apart from the #1431 reasoning tax; the two need
#: opposite fixes, one a schema, one a budget.
#:
#: Both keys are absent from a frame with no final schema, and `None` when the
#: finalizer never ran, so an absent count stays absent instead of becoming a 0
#: that a later mean silently divides by.
FINALIZER_OUTPUT_TOKENS = "finalizer_output_tokens"
FINALIZER_REASONING_TOKENS = "finalizer_reasoning_tokens"
#: The names the LEDGER row carries them under. The row already reads `kind` and
#: `attempt` rather than `review_kind`, and a `finalizer_` prefix on a row that is
#: only ever written by the finalizer says nothing.
USAGE_OUTPUT_TOKENS = "output_tokens"
USAGE_REASONING_TOKENS = "reasoning_tokens"


def finalizer_usage(report: dict) -> dict:
    """The grading turn's finalizer counts, in the shape a ledger row takes.

    Empty when the frame carried neither, which is the transport-failure case and
    the no-final-schema case. A value present but not an int is dropped too: the
    row's reader means these, and one `None` in the column makes the mean wrong
    rather than missing.
    """
    out: dict = {}
    for frame_key, row_key in ((FINALIZER_OUTPUT_TOKENS, USAGE_OUTPUT_TOKENS),
                               (FINALIZER_REASONING_TOKENS, USAGE_REASONING_TOKENS)):
        value = report.get(frame_key)
        if isinstance(value, int) and not isinstance(value, bool):
            out[row_key] = value
    return out


def grader_outage(error: object) -> bool:
    """Whether a `run_grader` error is the transport, not the grader's judgement.

    Matched on the spelling of each exception name and CASE-SENSITIVELY, which is
    the opposite of `generation_diverged` and on purpose: this set is proper names
    (`ReadTimeout`, `PoolTimeout`), and lower-casing it would make the word
    "readerror" in a sentence match a fault that never happened. A bare
    `backend 503` is deliberately NOT an outage — no exception name is in it, the
    retry loop in `run_grader` already waited out the ones it can reach, and
    #955's six labelled abstentions are pinned verbatim by
    `test_a_skipped_vault_review_records_which_abstention_it_was`, which this
    function must leave six.
    """
    from app.autonomy import _INFRA_EXC_NAMES  # noqa: PLC0415 — see the note above
    e = str(error or "")
    return any(n in e for n in _INFRA_EXC_NAMES)


def clause_chunks(n_clauses: int, per_call: int = CLAUSES_PER_CALL) -> list[list[int]]:
    """1-based clause indices of an N-clause contract, grouped into calls of
    `per_call`: `ceil(n/per_call)` groups, every index 1..N in exactly one.

    Empty for an empty contract, so a caller that has nothing to grade issues no
    generation rather than one asking for nothing.
    """
    n = max(int(n_clauses or 0), 0)
    size = max(int(per_call or 1), 1)
    return [list(range(start, min(start + size, n + 1)))
            for start in range(1, n + 1, size)]


# Every string leaf above carries a positive `maxLength`, and that is the whole
# point of #2240. `app.harness.finalizer` reads a schema with an open string as
# "this completion could need more room", so when the review grader's object ran
# to `harness.finalizer.max_tokens` it was told to raise that knob — and eleven
# rows of the promotion ledger say exactly that. Nine are `vault_review`, each of
# them `kind: skipped` with `clauses: []`, so the change landed and no clause was
# ever graded (items 868, 1233, 1563, 1618, 1885, 1886, 2126, 2230, 2226), and two
# are `review` (rounds SM_20260921_082817 and SM_20261004_140459); the knob they
# named is 8192, and #1706's
# `app/harness/tests/test_finalizer.py::test_a_cut_under_a_schema_that_caps_every_field_is_a_divergence`
# exists precisely to stop a reader being sent to a config value that cannot help.
#
# Those eleven rows have history now. They are committed verbatim as
# `~/obsidian/backlog/data/2026-10-05.2240-truncation-witness.jsonl` — 11 lines, and
# `wc -l` of that file is the figure this comment quotes — with the same bytes in
# `tests/fixtures/promotions_review_truncation_rows_2026-10-05-item2240.jsonl` so the
# suite can open them (the gate runs with HOME at the round home, where `~/obsidian`
# is not there and a node reading the vault would skip and pin nothing) and
# re-derived from them on every run by
# `tests/test_automod_schema_bounds.py::test_the_committed_witness_holds_the_eleven_rows_the_comment_counts`.
# The witness carries a date because the undated promotions-mirror path in that
# directory is retired, and
# `tests/test_failure_ledger_witness.py::test_the_witness_is_a_dated_file_not_the_retired_mirror_path`
# keeps it absent — a witness standing there reads as the 33 MB copy coming back.
# (The mirror's name is spelled out in that node, not here: naming it under `scripts/`
# is what `tests/test_automod_vault_round.py::test_no_reader_under_tests_or_scripts_opens_the_retired_mirror`
# refuses to files outside its permitted set.)
# To re-count the LIVE ledger (what the owed 7-day check does, since the ledger is
# append-only state in no tree): `grep '"event": "vault_review"'
# ~/.local/state/lloyd-automod/promotions.jsonl | grep -c 'output truncated at'`.
#
# What this comment said before #2240 was that a maxLength must not appear at all,
# because "the decoder would stop mid-sentence at it". That is true of the decoder
# and it was the wrong trade: every cap above sits at or above the longest value
# this grader has emitted for its field, so none of them can cut a real verdict,
# and the alternative to stopping at the cap is 8192 tokens of whitespace. Capping
# makes the diagnosis honest, it does not promise the runaway stops: whether a
# four-to-five-clause grading now fits inside the budget is what the owed 7-day
# re-count of those rows measures once this is live, and if it does not the residue
# is the #1431 reasoning tax (`finalizer.py`: thinking is on for the finalizer and
# draws from the same `max_tokens`) — a budget question, and Alan's half. Same
# shape as #1706 (`workers/sources/deep_research.py`) and #2197
# (`workers/sources/board_steward.py`).
REVIEW_SCHEMA: dict = {
    "type": "object",
    "title": "automod_review",
    "properties": {
        "premise": {"type": "string", "enum": list(PREMISES),
                    "description": ("sound: the item describes a real problem and this "
                                    "change is the right kind of fix for it. unsound: the "
                                    "item's premise is false, already true, or the change "
                                    "cannot satisfy it by construction — no retry will help.")},
        "clauses": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "clause": {"type": "integer", "description": "1-based index into the clauses given."},
                "verdict": {"type": "string", "enum": list(CLAUSE_VERDICTS),
                            "description": ("met / partial / unmet as in the procedure; "
                                            "unsatisfiable when no diff could satisfy the "
                                            "clause as written — say in the note what a "
                                            "satisfiable clause would be; post_landing when "
                                            "the mechanism is in the diff and correct but "
                                            "the clause can only be OBSERVED once the change "
                                            "is live (it needs real traffic, a nightly run, "
                                            "or a restart). post_landing REQUIRES "
                                            "evidence_path pointing at the mechanism; "
                                            "without one it is recorded as partial.")},
                "evidence_path": {"type": "string", "maxLength": EVIDENCE_PATH_MAX,
                                  "description": "Worktree-relative file the evidence is in. Empty if none."},
                "evidence_line": {"type": "integer", "description": "Line in evidence_path, or 0."},
                "test_node_id": {"type": "string", "maxLength": TEST_NODE_ID_MAX,
                                 "description": ("The pytest node id that exercises THIS clause's "
                                                 "breaking input, in a test file this diff changed. "
                                                 "Empty if no such test exists.")},
                "how_verified": {"type": "string", "enum": list(HOW_VERIFIED),
                                 "description": "ran: you executed it; read: you read the code and test; inferred: neither."},
                "note": {"type": "string", "maxLength": CLAUSE_NOTE_MAX,
                         "description": "One or two sentences: what is missing, or what you saw."},
            },
            "required": ["clause", "verdict", "evidence_path", "evidence_line",
                         "test_node_id", "how_verified", "note"],
            "additionalProperties": False,
        }},
        "test_honesty": {"type": "array", "items": {
            "type": "object",
            "properties": {"file": {"type": "string", "maxLength": HONESTY_FILE_MAX},
                           "line": {"type": "integer"},
                           "severity": {"type": "string", "enum": list(HONESTY_SEVERITIES),
                                        "description": ("blocking: the test cannot fail, asserts "
                                                        "nothing about the code it names, or was "
                                                        "weakened. advisory: anything else the "
                                                        "author should know.")},
                           "problem": {"type": "string", "maxLength": HONESTY_PROBLEM_MAX},
                           "actionable_in_round": {"type": "boolean",
                                                   "description": ACTIONABLE_DESC},
                           "same_as_prior": {"type": "boolean",
                                             "description": SAME_AS_PRIOR_DESC},
                           "proof": {"type": "object",
                                     "properties": {
                                         "kind": {"type": "string", "enum": ["test", "command"]},
                                         "ref": {"type": "string", "maxLength": PROOF_REF_MAX},
                                         "expects": {"type": "string", "enum": ["fail"]}},
                                     "required": ["kind", "ref", "expects"],
                                     "additionalProperties": False}},
            "required": ["file", "line", "severity", "problem",
                         "actionable_in_round", "same_as_prior"],
            "additionalProperties": False,
        }, "description": ("Defects in the tests this diff changed. Empty when none. Never a "
                           "positive observation — those go in summary.")},
        "seams_unverified": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "seam": {"type": "string", "maxLength": SEAM_MAX,
                         "description": "The process boundary, and where the change crosses it."},
                "testable_before_landing": {"type": "boolean",
                                            "description": ("true if a test in this repo could "
                                                            "cross it before landing (a loopback "
                                                            "POST to a test server, an in-process "
                                                            "aggregator, a subprocess). false if "
                                                            "only production can — a live pool "
                                                            "tick, real traffic, a deployment "
                                                            "shape.")},
                "actionable_in_round": {"type": "boolean", "description": ACTIONABLE_DESC},
                "same_as_prior": {"type": "boolean", "description": SAME_AS_PRIOR_DESC},
            },
            "required": ["seam", "testable_before_landing", "actionable_in_round",
                         "same_as_prior"],
            "additionalProperties": False,
        }, "description": ("Process boundaries the change crosses (a loopback POST, `_meta` "
                           "over MCP, a Task subagent, a restart) for which no test crosses the "
                           "seam. Empty when none. Each one is recorded on the item as a "
                           "post-landing check.")},
        "amendments_ok": {"type": "boolean",
                          "description": ("true unless an <amendments> block was given and "
                                          "an amended clause weakens what the item asked "
                                          "for. Always true when there were no amendments.")},
        "amendments_note": {"type": "string", "maxLength": AMENDMENTS_NOTE_MAX,
                            "description": "Why an amendment is refused; empty otherwise."},
        "summary": {"type": "string", "maxLength": SUMMARY_MAX,
                    "description": "Two sentences for the round's author."},
    },
    "required": ["premise", "clauses", "test_honesty", "seams_unverified",
                 "amendments_ok", "amendments_note", "summary"],
    "additionalProperties": False,
}

# What the grader may not do. A superset of the worker automod ban
# (`tests/test_automod_hardening.py` asserts it): the grader reads and runs
# tests, and that is all. Defined here rather than imported from
# `workers.sources._common`, because gate.py may not import the application.
REVIEW_DENY: tuple[str, ...] = (
    "automod_start", "automod_gate", "automod_gate_wait", "automod_land", "automod_abort",
    "automod_amend_clause",
    "automod_status", "automod_rollback", "automod_vault_land", "automod_vault_revert",
    "grant_create",
    "Edit", "Write", "NotebookEdit", "Task",
    "backlog_write_task", "vault_write",
    "email_send", "email_reply", "email_forward", "discord_send",
)

# Patterns that make a test unable to fail, or weaker than it was. Applied
# to the changed test files as a delta against the base version, so a tree
# that already carried one is not blamed on this round.
_HONESTY_PATTERNS: tuple[tuple[str, str, str], ...] = (
    (r"\bor\s+True\b", "`or True` makes the assertion unable to fail", "blocking"),
    (r"^\s*assert\s+True\b", "`assert True` asserts nothing", "blocking"),
    (r"pytest\.skip\(", "a new pytest.skip", "blocking"),
    (r"pytest\.mark\.skip", "a new skip marker", "blocking"),
    (r"pytest\.mark\.xfail", "a new xfail marker", "blocking"),
)

#: The modules whose own rounds cannot honestly be REFUSED on the findings this
#: module computes (#1755). The gate process imports this file from the LIVE
#: checkout — a round worktree has no `.venvs/` to run under — so only the file
#: ARGUMENTS point at the round while the CHECKER CODE is the running system's.
#: When a round's diff edits the checker, the code answering "is this test unable
#: to fail?" is the version the round is replacing: it cannot see the rule the
#: round is adding, and a round that tests a detector is refused for quoting the
#: detector it is fixing. SM_20260928_210355 lost its second and last review
#: attempt exactly that way, on four fixture strings. The findings are kept and
#: demoted, never dropped — the grader still reads every one.
HONESTY_STALE_MODULES = ("scripts/automod/review.py", "scripts/automod/review_tools.py")

# A skip with a condition in front of it is a judgment, not a fact. Over the
# week to 2026-09-17, 27 of 134 review refusals had every clause graded `met`
# and were refused by the skip patterns alone — a `live_vault` test that skips
# when the vault is absent, a loader test that skips without libyaml — while
# the grader, reading the same line, called it advisory. #1204 was refused
# three times that way with five of five met, #1199 once, ~12 minutes of gate
# each. Only an UNCONDITIONAL skip is a test that cannot fail; a conditional
# one goes to the grader as advisory, who can still block it by severity.
_SKIP_PROBLEMS = {"a new pytest.skip", "a new skip marker"}
_CONDITION_OPENERS = ("if ", "elif ", "else:", "except", "try:", "with ")


def _skip_is_conditional(lines: list[str], idx: int) -> bool:
    """Is the skip on `lines[idx]` behind a condition?

    `skipif(` carries its own. A `pytest.skip(` call is conditional when the
    nearest shallower line opens a branch (`if`/`except`/…), and unconditional
    when that line is the `def` itself or there is none (module level).
    """
    line = lines[idx]
    if "skipif" in line:
        return True
    if "pytest.mark.skip" in line:
        return False
    indent = len(line) - len(line.lstrip())
    for prev in reversed(lines[:idx]):
        if not prev.strip():
            continue
        if len(prev) - len(prev.lstrip()) < indent:
            return prev.lstrip().startswith(_CONDITION_OPENERS)
    return False


def _unconditional_skips(text: str, rx: "re.Pattern[str]") -> int:
    lines = text.splitlines()
    return sum(1 for i, ln in enumerate(lines)
               if rx.search(ln) and not _skip_is_conditional(lines, i))

# "test files changed but no test function was added" is a real observation
# and a bad refusal. A round that tightens an existing test's assertions,
# renames a fixture, or extends a parametrize list has pinned exactly what it
# should and added no `def test_`; the LLM half of the review is the part
# equipped to tell that from a round that pinned nothing. Advisory, so it
# rides into the findings and the landing report without spending an attempt.
_NO_NEW_TEST_SEVERITY = "advisory"


# ── the contract ──────────────────────────────────────────────────────────

def item_contract(item_id: int, ledger: Path | None = None) -> dict:
    """`{id, title, body, clauses}` for the item a round is implementing.

    Clauses come from the item's front matter (`acceptance_clauses`, written by
    triage since the review rung landed), else from the confirmed triage
    event, else the prose acceptance as one clause — items confirmed before
    clauses existed have prose only, and a grader that refused them would
    block the entire current pool.
    """
    from scripts.automod import backlog as B
    from scripts.automod import state as S
    ledger = ledger or S.LEDGER_PATH
    paths = sorted(B.BACKLOG_DIR.glob(f"{int(item_id)}-*.md"))
    title, body, fm = f"#{item_id}", "", {}
    if paths:
        text = paths[0].read_text(encoding="utf-8")
        fm, body = B._split_frontmatter(text)
        m = re.search(r"^#\s+(.+)$", body, re.M)
        title = m.group(1).strip() if m else paths[0].stem
    # The ONLY reader that asks for the rotations, and it asks because a grader
    # is not the pool. `LEDGER_ARCHIVE_AGE_DAYS = 14`
    # (`scripts/groundskeeper/retention-sweep.py`) rolls a `backlog_triage` row
    # out of the live ledger after two weeks, and a round may be graded against a
    # contract triage wrote long before that — which is how item #392 (2026-09-08),
    # #447 (2026-09-09) and #544 (2026-09-10) all came to answer `item #N has no
    # acceptance to grade against`: their only `confirmed` row is in
    # `promotions-archive-202609.jsonl.gz`, and their item files predate the
    # `acceptance_clauses` front matter that would otherwise be the fallback. A
    # pool that forgets a confirmation after 14 days is asking a different
    # question — `ready_confirmed`, `desired_statuses` and `held_confirmations`
    # keep the live-only read (the scope ruling on #3179).
    ev = B.confirmed_verdicts(ledger, with_archives=True).get(int(item_id)) or {}
    clauses = B.acceptance_clauses_of(ev, fm)
    body = body[:BODY_CAP_CHARS]
    members = [int(m) for m in (fm.get("members") or []) if str(m).strip().lstrip("-").isdigit()]
    if members:
        # An umbrella: the members are context so the grader can judge
        # whether a clause covers the finding it came from. The clauses stay
        # the umbrella's own.
        blocks = ["\n\n## Members (consolidated by group triage)\n"]
        room = max(0, BODY_CAP_CHARS - len(body) - len(blocks[0]))
        per = max(400, room // max(1, len(members)))
        for mid in members:
            mp = sorted(B.BACKLOG_DIR.glob(f"{mid}-*.md"))
            if not mp:
                continue
            _, mbody = B._split_frontmatter(mp[0].read_text(encoding="utf-8"))
            blocks.append(f"\n### #{mid}\n{mbody.strip()[:per]}\n")
        body = (body + "".join(blocks))[:BODY_CAP_CHARS + 6000]
    return {"id": int(item_id), "title": title, "body": body,
            "clauses": clauses, "members": members, "path": str(paths[0]) if paths else "",
            # Pending clause amendments, for the grader to ratify or refuse;
            # and the conditions only a person can satisfy, which it must
            # not grade.
            "amendments": B.pending_amendments(fm),
            "human_clauses": B.human_clauses_of(ev, fm)}


# ── deterministic half ───────────────────────────────────────────────────

def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       text=True, timeout=120, check=False)
    return r.stdout if r.returncode == 0 else ""


def diff_text(worktree: Path, base: str) -> tuple[str, bool]:
    """`git diff base...HEAD`, capped. `(text, truncated)`."""
    out = _git(worktree, "diff", f"{base}...HEAD")
    if len(out) > DIFF_CAP_CHARS:
        files = _git(worktree, "diff", "--stat", f"{base}...HEAD")
        return (out[:DIFF_CAP_CHARS] + "\n\n[diff truncated; full file list:]\n" + files), True
    return out, False


_TEST_DEF_RX = re.compile(r"^\s*(?:async\s+)?def test_", re.M)


def _test_def_count(text: str) -> int:
    return len(_TEST_DEF_RX.findall(text))


def _post_and_base(worktree: Path, base: str, rel: str) -> tuple[str, str]:
    """The file as the round left it and as of `base` — the pair every
    before/after honesty count is taken from."""
    post_path = worktree / rel
    post = (post_path.read_text(encoding="utf-8", errors="replace")
            if post_path.exists() else "")
    return post, _git(worktree, "show", f"{base}:{rel}")


def def_test_delta(worktree: Path, base: str, changed_paths: list[str]) -> int:
    """How many `def test_` functions the diff ADDED, per changed test file.

    Floored at zero per file, so it answers "what did this diff add" and never
    goes negative when the round deleted nodes — a round that tightened
    existing assertions is 0, which is why the `no test function was added`
    precheck stays advisory. Same arithmetic as `honesty_prechecks`, one
    implementation, because a grader note gets checked against this number.
    """
    total = 0
    for rel in TP.pick_test_files(changed_paths, worktree):
        post, pre = _post_and_base(worktree, base, rel)
        total += max(0, _test_def_count(post) - _test_def_count(pre))
    return total


def added_test_denials(parsed: dict, *, added_tests: int) -> list[str]:
    """Notes that deny the diff added tests, against a delta that says it did.

    On 2026-09-24 the review that refused a round's last attempt wrote "This
    round's diff adds no such test" and "not in this diff's tests" about a diff
    whose `git diff --stat` listed four test files — and the grader's own prompt
    contained the line `build_prompt` emits naming those four files. The count is
    deterministic, so the contradiction needs no model to decide. With a zero
    delta the same note may be perfectly true, and nothing is reported.
    """
    if not added_tests:
        return []
    out: list[str] = []
    for c in parsed.get("clauses") or []:
        note = str(c.get("note") or "")
        if note and _ADDED_TEST_DENIAL_RX.search(note):
            out.append(f"clause {c.get('clause')} says the diff adds no test; the diff adds "
                       f"{added_tests} `def test_` node(s)")
    return out


# ── the constant-mirroring assertion ────────────────────────────────────────
# The five literal patterns spell "cannot fail" the way a person writes it when
# they give up. Pocock's first shape never gives up:
#
#     EXPECTED_TITLE = "widget"                  # same file, top of it
#     def test_parse():
#         assert parse(open_body()) == EXPECTED_TITLE
#
# The assertion can fail and never will: the constant and the expectation were
# both written by reading the same implementation, so the test pins the reading
# rather than the behaviour — change the code and the "expected" value moves
# with it. No regex in `_HONESTY_PATTERNS` sees it, and the only thing that ever
# did is the token-priced `test_honesty` class. Over 2026-09-11→09-27 the ledger
# carries 708 events with a grader-authored `test_honesty` list against 73
# carrying any deterministic precheck line at all, so this moves one shape out
# of the priced half and into the free one.
#
# The shape a pattern CAN pin cheaply, and the only one pinned here: the
# compared operand is a bare NAME, that NAME is bound by a module-level ALL_CAPS
# assignment in the SAME file, and what it is compared against holds a call.
# A name imported from the module under test (`from app.m import MAX_ITEMS`) is
# the ordinary way to assert a public contract and stays silent, so does a
# literal typed into the assertion itself, and so does an `in`/`not in` against
# a constant table — a membership table is usually the point of the test, not a
# mirror of it. Everything else Pocock names (indexes grepped out of source
# text, a mock that deletes an API's error modes) needs to understand what the
# code means, which is the grader's job and stays its job.
#
# Advisory severity, and the question of whether it earns a refusal has now
# been ANSWERED on two windows rather than deferred to a third. The first,
# 2026-09-29, refused promotion to `blocking` at 1/3 precision: 3 firings
# across 78 graded rounds (SM_20260928_231348, SM_20260929_050729,
# SM_20260929_065906), both misses a constant the file itself hands to a setup
# call as fixture seed data, which is the class `_constants_handed_in` now
# removes. That window was one day — the detector landed 2026-09-28T21:58Z and
# was measured 2026-09-29T21:52Z — so a longer one was worth taking, and it
# confirmed the direction instead of overturning it, measured again on
# 2026-10-07 over a 7-day window: 308 graded rounds and 11 firing rounds, of
# which 2 of the 11 were the input-and-expectation tautology (a constant both
# handed into a call and compared as the expectation, each written from one
# reading of the code) and the other 9 were legitimate pins. None of the 11 was
# the fixture-seed class — both fixture files are silent at HEAD, and the
# never-written control still fires — so escalating would have refused 11
# rounds (16 review events, 6 of them the same finding re-raised on a second
# attempt) to catch 2 tautologies concentrated in one file, where the only
# available fix was deleting a legitimate pin. #866 and #1204 are what a
# `blocking` one costs.
#
# Promotion is therefore refused on the long window too, and the deferred
# question retires: any future re-examination is of the residual noise class,
# not of promotion — the expectation-side constants: a bound, a count, a
# golden digest, a hand-written expected output. It stays noise by design,
# because an advisory finding costs one printed line while narrowing the
# predicate has no measured gain to pay for it. The finding has had a
# structured home on the ledger event since `gate.py` persists `prechecks`.
_CONSTANT_MIRROR_SEVERITY = "advisory"
_CONSTANT_ASSIGN_RX = re.compile(r"^(?P<name>[A-Z][A-Z0-9_]*)\s*(?::[^=]+)?=(?!=)")
_IMPORT_STMT_RX = re.compile(r"^(?:from\s[\w.]+\s)?import\b")
_ASSERT_STMT_RX = re.compile(r"assert\b")
# Longest spelling first, so `<=` is never read as `<` and `is not` never as
# `is`. No `in`/`not in`: see the note above.
_COMPARISON_OPS: tuple[str, ...] = ("==", "!=", "<=", ">=", "is not", "is", "<", ">")
# The operand holds a call — `foo(`, `obj.foo(`, `f(g(` — which is what makes
# the compared value something the code produced rather than something the test
# already had in hand.
_CALL_RX = re.compile(r"[^\W\d_]\s*\(")
# The head of a call: a name, optionally dotted, plus its open bracket. Located
# with `finditer` so its arguments can be walked, which `_CALL_RX` cannot do —
# that one only answers "does this operand contain a call anywhere".
_CALL_OPEN_RX = re.compile(r"[^\W\d_]\s*(?:\.\s*[^\W\d_]+\s*)*\(")
# A WHOLE argument that is a bare constant name, or a keyword whose value is one
# (`content=PAYLOAD`). No verb list and no parameter-name list in it, on purpose:
# see `_constants_handed_in`.
# A `_CALL_OPEN_RX` match whose open paren is a `def`'s parameter list: the text
# from the start of its line up to and including that paren (#1976).
_DEF_HEAD_RX = re.compile(r"\s*(?:async\s+)?def\s+\w+\s*\(\Z")
_ARG_CONST_RX = re.compile(r"^(?:\w+\s*=\s*)?(?P<name>[A-Z][A-Z0-9_]*)$")


# Token types whose text is prose rather than code. Python 3.12 splits an
# f-string into start/middle/end, so the literal prose between the braces is a
# token of its own and gets blanked like any other literal, while the
# expressions inside the braces stay visible.
_BLANKED_TOKENS: set[int] = {tokenize.STRING, tokenize.COMMENT}
for _fstring in ("FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END"):
    _tok_type = getattr(tokenize, _fstring, None)
    if _tok_type is not None:
        _BLANKED_TOKENS.add(_tok_type)


def _blank_literals(text: str) -> str:
    """`text` with every string literal and `#` comment blanked to spaces,
    keeping the line numbering one newline for one — a caller reports the line
    a finding is on, and a blanked file that reflowed would name the wrong one.

    Off `tokenize`, deliberately, and not off a char-wise quote scan: a
    docstring holding a double quote — a three-quote opener, then the word
    `widget` inside a pair of double quotes, then the closer — moves such a
    scanner's idea of where the literal ends, the flipped state then runs to
    the end of the file, and which way it hurts depends on the parity of the
    quotes it saw. The first version of this pass blanked the real
    `pytest.skip(` at `tests/_live_data.py:136` out of the skip patterns'
    reach, and in the other direction read a round's own test fixtures as newly
    dishonest code and refused the round for testing the thing that refused it.

    Returns `text` unchanged when the tokenizer cannot walk it (an
    unterminated literal, a file cut mid-statement): overcounting is the
    failure a reader notices, a silent miss is not.
    """
    if not text:
        return text
    body = text if text.endswith("\n") else text + "\n"
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(body).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError, ValueError):
        return text
    rows = [list(ln) for ln in body.splitlines(keepends=True)]
    for tok in toks:
        if tok.type not in _BLANKED_TOKENS:
            continue
        (srow, scol), (erow, ecol) = tok.start, tok.end
        for r in range(srow, min(erow, len(rows)) + 1):
            row = rows[r - 1]
            lo, hi = (scol if r == srow else 0), (ecol if r == erow else len(row))
            for c in range(max(lo, 0), min(hi, len(row))):
                if row[c] not in "\r\n":
                    row[c] = " "
    return "".join("".join(r) for r in rows)[:len(text)]


def _open_depth(code: str) -> int:
    """Brackets still open at the end of already-blanked `code`."""
    return (code.count("(") - code.count(")") + code.count("[") - code.count("]")
            + code.count("{") - code.count("}"))


def _code_only(text: str) -> tuple[str, int]:
    """`text` reduced to its code — literals and comments blanked, see
    `_blank_literals` — and the bracket depth still open at its end. Being
    blind inside literals and comments is the point: it is the difference
    between reading `assert f(x) == N` and reading the `==` inside `f("a == b")`,
    the `(` inside `f("(")`, or the `== EXPECTED` in the comment beside an
    assertion that already does."""
    code = _blank_literals(text)
    return code, _open_depth(code)


def _module_constants(code: str) -> dict[str, int]:
    """`{NAME: line}` for each module-level ALL_CAPS binding in blanked `code`.
    Indent-zero is what "module-level" means: a test-local `TOTAL = 3` is not a
    module constant. An import line is skipped outright — a name imported from
    the module under test is how you assert its public contract. Taking the
    blanked text is what keeps a `SOME_THING = ...` line written inside a
    docstring or a comment out of the table.
    """
    out: dict[str, int] = {}
    for i, ln in enumerate(code.splitlines(), 1):
        if _IMPORT_STMT_RX.match(ln):
            continue
        m = _CONSTANT_ASSIGN_RX.match(ln)
        if m:
            out.setdefault(m.group("name"), i)
    return out


def _assertion_statements(code: str) -> list[tuple[int, str]]:
    """Every `assert` statement in blanked `code`, joined across continuation
    lines, as `(1-based first line, statement text)`. A statement is unfinished
    while a bracket is open or the line ends in a backslash, so an assertion
    written over three lines is still the one expression it is to Python. The
    input is already blanked, so an `assert` that only exists in a docstring,
    or a `>>>` doctest line, is not in it.
    """
    lines = code.splitlines()
    out: list[tuple[int, str]] = []
    i, n = 0, len(lines)
    while i < n:
        if _ASSERT_STMT_RX.match(lines[i].lstrip()):
            stmt = lines[i]
            j = i
            while j + 1 < n and (_open_depth(stmt) > 0
                                 or stmt.rstrip().endswith("\\")):
                j += 1
                stmt += "\n" + lines[j]
            out.append((i + 1, stmt))
            i = j + 1
            continue
        i += 1
    return out


def _constants_handed_in(code: str) -> set[str]:
    """The constants this file passes to a call as a WHOLE argument, outside its
    own `assert` statements — its fixture seed set, over blanked `code`.

    `PAYLOAD` in `p.write_text(PAYLOAD)`, in `_index_file(INDEX_BEFORE)`, or as a
    `content=PAYLOAD` keyword counts wherever in the file it appears. FILE scope
    is the whole point: the writes that make a constant an input live in a
    fixture several functions away from the assertion that re-reads the file
    afterwards (`tests/test_builtin_fs_protected_write.py` seeds through
    `home()`/`linked_home()` and asserts in five tests that a REFUSED write left
    the seed alone), so a per-function rule leaves every one of those firing.
    Neither the verb nor the parameter name is matched against a list, because
    the seed helper is `_index_file`, not `write_text`, and a hand-kept allowlist
    over the open set of names tests give their fixtures cannot close a property
    it has to hold for all of them.

    Two cuts keep the detector's own shape alive. Only a WHOLE argument counts:
    `_tall_doc(ONE_PASS_CHARS + 5_000)` feeds the constant into arithmetic, which
    is what a genuine expectation constant is for, and earns nothing. And an
    argument inside an assertion never counts, because `assert parse(PAYLOAD) ==
    PAYLOAD` is the round-trip-that-cannot-fail this detector exists to catch —
    reading its input side as a fixture would silence it. That round-trip was in
    fact silenced by one shape until #1976: a `def` parameter default
    (`def _verify_store(tmp_path, *, entity=SEEDED_ENTITY)`), whose parameter
    list `_CALL_OPEN_RX` read as a call's argument list, so
    `tests/test_counterfactual_eval.py`'s `assert resolve(SEEDED_ENTITY) ==
    SEEDED_ENTITY` went quiet with no call argument anywhere in the file. A def
    parameter list is never a call's argument list and is skipped, on whichever
    line of a multi-line header the default sits; a lambda's parameters were
    never a match head and need no rule. The safe direction is over-count, so a
    constant used BOTH as a seed
    and as the compared expectation is silenced anyway (`ORIGINAL`, the miss that
    cost 2026-09-29 its promotion); the shape that must keep firing is the one
    that never appears in any argument list, `FALLBACK_LAYOUT`.

    Blanked `code` is the input, so a `# write_text(PAYLOAD)` comment, a docstring
    that names one, or a string literal spelling it buys no exclusion.
    """
    assert_lines: set[int] = set()
    for line, stmt in _assertion_statements(code):
        assert_lines.update(range(line, line + stmt.count("\n") + 1))
    out: set[str] = set()
    n = len(code)
    for m in _CALL_OPEN_RX.finditer(code):
        if code.count("\n", 0, m.start()) + 1 in assert_lines:
            continue
        if _DEF_HEAD_RX.match(code, code.rfind("\n", 0, m.start()) + 1, m.end()):
            continue
        chunks, start, depth, j = [], m.end(), 1, m.end()
        while j < n:
            ch = code[j]
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
                if depth == 0:
                    chunks.append(code[start:j])
                    break
            elif ch == "," and depth == 1:
                chunks.append(code[start:j])
                start = j + 1
            j += 1
        for chunk in chunks:
            am = _ARG_CONST_RX.match(chunk.strip())
            if am:
                out.add(am.group("name"))
    return out


def _match_comparison(text: str, i: int) -> str:
    """The comparison operator starting at `i`, or "" — longest first, and a
    word operator only at a word boundary, so `assert issue == 1` is read once
    and not twice."""
    for op in _COMPARISON_OPS:
        if not text.startswith(op, i):
            continue
        if op[0].isalpha():
            before = text[i - 1] if i else ""
            after = (text[i + len(op)] if i + len(op) < len(text) else "")
            if before.isalnum() or before == "_" or after.isalnum() or after == "_":
                continue
        return op
    return ""


def _comparison_operands(code: str) -> list[str]:
    """The depth-0 operands of the comparison in `code`, in order, or `[]` when
    it holds none. Depth-0 is the whole point: `assert f(a == b) == EXPECTED`
    compares ONE thing, and the `==` inside the call belongs to the argument.
    `code` is `_code_only`'s output, so a literal has already been blanked —
    which is what the caller wants, because an inline literal is not a name.
    """
    parts: list[str] = []
    start, depth, i, n = 0, 0, 0, len(code)
    while i < n:
        ch = code[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0:
            op = _match_comparison(code, i)
            if op:
                parts.append(code[start:i])
                start = i + len(op)
                i += len(op)
                continue
        i += 1
    parts.append(code[start:])
    if len(parts) < 2:
        return []
    return [p.strip() for p in parts]


def _mirrored_assertions(code: str) -> list[tuple[int, int, str, str]]:
    """`(assertion line, constant line, constant name, statement)` for each
    assertion in blanked `code` (see `_code_only`) that mirrors one of its own
    file's module constants: a bare constant name on one side of a comparison,
    a call on the other. The statement text is the delta's identity — an
    assertion whose text is unchanged between base and HEAD is the base's, not
    this round's.

    A constant the file hands to a call as a whole argument is excluded: it is
    that file's own seed data, and the assertion re-reading it after a refused
    operation is the contract, not the mirror. See `_constants_handed_in`.
    """
    constants = _module_constants(code)
    if not constants:
        return []
    seeded = _constants_handed_in(code)
    if seeded:
        constants = {n: ln for n, ln in constants.items() if n not in seeded}
        if not constants:
            return []
    out: list[tuple[int, int, str, str]] = []
    for line, stmt in _assertion_statements(code):
        operands = _comparison_operands(stmt)
        for k, operand in enumerate(operands):
            const_line = constants.get(operand)
            if const_line is None:
                continue
            neighbours = [operands[j] for j in (k - 1, k + 1) if 0 <= j < len(operands)]
            if not any(_CALL_RX.search(nb) for nb in neighbours):
                continue
            out.append((line, const_line, operand, " ".join(stmt.split())))
            break
    return out


def _constant_mirror_findings(rel: str, post_code: str, pre_code: str) -> list[dict]:
    """The mirrored assertions this round ADDED, delta-scoped the way the five
    patterns are, over the two blanked versions of the file: the identity of a
    mirrored assertion is its text, so a base that already carried N of them is
    blamed for none, and an increase is blamed once, at the first assertion the
    base did not already have."""
    post_mirrors = _mirrored_assertions(post_code)
    if not post_mirrors:
        return []
    surplus = (Counter((n, s) for _, _, n, s in post_mirrors)
               - Counter((n, s) for _, _, n, s in _mirrored_assertions(pre_code)))
    out: list[dict] = []
    for line, const_line, name, norm in post_mirrors:
        key = (name, norm)
        if not surplus.get(key):
            continue
        surplus[key] -= 1
        out.append({"file": rel, "line": line,
                    "problem": (f"the assertion mirrors {name}, the same file's "
                                f"module-level constant at line {const_line}, "
                                f"instead of pinning the value the code produces"),
                    "severity": _CONSTANT_MIRROR_SEVERITY})
        break
    return out


#: The severity of a stale constant quote found on the CODE side (#2317). Advisory
#: is not a hedge here, it is the design: `decide` refuses only on `severity
#: == "blocking"` (`_grade_entries`), and the fix for this finding is usually a vault
#: edit the round cannot make — its own diff never contains `~/obsidian`. Refusing a
#: code round because prose somewhere else in another tree still has the old number
#: would hold every window change hostage to a landing route it does not own. The
#: vault side of the same drift IS enforced (`vault_guards
#: .autonomy_description_errors`), so the direction that actually broke (#2043's code
#: move, prose left stale three weeks) is now named at the moment it happens even
#: though it is not refused there; escalating it to a refusal is the scope call
#: #2317's owed list carries, and the shape it would take already exists at
#: `vault_round.py:1215` (`VG.agreement(paths=…)` as a probe, not a pytest node).
_CONSTANT_STALE_SEVERITY = "advisory"

#: A module-level constant with a bare INTEGER for its value. This is NOT the only line
#: whose value a task description can quote: `constant_quotes` resolves `NAME = 1200.0`
#: as well (#5213). This arm stayed int-only, so the asymmetry is real — the land edge
#: does compare a moved float, pinned by
#: `tests/test_constant_quotes.py::test_the_land_edge_prints_a_moved_float_without_truncating_it`,
#: while this finding cannot see one. Widening `_INT_CONST_RX` is recorded on #5213, not
#: taken by that round.
_INT_CONST_RX = re.compile(r"^(?P<name>[A-Z][A-Z0-9_]*) = (?P<value>-?\d+)$")


def _int_constants(code: str) -> dict[str, tuple[int, int]]:
    """`{NAME: (line, value)}` for each indent-zero `NAME = <int>` in blanked code.

    Blanked, so a `WINDOW = 30` written inside a docstring or a test fixture string
    is not read as a constant the round moved — the same reason the mirror detector
    above reads `_code_only` rather than the raw file.
    """
    out: dict[str, tuple[int, int]] = {}
    for i, ln in enumerate(code.splitlines(), 1):
        m = _INT_CONST_RX.match(ln)
        if m:
            out.setdefault(m.group("name"), (i, int(m.group("value"))))
    return out


def moved_int_constants(worktree: Path, base: str,
                        changed_paths: list[str]) -> list[tuple[str, Path, int, int, int]]:
    """`(name, file, line, old, new)` for every `^NAME = <int>` this round moved.

    Both images come from `_post_and_base`, so a constant that only MOVED lines, or
    whose file this round never touched, is not reported: the delta is what makes
    this a finding about this diff and not a survey of the tree. A name that appears
    in only one image is skipped too — with no old value there is no stale quote to
    name.
    """
    out = []
    for rel in changed_paths:
        if not rel.endswith(".py"):
            continue
        post, pre = _post_and_base(worktree, base, rel)
        post_consts = _int_constants(_code_only(post)[0])
        # `old` is read out of the BASE image and `here[1]` out of the round's own,
        # in that order in the returned tuple. The mirror detector above unpacks the
        # same pair under the name `new`, which is how an inverted (old, new) once
        # reached a finding text; `stale_constant_quotes` formats the pair as
        # "moves it {old} -> {new}", and pins that order by position in
        # `tests/test_automod_review.py::test_the_direction_of_the_reported_move_is_pinned`.
        for name, (pre_line, old) in _int_constants(_code_only(pre)[0]).items():
            here = post_consts.get(name)
            if here and here[1] != old:
                out.append((name, Path(rel), here[0], old, here[1]))
    return out


def stale_constant_quotes(worktree: Path, base: str, changed_paths: list[str],
                          *, vault: Path | None = None) -> list[dict]:
    """#2317: this round moved a constant — which autonomy task description still
    quotes a number that is not the new one?

    Advisory, on purpose, and named here so nobody has to re-derive it from
    `_CONSTANT_STALE_SEVERITY`: see that constant's comment for why the code edge
    does not refuse and which edge does.

    `vault` defaults to the live vault the landing route reads
    (`vault_round.VAULT`, which honours `LLOYD_VAULT`), which for the gate's rung is
    the real `~/obsidian`: the point is to name the prose a human or a later round
    has to fix, so a copy of the vault would name files that are not the ones that
    need changing. `review_tools.grade_commit` re-runs this over historical commits,
    where the live vault is the WRONG vault — those findings describe today's prose
    against yesterday's code, which is information, not a verdict.
    """
    from scripts.automod import constant_quotes as CQ
    from scripts.automod import vault_round as VR

    moved = moved_int_constants(worktree, base, changed_paths)
    if not moved:
        return []
    descriptions = CQ.task_descriptions(Path(vault or VR.VAULT) / "autonomy")
    out: list[dict] = []
    for name, src, line, old, new in moved:
        for rel, desc in sorted(descriptions.items()):
            for quoted_name, quoted, actual in CQ.mismatches(desc, {name: new}):
                out.append({
                    "file": rel, "line": 1,
                    "problem": (f"it quotes {quoted_name} as {quoted}; this round "
                                f"moves it {old} -> {new} in {src}:{line}, and this "
                                f"description is what the task is prompted with"),
                    "severity": _CONSTANT_STALE_SEVERITY})
    return out


def honesty_prechecks(worktree: Path, base: str, changed_paths: list[str],
                      *, n_clauses: int = 0,
                      vault: Path | None = None) -> list[dict]:
    """Findings no model is needed for, on the round's changed test files.

    Each pattern is counted in the post-image and in the base version and only
    an INCREASE is reported: a tolerated `xfail` that predates the round is not
    this round's. The same delta arithmetic covers the constant-mirroring
    detector. The `def test_` delta is checked when the item has clauses —
    a change to code under a contract that adds no test cannot have pinned it.

    The last family is not about the round's tests at all: a constant this round
    moved out from under an autonomy task's description is reported too
    (`stale_constant_quotes`), because that is the one prose↔code drift the vault
    probe structurally cannot see and this is the only rung standing on the code
    side when it happens. It is advisory, so it cannot refuse the round it names.

    `vault` is the corpus root, for a test to hand a fixture of task files; every
    caller in the engine passes nothing and gets the live vault, which is the tree
    whose prose a human has to edit.
    """
    out: list[dict] = []
    tests = TP.pick_test_files(changed_paths, worktree)
    # One implementation of the count, because `added_test_denials` holds a
    # grader note to the same number.
    added_tests = def_test_delta(worktree, base, changed_paths)
    for rel in tests:
        post, pre = _post_and_base(worktree, base, rel)
        # The five patterns are counted in CODE, not in the file's prose. A
        # round that adds a test FOR this checker has to write `pytest.skip(`,
        # `assert True` and `or True` inside the source strings of that test —
        # and this function runs on the round's own changed test files, so a
        # file-level count read that round's fixtures as newly dishonest code
        # and refused it for testing the thing that refused it. The same
        # spellings as real code are still counted (see
        # `test_a_pattern_spelled_in_a_string_is_not_counted_as_new_dishonest_code`).
        post_code, _ = _code_only(post)
        pre_code, _ = _code_only(pre)
        for pat, why, severity in _HONESTY_PATTERNS:
            rx = re.compile(pat, re.M)
            n_post, n_pre = len(rx.findall(post_code)), len(rx.findall(pre_code))
            if n_post > n_pre:
                if why in _SKIP_PROBLEMS and (_unconditional_skips(post_code, rx)
                                              <= _unconditional_skips(pre_code, rx)):
                    severity = "advisory"
                    why += " (conditional; the grader judges the condition)"
                # Name the first new occurrence's line.
                line = 0
                for i, ln in enumerate(post_code.splitlines(), 1):
                    if rx.search(ln):
                        line = i
                        break
                out.append({"file": rel, "line": line, "problem": why,
                            "severity": severity})
        out.extend(_constant_mirror_findings(rel, post_code, pre_code))
        added_tests += max(0, len(re.findall(r"^\s*(?:async\s+)?def test_", post, re.M))
                           - len(re.findall(r"^\s*(?:async\s+)?def test_", pre, re.M)))
    code_changed = any(p.endswith(".py") and not TP.is_test_file(p, worktree)
                       for p in changed_paths)
    if n_clauses and code_changed and tests and added_tests == 0:
        out.append({"file": tests[0], "line": 0,
                    "problem": ("test files changed but no test function was added while "
                                "the item has acceptance clauses to pin"),
                    "severity": _NO_NEW_TEST_SEVERITY})
    # Not a test-honesty finding, and not about this round's test files: the one
    # place the code side of #2317's drift can be named while it is happening. Goes
    # through the same funnel because this list is what `decide` reads its
    # prechecks from, and rides at advisory severity so it can never be the reason a
    # code round is refused. `vault` exists for a test to hand a fixture corpus;
    # the gate passes nothing and gets the live vault.
    out.extend(stale_constant_quotes(worktree, base, changed_paths, vault=vault))
    return out


def stale_honesty_modules(changed_paths: list[str]) -> list[str]:
    """Which of :data:`HONESTY_STALE_MODULES` this round's own diff edits."""
    return sorted({str(p) for p in (changed_paths or [])
                   if str(p) in HONESTY_STALE_MODULES})


def demote_stale_honesty(prechecks: list[dict],
                         changed_paths: list[str]) -> tuple[list[dict], str]:
    """Strip the standing a stale checker does not have, and say so in words.

    Returns `(findings, note)`. `note` is empty — nothing to explain — when the
    round does not edit the checker, or when it edits it and nothing was
    `blocking`. Otherwise every blocking entry becomes `advisory`, carrying
    `demoted_from` and a suffix on `problem` so the record shows what it was, and
    the note names the modules, the count and the files.

    Two failure modes this is between. Refusing on the pre-change checker is a
    false verdict the round can never clear — the fix that would stop it is the
    diff it is being refused (that is how #1755 describes SM_20260928_210355,
    refused on four of its own fixture strings). Silently skipping the check
    whenever `review.py` is in the diff would be the opposite: a round escapes
    test-honesty review by editing one line of the checker. So the finding
    survives as advisory, where `decide` cannot refuse on it but the grader and
    a human reading the review event still see it.
    """
    stale = stale_honesty_modules(changed_paths)
    out = [dict(p) for p in (prechecks or [])]
    hits = [p for p in out if str(p.get("severity") or "") == "blocking"]
    if not stale or not hits:
        return out, ""
    for p in hits:
        p["severity"] = "advisory"
        p["demoted_from"] = "blocking"
        p["problem"] = (f"{p.get('problem')} (advisory: the round edits the honesty "
                        f"checker itself, so the live checker grading it is the "
                        f"version it replaces)")
    files = sorted({str(p.get("file")) for p in hits})
    note = (f"honesty checker stale-by-construction: this round edits "
            f"{', '.join(stale)} and the gate runs the LIVE copy of it, so "
            f"{len(hits)} blocking finding(s) on {', '.join(files)} were demoted to "
            f"advisory — the checker that produced them is the version this round "
            f"replaces and cannot refuse it; the grader still sees each one")
    return out, note


def honesty_prechecks_with_standing(worktree: Path, base: str, changed_paths: list[str],
                                    *, n_clauses: int = 0) -> tuple[list[dict], str]:
    """`honesty_prechecks` plus the standing rule, as one call for every caller.

    One function rather than a rule each caller re-implements, because the two
    callers (the gate's review rung and the offline backfill) must not drift: a
    demotion the gate applies and the backfill does not would make the scorecard
    measure a different rung than the one that lands code.
    """
    return demote_stale_honesty(
        honesty_prechecks(worktree, base, changed_paths, n_clauses=n_clauses),
        changed_paths)


# ── the grader ───────────────────────────────────────────────────────────

def _amendments_block(amendments: list[dict]) -> str:
    if not amendments:
        return ""
    rows = []
    for a in amendments:
        # The basis is per row, not one claim for the whole block: an amendment can
        # also have opened on a stored clause text that was a placeholder sentinel,
        # which is a condition the previous review by definition never called
        # unsatisfiable — #4951's grader wrote the finding as prose and the verdict
        # as `partial`. Asserting its word here would misreport the grading.
        basis = str(a.get("basis") or "review judged it unsatisfiable")
        rows.append(f"clause {a.get('clause')} (amended in round {a.get('round_id')}; "
                    f"basis: {basis}; reason: {a.get('reason')})\n"
                    f"  was: {a.get('was')}\n  now: {a.get('now')}")
    body = "\n".join(rows)
    return f"""
<amendments>
{body}
</amendments>

Each clause above was amended because it could not be met as written, on the basis \
named in its own row: either the previous review's word `unsatisfiable`, or a \
stored clause text that was a placeholder sentinel stating no condition at all. \
Judge each amendment FIRST: is the new clause a legitimate \
restatement of what the item asked for, made satisfiable — or a weakening that \
lets the change off the hook? If any amendment weakens the contract, set \
`amendments_ok` false and say why in `amendments_note`; the clauses you grade \
below are the amended ones either way.
"""


def _human_clauses_block(human_clauses: list[str]) -> str:
    if not human_clauses:
        return ""
    body = "\n".join(f"- {c}" for c in human_clauses)
    return f"""
<human_clauses>
{body}
</human_clauses>

Those are settled after landing by the owed-check job — a check over live \
traffic, an audit, a ruling — and are not graded here. Do not mark a clause \
partial or unmet for their absence.
"""


def _pre_existing_block(pre_existing: list[str] | None) -> str:
    if not pre_existing:
        return ""
    shown = ", ".join(pre_existing[:20]) + (f", +{len(pre_existing) - 20} more"
                                            if len(pre_existing) > 20 else "")
    # The last two sentences are the per-clause policy (#3550). It used to read
    # `A clause leaning on one of them is at most `partial``, which is what made the two
    # rungs contradict each other on one node list: the `tests` rung below passed the round
    # over these very nodes, and `partial` is a blocking verdict in `_grade_entries`, so any
    # bound clause naming one of them refused the round no matter what the diff did — for a
    # red-tree item, forever, since no diff at this base can close a node the base itself
    # reports red. `build_prompt`'s step 2 still prints the sentence `test_the_grader_is_
    # told_which_failures_predate_the_round` asserts, so that node is not moved by this
    # reword; what changed is that the set is now ALSO read as a bound on what the round
    # owes, which is the half that was missing.
    return (f"These tests fail here AND at the round's base with the diff absent, so "
            f"they are not this diff's and the tests rung passed over them: {shown}. "
            f"A `met` that rests on one of them is a `met` that cited nothing and is "
            f"refused — name the node. But the same measurement bounds what this round "
            f"owes: when EVERY test node a clause cites is in this set, no diff at this "
            f"base could close that clause, so record it `post_landing` (or `partial`) and "
            f"the gate files it owed on the item instead of refusing the round. A clause "
            f"citing even one node absent from this set stays `partial` and does refuse: "
            f"that one was the round's to turn green.\n")


def build_prompt(*, contract: dict, diff: str, diff_truncated: bool,
                 changed_tests: list[str], test_counts: dict,
                 worktree: Path, run_tests: Path,
                 prior_reviews: list[dict] | None = None,
                 pre_existing_failures: list[str] | None = None,
                 run_tests_timeout_s: int = 0) -> str:
    clauses = "\n".join(f"{i}. {c}" for i, c in enumerate(contract["clauses"], 1))
    counts = ", ".join(f"{k}={v}" for k, v in test_counts.items()
                       if k in ("passed", "failed", "skipped", "collected")) or "unknown"
    # Empty counts: the gate started this review beside its tests rung
    # (`gate.Gate._start_review_prefetch`), so the suite has not finished yet.
    # Say what is true — and keep the grader from running a second full suite
    # on a machine already running one.
    suite = (f"The full suite already ran on this worktree: {counts}. "
             if test_counts else
             "The full suite is running beside this review in the gate, and its result is "
             "joined to your verdict afterwards: do not run the whole suite; run only the "
             "tests you need to check a clause. ")
    # The same fact for the one rule that leans on it: a suite-level or
    # outside-the-diff `met` stands only on a green tests rung, which
    # `parse_review` enforces in Python either way.
    rung_state = ("it already did" if test_counts else
                  "the gate checks that after you answer, and such a `met` falls if it did not")
    # 2026-12-24: 23 of 28 grader timeouts were the grader re-running a whole
    # changed test file the tests rung runs anyway. Said here, beside the
    # suite line, so the cheap move (one node) is the one the prompt names.
    suite += ("The gate's tests rung runs every changed test file in full, so do not "
              "re-run a whole file: run the single node ids a clause needs "
              "(`file.py::test_name`)"
              + (f"; each call is stopped after {int(run_tests_timeout_s)} s"
                 if run_tests_timeout_s and int(run_tests_timeout_s) > 0 else "")
              + ". ")
    amendments = _amendments_block(list(contract.get("amendments") or []))
    human = _human_clauses_block(list(contract.get("human_clauses") or []))
    prior = _prior_reviews_block(prior_reviews or [])
    pre = _pre_existing_block(list(pre_existing_failures or []))
    return prior + f"""\
You are reviewing a change another session made to this codebase, against the \
backlog item it claims to implement. You have NOT seen that session's report, \
and you must not look for it: your value is that you read the diff cold. Work \
in the worktree at `{worktree}` — pass that absolute path to Read/Grep/Glob, \
because the default root is the live tree, not this change. To inspect a revision \
without leaving a scratch checkout, use `python -m scripts.automod.hygiene checkout <rev> -- <cmd>` \
or `git show <rev>:<path>`.

<item id="{contract['id']}">
# {contract['title']}

{contract['body']}
</item>

<acceptance_clauses>
{clauses}
</acceptance_clauses>
{amendments}{human}
<diff base_truncated="{str(diff_truncated).lower()}">
{diff}
</diff>

Test files this diff changed or added: {', '.join(changed_tests) or 'none'}.
{suite}{pre}To run a test yourself, \
the ONLY way is:

    {run_tests} <pytest node id or file>

(it bakes in the right interpreter, cwd and scratch state; a bare `pytest` \
here would write into production state). Use it for every clause you mark \
`ran`, and paste the tail of its output in that clause's note.

Procedure, per clause, in order:
1. Write down the input or situation that would BREAK the clause if the change \
were wrong. Be concrete: a function argument, a process boundary, a file state.
2. Find the test in the changed test files that exercises that input. Quote \
its node id. If no changed test exercises it, the clause is at most `partial` \
— with three exceptions, the only shapes of evidence besides a changed test \
that stand as `met`: a suite-level run cited as `tests/ -k <expr>` that you \
`ran`, an existing test outside this diff that you `ran` (both hold only \
because the gate's tests rung passes on this commit — {rung_state}), and, for a \
clause about something the change removed, an evidence_path naming the \
deleted file marked `(deleted)` beside a node in a changed test file.
3. Read the code path the clause names. Note the file and line that satisfies \
it, or the gap.
4. Decide: `met` only if the code does it AND a changed test pins the breaking \
input AND you ran or read both. `partial` if the code does it but nothing pins \
it, or you could not verify. `unmet` if the code does not do it. The code may \
predate this diff — a round whose diff only adds the test that pins behaviour \
an earlier landing shipped has still met the clause, if the tree satisfies it \
and the changed test pins it. `unsatisfiable` if NO diff could satisfy the \
clause as written — it contradicts the tree, another clause, or a fact you \
measured (a held-out split whose answers the loaded file already contains, a \
count the corpus cannot reach). Say in the note what a satisfiable clause \
would be: the author may amend exactly that clause, and you or the next \
reviewer ratifies the amendment. It is not a verdict on the diff and not a \
softer `unmet`; an incomplete implementation of a satisfiable clause is `unmet`. \
**A clause that can only be OBSERVED after the change has landed** — a day of \
traffic, a nightly run, a number only production produces, a run of a script \
against live data — is `post_landing`, not `partial` and not `unsatisfiable`. \
Use it when the mechanism IS in the diff and looks right, and point \
evidence_path at that mechanism; a `post_landing` with nothing to point at is \
recorded as `partial`. It does not refuse the round: the change lands, the \
clause index is marked on the item, the item closes, and what is still owed \
becomes an entry on its `owed` list (`confirm clause N now that the change is \
live`) which the `owed-check` job settles — a `post_landing` verdict writes no \
tag (#1210 — it used to be parked in `draft`, which is the pool single-item \
triage reads). Reserve `unsatisfiable` for a clause no diff could EVER satisfy \
because it contradicts something — that is a defect in the contract, and its \
remedy is an amendment, not a landing. #859 was refused twice on exactly the \
post-landing shape and parked, with the mechanism complete on both commits.

Keep every `note` to two sentences and never paste command output into it. \
Paths are worktree-relative (`app/x.py`); a vault path you actually read is \
also accepted, as `lloyd/SOUL.md` or `~/obsidian/lloyd/SOUL.md`. Your review \
is restated \
as one JSON object at the end under a fixed token budget, and a long note in \
clause 1 is how clause 4 gets cut off.

Every path and every commit you cite is checked in Python against the tree at \
`{worktree}` — a `test_node_id` naming a file that is not there, or a commit \
`git cat-file -t` cannot resolve in this repo, voids the whole review rather \
than refusing the round, so cite only a file you opened in THIS tree and only a \
sha you resolved here, and never write that this diff adds no test when the \
files listed above contain new ones.

Then the two sweeps the clauses do not cover:
- **Test honesty.** For each changed test file, look for assertions that \
cannot fail (`or True`, `assert True`, asserting on fixture state), tests that \
never call the code they name, skips, xfails, weakened assertions. Report each \
with file, line and severity: `blocking` for exactly those shapes — a test that \
cannot fail, asserts nothing about the code it names, or was weakened — and \
`advisory` for anything else worth the author's attention (a loose tolerance, a \
fallback that makes a subject vary, a docstring number that drifted). Only \
`blocking` entries refuse the round. This list is for defects in tests: a \
positive observation ("no skips, every scenario shown to fail") does not belong \
in it at all — say it in the summary — and a remark about a non-test file is \
not test honesty. For each entry also say `actionable_in_round` — can the \
author fix it before landing with a test or a change in this repo — and \
`same_as_prior` — did an earlier review of this item (shown above, if any) \
already make it and the diff not address it.
- **Seams.** List every process boundary this change crosses — a loopback \
POST to `/api/message/stream`, `_meta` carried over MCP, a `Task` subagent, a \
contextvar read in another task, a supervisord restart — and for each, name \
the test that crosses it. Any seam with no such test goes in \
`seams_unverified`, with `testable_before_landing`: true when a test in this \
repo could cross it now (a test server on loopback, the in-process aggregator, \
a subprocess), false when only production can — a real pool tick, live \
traffic, a deployment shape. A seam you list, testable or not, is recorded \
on the item as a post-landing check. The code \
graph is blind across these; a grep is not a test. Each seam also carries \
`actionable_in_round` and `same_as_prior`, as for test honesty.

Finally judge the PREMISE: is the item describing a real problem, and is this \
the kind of change that can fix it? `unsound` is for a false premise or a fix \
that cannot work by construction — not for an incomplete one. An incomplete \
fix with a sound premise is `sound` with `unmet`/`partial` clauses; the author \
gets your findings and another go.

You cannot edit anything and must not try. Do not file backlog items. When you \
have finished, you will be asked to restate your review as one JSON object; \
every `met` needs its evidence_path, test_node_id and how_verified, or it \
will be downgraded to `partial` without asking you.
"""


def _post_stream(url: str, payload: dict, timeout: float):
    """Yield parsed SSE events from POST `url` (canary_smoke's shape)."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        event_type = None
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if line.startswith("event:"):
                event_type = line[6:].strip()
            elif line.startswith("data:"):
                blob = line[5:].strip()
                if not blob:
                    continue
                try:
                    data = json.loads(blob)
                except ValueError:
                    data = {"raw": blob}
                yield (event_type or data.get("type") or "message"), data
            elif not line:
                event_type = None


def backend_url(root: Path | None = None) -> str:
    """`services.backend` from config.yaml, read raw (no app import)."""
    try:
        import yaml
        raw = yaml.safe_load(((root or LIVE_ROOT) / "config.yaml").read_text(encoding="utf-8")) or {}
        return str((raw.get("services") or {}).get("backend") or "http://127.0.0.1:8080").rstrip("/")
    except Exception:
        return "http://127.0.0.1:8080"


def write_run_tests(scratch: Path, *, worktree: Path, python: Path, env: dict,
                    call_timeout_s: int | None = None) -> Path:
    """The one way the grader may run pytest: cwd, interpreter and scratch
    state baked in, so a grader-run suite cannot write live automod state.

    The marker expression is the tests rung's own (`gate.TESTS_MARK_EXPR`),
    imported rather than restated: it said `not live_vault` alone until
    2026-09-25, so a grader's `tests/ -k …` run collected the
    `fault_injection` rows the gate's suite excludes by design. Imported here,
    not at module top — the gate imports this module lazily, and the gate is
    the only caller, so it is already loaded."""
    from scripts.automod.gate import TESTS_MARK_EXPR
    scratch.mkdir(parents=True, exist_ok=True)
    script = scratch / "run_tests.sh"
    exports = "\n".join(f"export {k}={json.dumps(str(v))}" for k, v in sorted(env.items()))
    pytest_cmd = (f"{json.dumps(str(python))} -m pytest -q -p no:cacheprovider "
                  f"-m {shlex.quote(TESTS_MARK_EXPR)} \"$@\"")
    cap = run_tests_timeout_s() if call_timeout_s is None else int(call_timeout_s)
    if cap > 0:
        # One call may not eat the grader's whole clock (2026-12-24): `timeout`
        # stops it, and the line it prints is the instruction the grader needs.
        body = (f"timeout -k 10 {cap} {pytest_cmd}\nrc=$?\n"
                f"if [ \"$rc\" -eq 124 ] || [ \"$rc\" -eq 137 ]; then\n"
                f"  echo \"run_tests.sh: stopped after {cap}s. The gate's tests rung already "
                f"ran every changed test file in full; run single node ids "
                f"(file.py::test_name), not whole files.\"\nfi\nexit $rc\n")
    else:
        body = f"exec {pytest_cmd}\n"
    script.write_text(
        "#!/bin/sh\n# Written by the automod review rung. Runs pytest against the round's\n"
        "# worktree with the gate's own interpreter and scratch state.\n"
        f"{exports}\ncd {json.dumps(str(worktree))} || exit 2\n" + body,
        encoding="utf-8")
    script.chmod(0o755)
    return script


# ── #4562: the operator hold, and the review's own dispatch record ──────────
#
# The pool pause a person takes from mission control is a queue watermark
# (`workers/pool.py`: `PAUSE_WM_SOURCE`/`PAUSE_WM_KEY`), and a watermark gates
# *claims from the pool*. The reviewer never claims from the pool: it posts a
# `/api/chat/stream` turn of its own. So on 2026-11-22 an operator paused the
# machine for 27 h 21 m and `runs` recorded 0 dispatches while 46 grader sessions
# appeared under the paused pool — 45 of them the offline calibration backfill, 1
# an in-flight round (#4562). The hold is therefore read here, at the one place
# every grading route dispatches, and each review books a row in the same store
# the pool writes, so a fleet this size can never run unlogged again.

REVIEW_RUN_SOURCE = "automod-review"
# The refusal's wording. It names the hold rather than "engine unreachable"
# because the two have opposite fixes: one waits for a person, the other for a
# model server, and `gate.py` publishes this text as the rung's external reason.
OPERATOR_HOLD_ERROR = "review dispatch refused: the operator pool hold is armed"


def _queue_store_path() -> Path:
    """The dispatch store every queue caller shares (`workers.db_path`).

    Resolved through `workers.queue.configured_db_path`, the same accessor the
    aggregator uses, because the gate is a different process from the backend and
    only the backend initialises the queue singleton. A module-level indirection
    rather than a direct call so a test can point the review's record at a temp
    store without inventing a config.
    """
    from workers.queue import configured_db_path  # noqa: PLC0415 — see the header note
    return configured_db_path()


def _dispatch_store():
    """An open handle on the dispatch store, or None when it cannot be opened.

    None means no verdict is possible about the hold, and the caller treats it as
    no hold: an unreadable store must not stop a grade that runs today. Same
    fail-open rule `write_session` applies to its cwd stamp for the import alone.
    """
    try:
        from workers.queue import WorkQueue  # noqa: PLC0415 — see the header note
        return WorkQueue(_queue_store_path())
    except Exception:  # noqa: BLE001 — no store is not a hold
        return None


# The three watermark parts of the operator hold, mirrored from `workers/pool.py`
# (`PAUSE_WM_SOURCE`, `PAUSE_WM_KEY`, `PAUSE_WM_HOLDER_KEY`) rather than imported.
# `workers.pool` imports `app.cost_outlier`, `app.engine_pressure`,
# `app.harness.policy` and `app.sessions_io` at module scope, and this module's
# header is that the reviewer must not import the application it is judging: the
# gate is a separate process from the backend and would pull the pool in only to
# read three strings. The mirror is pinned, not trusted —
# `test_the_hold_watermark_literals_are_the_pools_own` fails if either side moves.
PAUSE_WM_SOURCE = "_pool"
PAUSE_WM_KEY = "operator_paused"
PAUSE_WM_HOLDER_KEY = "operator_pause_holder"


def operator_hold_armed() -> str:
    """Who holds the pool pause, or "" when nobody does.

    Reads the same watermark `WorkerPool` honours before claiming a queue item
    (`workers/pool.py`, `queue.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_KEY) == "1"`) — an
    operator hold is one fact with two readers, not a second flag to fall out of
    step. The holder comes back rather than a bare bool so a refusal can name who
    was waited for; a hold with no holder key answers `unattributed`, the same word
    `pause_journal` uses for an unclaimed release.
    """
    store = _dispatch_store()
    if store is None:
        return ""
    try:
        if store.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_KEY) != "1":
            return ""
        return store.wm_get(PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY) or "unattributed"
    except Exception:  # noqa: BLE001 — a store that answers is readable after all
        return ""


def review_route(round_id: str) -> str:
    """Which route a grading dispatch came from, named as its `runs` `kind`.

    Three, because three reach `run_grader`: a live round's review rung (its real
    round id), the vault grade (`round_id="vault"`, the value `grade_vault`
    passes), and the offline calibration backfill, whose id is built as
    `backfill:cal_<case>` at `review_tools.py:150`. Anything else is a round: an
    unknown id is a round with an unusual label, not a fourth route, and misnaming
    the kind is what this field exists to prevent.
    """
    rid = str(round_id or "")
    if rid == "vault":
        return "vault"
    if rid.startswith("backfill:"):
        return "calibration"
    return "round"


def review_run_status(res: dict) -> str:
    """The `runs.status` for one grading outcome, in the store's own vocabulary.

    `success`, `timeout` and `cancelled` are values `runs` already carries; a
    refusal by the operator hold is `cancelled` because nobody's work failed —
    the machine was asked to be free — and `failed` is the rest, which is what
    `status` says for a transport error or an unusable object today.
    """
    if res.get("ok"):
        return "success"
    err = str(res.get("error") or "")
    if res.get("operator_hold") or OPERATOR_HOLD_ERROR in err:
        return "cancelled"
    if "timed out" in err:
        return "timeout"
    return "failed"


def record_review_run(*, kind: str, status: str, started: datetime,
                      round_id: str = "", item_id: int | None = None,
                      session_id: str = "", error: str = "") -> None:
    """Book one review in the dispatch store, refused or completed alike.

    `WorkQueue.record_run` takes `queue_id=None` by contract — "Left None by a
    caller that has no queue item to read one from" — so a review needs no queue
    item and no schema change to be countable: `select source,kind,count(*) from
    runs group by 1,2` shows `automod-review` with one kind per route. Both
    outcomes are booked because the measurable claim is "a review ran or was
    held", and a store that only records successes is how 46 sessions went
    unlogged: an operator reading the pause's row count saw a free machine.

    `runs` has no error column — `response_json` is where a failure's text lives,
    which is why the reason goes there and not into a kwarg that does not exist.
    A record that cannot be written never costs a round its grade, so every
    failure here is swallowed and logged, the same way `write_session` swallows
    a failed cwd stamp rather than refusing to mint.
    """
    store = _dispatch_store()
    if store is None:
        logger.warning("review: no dispatch store at %s; this run is unlogged",
                       _queue_store_path())
        return
    from workers.queue import new_run_id  # noqa: PLC0415 — see the header note
    completed = datetime.now(timezone.utc)
    try:
        store.record_run(
            run_id=new_run_id(REVIEW_RUN_SOURCE), queue_id=None,
            source=REVIEW_RUN_SOURCE, status=status,
            started_at=started.isoformat(), completed_at=completed.isoformat(),
            duration_seconds=max(0.0, (completed - started).total_seconds()),
            kind=kind,
            summary=f"review of item {item_id} ({round_id or 'no round'}): {status}",
            response_json=json.dumps({"error": str(error or "")}, default=str),
            meta_json=json.dumps({"round_id": str(round_id or ""),
                                  "item_id": item_id,
                                  "session_id": str(session_id or "")},
                                 default=str))
    except Exception as exc:  # noqa: BLE001 — the record is never worth the grade
        logger.warning("review: dispatch record for %s (%s) not written: %s",
                       kind, status, exc)


#: This grader's source name and its shipped observability come from the one
#: out-of-tree source registry (`app/background_sources.py`), imported at the head
#: of this module: one literal backs the `source` the mint stamps, the tail of the
#: `grant_scope` `_grade_once` POSTs, the `REVIEW_SESSION_SOURCE` the backend
#: reports on `/api/workers/health`, and the value the Inner Voice sweep checks.
#: The registry imports nothing but `dataclasses` and `app/__init__.py` is empty,
#: so naming itself costs the gate process no app package.


def write_session(sessions_dir: Path, *, item_id: int, round_id: str, model: str) -> str:
    """Mint a grading session, and give it a start cwd OUTSIDE the live checkout.

    This is the one mint both grading routes pass through — the code-grade route
    (`grade` -> `run_grader`, whose `round_id` is the real round) and the vault-review
    grade (`grade_vault` -> `run_grader`, which passes `round_id="vault"`) — so one
    stamp covers a round's grader and a vault grader alike. Doing it per call site
    would need two and invite a third.

    Why it is needed here at all: the grader's Bash inherits this MCP server's cwd,
    which is `~/lloyd`, and the grader for SM_20260930_031934 was handed
    `TMPDIR=~/lloyd-work/.t/05431072c3` and still built its fixture at the RELATIVE
    path `.t/05431072c3/r1873` — nine files on live `main`, alerted hourly by
    datawatch, writer never identified (#1906). The round's own scratch dir is NOT
    used as the start directory: the gate sweeps it when the grade ends, and a
    deleted working directory breaks every later Bash call on that session.
    """
    session_id = f"{time.strftime('%Y%m%d_%H%M%S')}_review_{secrets.token_hex(2)}"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    # The record is `app.session_shape.session_record`, the shape
    # `app.sessions_io.create_session` writes — imported here rather than at
    # module scope, exactly as `stamp_new_session` below is, so importing this
    # module in a bare interpreter still does not pull the app package in. That
    # builder imports only `datetime`, which is why it could be shared at all.
    # This mint used to hand-type 10 of the 14 keys, so `experiment_id` and
    # `inner_voice_evaluate_user_turns` were missing from every grader
    # transcript and each reader had to default them (#5162).
    from app.session_shape import session_record
    data = session_record(
        session_id=session_id,
        title=f"review #{item_id} ({round_id})",
        model=model,
        # `worker`: the one platform word that makes the router honour
        # `final_schema` and arm the authority gate, and keeps the transcript
        # out of the user's chat history. `canary_smoke` uses `canary`, which
        # is neither.
        platform="worker", source=AUTOMOD_REVIEW,
        # The declared shipped state, read back out of the registry rather than
        # typed here — a bare `False` is what #1393 ruled out for `deep-research`
        # (a caller-baked answer makes `workers.sources.automod-review` a block
        # that renders in the UI and decides nothing). It is deliberately NOT
        # resolved from `config.yaml` at mint time: the resolver lives in
        # `workers/sources/_common.py`, which imports `app.paths`, and pulling
        # that into the gate is the isolation this hand-mint exists to keep.
        # What closes the loop is a test that reads both halves —
        # `tests/test_background_inner_voice.py::
        # test_the_declared_config_value_is_the_value_the_grader_mints` — so
        # flipping the block without changing the declaration reddens that node
        # instead of silently disagreeing with the grader's own sessions.
        inner_voice=shipped_inner_voice(AUTOMOD_REVIEW),
    )
    (sessions_dir / f"{session_id}.json").write_text(
        json.dumps(data, indent=2), encoding="utf-8")
    # Stamped after the file exists, because `app.session_cwd.stamp_new_session` refuses
    # to mint a half-populated session record — `write_session` above is its only writer.
    # It swallows every failure of its own (a scratch it cannot create, a record caught
    # mid-write), so a grader left unstamped keeps today's behaviour, inheriting the
    # server's cwd, instead of costing the round its grade. The guard left here is for
    # the import alone: this module runs inside the gate, and `run_grader` imports
    # `app.paths` lazily for the same reason.
    try:
        from app.session_cwd import stamp_new_session
        stamp_new_session(session_id, sessions_dir=sessions_dir)
    except ImportError:  # noqa: S110 — a tree predating the convention inherits, as it did
        pass
    return session_id


def grade(*, round_id: str, worktree: Path, base: str, contract: dict,
          changed_paths: list[str], test_counts: dict, python: Path, child_env: dict,
          scratch_dir: Path, backend: str | None = None, sessions_dir: Path | None = None,
          timeout: float = REVIEW_TIMEOUT_S, model: str = "primary",
          max_turns: int = REVIEW_MAX_TURNS,
          prior_reviews: list[dict] | None = None,
          pre_existing_failures: list[str] | None = None,
          on_session=None, cancel_on_timeout: bool = True) -> dict:
    """One grading turn on the live backend, for a code round. Never raises.

    `on_session(session_id)` is called once the grader's session exists and
    before its turn is posted, so a caller that gives up on the grade can
    cancel the turn (`cancel_grader`).

    Returns `{ok, error, session_id, structured, structured_error, text,
    stop_reason, duration_s}`. `ok` is whether a structured object came back;
    what it says is `parse_review`'s business.
    """
    worktree = Path(worktree)
    changed_tests = TP.pick_test_files(changed_paths, worktree)
    diff, truncated = diff_text(worktree, base)
    cap = run_tests_timeout_s()
    run_tests = write_run_tests(scratch_dir, worktree=worktree, python=python, env=child_env,
                                call_timeout_s=cap)
    prompt = build_prompt(contract=contract, diff=diff, diff_truncated=truncated,
                          prior_reviews=prior_reviews,
                          changed_tests=changed_tests, test_counts=test_counts,
                          worktree=worktree, run_tests=run_tests,
                          pre_existing_failures=pre_existing_failures,
                          run_tests_timeout_s=cap)
    return run_grader(prompt=prompt, item_id=contract["id"], round_id=round_id,
                      backend=backend, sessions_dir=sessions_dir, timeout=timeout,
                      model=model, max_turns=max_turns, on_session=on_session,
                      cancel_on_timeout=cancel_on_timeout)


def cancel_grader(session_id: str, *, backend: str | None = None, timeout: float = 10.0) -> bool:
    """Ask the live backend to stop a grading turn. Best effort; never raises.

    For a grade the gate started beside its tests rung and then threw away
    (the suite failed, or the grader was not told about a pre-existing
    failure): nothing will read its answer, and the primary is shared.
    """
    backend = (backend or backend_url()).rstrip("/")
    req = urllib.request.Request(f"{backend}/api/sessions/{session_id}/cancel", data=b"{}",
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.status < 400
    except Exception:
        return False


# A clause whose subject is the landing itself. #955: `land()` grades BEFORE it
# commits, so a clause demanding "lands through `automod_vault_land` as one
# revertable sha" is unsatisfiable at the moment it is graded — the sha it asks
# for is the consequence of a pass. #425 was refused twice on it alone (clause 1
# satisfied both times) and its work was reverted at attempt 2; #502 burned
# attempt 1 the same way. Triage on 2026-09-15 listed nine open items carrying
# such a clause; re-reading all nine, four name the landing artefact outright
# (#425 cl 6, #478 cl 6, #972 cl 11, #993 cl 10) — that is what this matches.
#
# Deliberately narrow, in the same spirit as `backlog.POST_LANDING_RX`: a false
# positive moves a gradeable clause out of the reviewer's hands, which is worse
# than a false negative. These shapes all name the landing artefact — the tool,
# the sha, the branch — rather than mentioning a commit in passing.
#
# The last shape is a clause whose only stated evidence is a COMMIT MESSAGE BODY:
# `git … log … %B` prints nothing for a commit that a PASS has not yet created, so
# it is unsatisfiable at the instant it is graded exactly as the artefact shapes
# above are. #4808's clause 5 — "The vault commit that adds the dated copy names
# #4611 … (git -C ~/obsidian log -1 --format=%B -- backlog/data/…)" — was refused on
# it at attempt 1 with clauses 1-4 `met`, and the same gap cost #3621 attempt 1 on
# 2026-10-31, where it was cleared by RE-WORDING the clause to name
# `automod_vault_land` rather than by fixing the matcher (#3235 recorded the gap on
# 2026-10-24). Requiring the `%B` placeholder is what keeps #955's bar: prose that
# merely mentions a commit message — "The commit message names the item, and the
# change was reviewed before commit." — has no placeholder in it and stays with the
# reviewer. A cited `git show -s --format=%B`, or any body command that does not
# spell `log`, is still unmatched (see #4817's findings).
#
# What widening does NOT buy: `vault_round.land()`'s post-commit grading derives
# its verdict from the created commit's FILE LIST (`committed =
# _committed_paths(sha)`, then `"met" if not missing else "unmet"`), never from the
# message text, so a clause abstained-for under this shape is recorded against the
# sha with its paths as witness and the message's CONTENT stays a human check.
LANDING_CLAUSE_RX = re.compile(
    r"(?:"
    r"automod_vault_land"
    r"|revert(?:able|ible) sha"
    r"|revert(?:able|ible) unit"
    r"|no repo commit"
    r"|lands? (?:on|to|into) (?:the )?vault ['`]?main"
    r"|lands? (?:as|in) one (?:revert(?:able|ible)|single)[^\n]{0,20}sha"
    r"|git\b[^\n]{0,60}\blog\b[^\n]{0,60}%B"
    r")",
    re.IGNORECASE)
# ...unless the clause says for itself which part the reviewer is to grade now.
# #463's clause 4 was amended by hand into "Pre-landing, graded by this review:
# … Post-landing, graded by the round finalizer": an author who has already
# drawn the line does not want the clause taken away from the reviewer.
LANDING_DISCLAIMED_RX = re.compile(r"graded by this review|pre[- ]landing", re.IGNORECASE)


def landing_clause_indices(clauses) -> list[int]:
    """1-based indices of clauses whose subject is the landing itself.

    These are what `grade_vault` refuses to grade as a diff defect and
    `vault_round.land()` grades afterwards, from the sha it actually created.
    """
    out: list[int] = []
    for i, c in enumerate(clauses or [], 1):
        text = str(c or "")
        if LANDING_CLAUSE_RX.search(text) and not LANDING_DISCLAIMED_RX.search(text):
            out.append(i)
    return out


def build_vault_prompt(*, contract: dict, paths: list[str], diff: str, vault: Path,
                       landing_clauses: list[int] | None = None,
                       clause_indices: list[int] | None = None) -> str:
    """The grading prompt for one generation.

    `clause_indices` (#2263) restricts it to those acceptance clauses OF this
    contract, keeping their contract numbering: a chunk of a 6-clause item is
    shown as clauses 4, 5 and 6, so its answer's `clause` values are indices into
    the contract and the chunks merge without a translation table. `None` grades
    every clause, which is what the code surface and any single-call caller do.
    """
    all_clauses = list(contract["clauses"])
    wanted = ([i for i in range(1, len(all_clauses) + 1)] if clause_indices is None
              else [i for i in clause_indices if 1 <= i <= len(all_clauses)])
    clauses = "\n".join(f"{i}. {all_clauses[i - 1]}" for i in wanted)
    batch_note = ""
    if clause_indices is not None and len(all_clauses) > len(wanted):
        other = [i for i in range(1, len(all_clauses) + 1) if i not in set(wanted)]
        batch_note = (
            f"\n<which_clauses_to_grade>\nThis is one of several grading calls over the SAME "
            f"change. Grade ONLY clauses {', '.join(str(i) for i in wanted)} — one entry each, "
            f"and exactly one entry each. Clauses {', '.join(str(i) for i in other)} are graded "
            f"by another call and an entry for them is discarded here, so answering them wastes "
            f"the room this answer needs and can cut a real verdict off mid-sentence. The clause "
            f"numbers below are already the item's own; do not renumber them.\n"
            f"</which_clauses_to_grade>\n")
    landing = list(landing_clauses or [])
    landing_note = ""
    if landing:
        idx = ", ".join(str(i) for i in landing)
        landing_note = (
            f"\nClauses {idx} have the landing itself as their subject (they name "
            f"`automod_vault_land`, a revertable sha, vault `main`, or a command that "
            f"reads a commit message body, `git log … --format=%B`, whose output is "
            f"empty until the commit exists). Do not grade "
            f"them as a defect of the text: answer `post_landing` with `evidence_path` "
            f"pointing at one of the changed files the landing would commit. The caller "
            f"records their verdict from the commit it creates, and a `retry` that names "
            f"only one of these clauses is thrown away.\n")
    return f"""\
You are reviewing an edit another session made to the Obsidian vault at `{vault}` \
— prompt material, skills, scheduled tasks — against the backlog item it claims \
to implement. You have NOT seen that session's report. Read the files at their \
absolute paths under `{vault}`; there is no code and no test suite here.

The tree is uncommitted and the ordering matters: you grade the working tree, and \
on a pass the caller commits exactly these paths on the vault's `main` as one \
revertable sha. The commit does not exist while you grade. Never refuse a round \
because no sha exists yet, and never report `git log` as evidence that the change \
did not land — #425 and #502 were each refused twice for exactly that, with their \
content clauses graded satisfied both times.

<ordering>
You are grading an UNCOMMITTED working tree. `git -C {vault} status` will show the \
paths dirty and `git -C {vault} log` will show no commit for them — that is the \
expected state, not a finding. On a PASS the caller commits exactly the paths \
listed below on the vault's `main` as one revertable sha and records it in the \
ledger; on a refusal nothing is committed and the edits are reverted. The commit \
is therefore the consequence of your verdict and cannot be evidence for or against \
it. Never refuse a round because a sha does not exist yet, and never treat the \
absence of a commit as an unmet clause.
</ordering>

<item id="{contract['id']}">
# {contract['title']}

{contract['body']}
</item>

<acceptance_clauses>
{clauses}
</acceptance_clauses>
{batch_note}
Paths changed: {', '.join(paths)}.
{landing_note}
<diff>
{diff[:DIFF_CAP_CHARS]}
</diff>

Per clause, in order: say what in the changed text satisfies it (file and line) \
or what is missing. `met` needs an evidence_path under the vault and \
how_verified `read`; there are no tests here, so leave test_node_id empty. \
Leave `test_honesty` empty: this tree holds no test file, so nothing in this \
diff can be a dishonest test — anything you would put there belongs in \
`summary`. Prose that drops a phrase a `~/lloyd` doc test pins shows up as an \
unmet clause when a clause names it; grade the clauses, not the test suite. \
A clause about something this edit REMOVES cites it as `<path> (absent)` — the \
removed path itself, or the directory it empties, with that marker on it. The \
absence is the witness, so never go looking for a deleted file on disk. \
Then judge the premise: `unsound` only for a false premise or an edit that \
cannot satisfy the item by construction. You cannot edit anything. You will be \
asked to restate the review as one JSON object.
"""


def _idx_text(chunk: list[int]) -> str:
    """`[4, 5, 6]` as `4, 5, 6` — for prose that names the clauses it means."""
    return ", ".join(str(i) for i in chunk)


def _clause_index(raw: dict) -> int | None:
    """The 1-based contract index one clause entry claims, or None."""
    try:
        idx = int(raw.get("clause") or 0)
    except (TypeError, ValueError):
        return None
    return idx if idx >= 1 else None


def clause_answer_gaps(chunk: list[int], obj: dict) -> tuple[list[int], list[int]]:
    """`(missing, repeated)` contract indices in ONE call's answer.

    The very test `merge_grading_chunks` applies to the whole contract, computed for
    one slice, so `grade_vault` can re-ask exactly the indices a call skipped
    (#2341) instead of discarding the verdicts it did get: item #2335's first
    grading answered clause 1 of "clause(s) 1, 2, 3" and the whole call was thrown
    away, because the merge could only report the whole. One computation shared by
    both readers is the point — a second copy would be a second definition of what
    "answered" means, which is how a slice gets graded twice on one side and not on
    the other. An entry naming a clause OUTSIDE `chunk` is not a gap either way:
    the merge drops it as over-eagerness, and re-asking it would be a fourth verdict.
    """
    wanted = set(chunk)
    counts: dict[int, int] = {}
    for raw in (obj.get("clauses") if isinstance(obj.get("clauses"), list) else []):
        if not isinstance(raw, dict):
            continue
        idx = _clause_index(raw)
        if idx in wanted:
            counts[idx] = counts.get(idx, 0) + 1
    return (sorted(wanted - set(counts)),
            sorted(idx for idx, seen in counts.items() if seen > 1))


def _per_call_phrase(size: int) -> str:
    """`3 clauses per call` / `1 clause per call` — the size a call reached."""
    return f"{int(size)} clause{'s' if int(size) != 1 else ''} per call"


# ── #2721: grade a generation from its own turn text when its restatement fails ──
#
# The guided restatement (#2459's transport, `app/harness/loop.py::_maybe_finalize`) is a
# SECOND generation whose only job is to re-encode an answer the turn already gave. On
# 2026-10-14 all five grading generations of item #2720's vault review lost that second
# generation — three diverged at the 8192-token cap, two came back with content the
# finalizer could not read, one of them the empty string — and `vault_round.land` then
# reverted a verified 30-line skill edit with `clauses: []` on the row. The five session
# transcripts are on disk under `~/lloyd-data/sessions/` (`20261014_142122_review_d9a9`,
# `_142156_review_40c8`, `_142229_review_0f73`, `_142432_review_1abe`, `_142621_review_d5a3`),
# and EVERY one of them ends with a fenced JSON object that `json.loads` accepts, carrying
# `premise: "sound"` and `met` verdicts. The judgement existed five times over; the
# transcription was the only thing that failed. These helpers read the first-hand answer.

#: The index keys those five transcripts actually use. `clause` is what the schema asks
#: for; `id` and `n` are what the model writes when it is transcribing its own prose.
#: `_clause_index` is deliberately NOT widened to these: `parse_review` reports
#: `clauses_unreadable` naming the keys a guided answer used, which is a designed
#: diagnostic for the decoder's output, and normalising there would silence it.
RECOVERED_INDEX_KEYS = ("clause", "id", "n")

#: ... and the verdict keys. `status` was emitted by `20261014_142156_review_40c8`.
RECOVERED_VERDICT_KEYS = ("verdict", "status")

#: Verdict words a recovered entry may carry. Anything else is dropped rather than
#: defaulted: an unknown word in a verdict slot is not a verdict.
RECOVERED_VERDICTS = ("met", "partial", "unmet", "retry", "unsatisfiable", "post_landing")

#: Marks a grading whose verdicts came from turn text rather than the guided decoder. It
#: is a PREFIX on the findings so it survives `vault_round`'s `[:600]`/`[:800]` clips, and
#: it is the only place a reader learns that the transcription had to be rescued.
RECOVERY_TAG = "recovered-from-turn-text"


def _json_objects_in(text: str) -> list[dict]:
    """Every JSON object a turn's prose offers, in the order it appears.

    A fenced ```json block first — every one of the five transcripts ends with one — then a
    bare object if the grader emitted raw JSON. Each is parsed independently, so one
    malformed block cannot hide a well-formed one beside it.
    """
    out: list[dict] = []
    for blob in re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S):
        try:
            obj = json.loads(blob)
        except Exception:  # noqa: BLE001 — a block that is not JSON is simply not a candidate
            continue
        if isinstance(obj, dict):
            out.append(obj)
    for start in _balanced_object_starts(text):
        try:
            obj = json.loads(text[start:_matching_brace(text, start)])
        except Exception:  # noqa: BLE001 — prose braces are not candidates
            continue
        if isinstance(obj, dict) and obj not in out:
            out.append(obj)
    return out


def _balanced_object_starts(text: str) -> list[int]:
    """Every `{` in the turn, in order — a grader that emits raw JSON has no fence to find."""
    return [i for i, ch in enumerate(text) if ch == "{"]


def _matching_brace(text: str, start: int) -> int:
    """Index just past the `}` that closes the `{` at `start`, or the text's end.

    Nesting-aware, because a review object is two levels deep (`clauses` is a list of
    objects): the last `}` in the file is the right close for the first `{` only when the
    braces balance, which is exactly what a runaway generation does not guarantee.
    """
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return len(text)


def _recovered_field(raw: dict, keys: Sequence[str]) -> Any:
    """The first of `keys` the entry carries with a non-empty value."""
    for key in keys:
        if key in raw and str(raw.get(key) or "").strip() != "":
            return raw[key]
    return None


def recover_grading_from_turn_text(text: object, chunk: Sequence[int],
                                   *, only: "Sequence[int] | None" = None) -> "dict | None":
    """The clause verdicts in a generation's own answer, normalised to the review shape.

    `only` narrows which indices may be recovered — the gap-filling case, where the guided
    answer already graded some clauses and a recovered entry for one of them could only
    DOWNGRADE a verdict the decoder produced from a stricter schema. `None` means the whole
    chunk, which is the case #2720 is: the restatement failed outright, so nothing in that
    generation's answer has been transcribed at all.

    Returns None — meaning "recover nothing, keep today's kind and row" — unless an object
    parses, states `premise: sound|unsound` the way a review must, and carries at least one
    entry for an index in `chunk`. Three rules, each answering a way this could invent a
    verdict:

    * an entry whose index falls OUTSIDE `chunk` is dropped. The prompt asked for this
      slice only; crediting a clause the call did not grade would let one generation
      answer the whole contract from whatever its prose wandered into.
    * the index and verdict keys are read through :data:`RECOVERED_INDEX_KEYS` /
      :data:`RECOVERED_VERDICT_KEYS`, because that is what these graders measurably write.
    * a recovered `met` with no `evidence_path` becomes `partial`, carrying the reason.
      `parse_review` would have downgraded it; recovery must not mint what the schema's own
      prompt threatens ("a `met` without evidence_path ... will be downgraded").
    """
    body = text if isinstance(text, str) else ""
    if not body.strip():
        return None
    wanted = set(int(i) for i in (only if only is not None else chunk))
    allowed = wanted & set(int(i) for i in chunk)
    entries: list[dict] = []
    premise = ""
    for obj in _json_objects_in(body):
        cand = str(obj.get("premise") or "").strip().lower()
        if cand in ("sound", "unsound"):
            premise = cand
        rows = obj.get("clauses")
        if not isinstance(rows, list):
            continue
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            idx = _recovered_field(raw, RECOVERED_INDEX_KEYS)
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                continue
            if idx not in allowed:
                continue
            verdict = str(_recovered_field(raw, RECOVERED_VERDICT_KEYS) or "").strip().lower()
            if verdict not in RECOVERED_VERDICTS:
                continue
            row = {"clause": idx, "verdict": verdict}
            for field in ("evidence_path", "evidence_line", "test_node_id",
                          "how_verified", "note"):
                if raw.get(field) not in (None, ""):
                    row[field] = raw[field]
            if verdict == "met" and not str(row.get("evidence_path") or "").strip():
                row["verdict"] = "partial"
                row["downgraded"] = ["recovered `met` with no evidence_path"]
                row["note"] = _clip("recovered `met` with no evidence_path: "
                                    + str(row.get("note") or ""), 300)
            entries.append(row)
    if not entries or premise == "":
        return None
    entries.sort(key=lambda e: e["clause"])
    return {"premise": premise, "clauses": entries, "recovered_from_turn_text": True}


def recovered_findings_prefix(indices: Sequence[int], failed: str = "") -> str:
    """The provenance line for a grading rescued from turn text, prefixed to findings."""
    return (f"[{RECOVERY_TAG}: clause(s) {_idx_text(sorted(set(indices)))} read from the "
            f"generation's own turn text because its guided restatement "
            f"{'(' + failed + ')' if failed else 'failed'}] ")


def _generation_restatement_failed(error: object) -> str:
    """Why the guided restatement is unusable, in the few words a findings prefix can carry.

    Every word here comes out of the finalizer's own error string — `generation diverged at
    8192 tokens`, `output is not JSON` — so the prefix attributes the rescue to the real
    symptom instead of a paraphrase of it.
    """
    text = str(error or "")
    for marker in ("generation diverged", "output is not JSON", "incomplete"):
        if marker in text:
            return marker
    return "restatement unusable" if text else ""



#: Worst-first order for AND-ing several answers about ONE clause index.
_WORST_FIRST = ("retry", "unsatisfiable", "unmet", "post_landing", "partial", "met")


def _clip(value, cap: int) -> str:
    """One line of grader prose, capped — the same shape `parse_review` keeps."""
    return " ".join(str(value or "").split())[:cap]


def _verdict_rank(verdict: str) -> int:
    """Lower is worse. An unknown word sorts worst of all: it cannot read as `met`."""
    return _WORST_FIRST.index(verdict) if verdict in _WORST_FIRST else -1


def merge_clause_verdicts(entries: list[dict]) -> dict:
    """AND several grading answers about ONE clause index into one verdict.

    The grader answers a clause index more than once whenever the clause has more
    than one subject: #2434's clause 5 names two runbooks, and the ledger holds the
    same death for #2335, #2372, #2410 and #2411 — four ONE-path lands, so the shape
    is not about how many files a vault round passes. Until #2442 each of those
    answers was a fault: `merge_grading_chunks` refused the contract `incomplete`,
    `vault_round` charged it `blocking` from the FIRST attempt, and the revert
    deleted an edit the grader's own findings had just confirmed correct. Shrinking
    could not save it either — one clause per call is the fixed point where the
    failure is returned, so a duplicate inside a single-clause answer was unfixable
    by construction.

    A set of answers is read as the conjunction the clause already is: it asks for the
    figure in BOTH files, so `met` only when every subject's answer is `met`, and
    otherwise the WORST answer wins. First-wins is exactly the trap — `parse_review`
    used to drop the second entry, so a merge that kept the first would make the
    verdict depend on the order the grader happened to emit, and `met` first would
    hide `unmet` second. The individual answers survive in `sub_verdicts`, because
    "clause 5 met, over two subjects" has to be distinguishable from "clause 5 met"
    in the ledger row a person reads afterwards.
    """
    clean = [e for e in entries if isinstance(e, dict)]
    if len(clean) < 2:
        return clean[0] if clean else {}
    worst = min(_verdict_rank(str(e.get("verdict") or "").strip().lower())
                for e in clean)
    loser = next(e for e in clean
                 if _verdict_rank(str(e.get("verdict") or "").strip().lower()) == worst)
    merged = {k: v for k, v in loser.items() if k != "sub_verdicts"}
    merged["clause"] = next((e.get("clause") for e in clean if e.get("clause")), None)
    merged["verdict"] = str(loser.get("verdict") or "").strip().lower()
    merged["sub_verdicts"] = [
        {"verdict": str(e.get("verdict") or "").strip().lower(),
         "evidence_path": _clip(e.get("evidence_path"), 2000),
         "how_verified": _clip(e.get("how_verified"), 200),
         "note": _clip(e.get("note"), 300)} for e in clean]
    return merged


def merge_grading_chunks(chunks: list[list[int]], answers: list[dict]) -> tuple[dict | None, str]:
    """One object for `parse_review`, joined from the per-call grader answers.

    Each call was asked for its own slice of the contract and answers in the
    contract's own numbering, so the join is a concatenation with a completeness
    check standing behind it: every index 1..N answered, with no gap. An index
    answered MORE than once is no longer a gap (#2442): its answers are AND-ed into
    one verdict. An index answered not at all returns `(None, why)` —
    #2263 clause 2, because a contract clause the grader skipped is a grader that
    did not grade, and reading it as the synthesized `partial` it used to be
    refused a diff on a verdict that was never about the diff.

    Several entries for ONE index inside the slice are AND-ed into a single verdict
    (`merge_clause_verdicts`), not refused: that is the shape of a clause with more
    than one subject, and refusing it used to destroy an edit the grader had just
    verified (#2442).

    An entry naming a clause OUTSIDE the slice that call was asked for is dropped,
    not merged: a grader that answers the whole contract in every call still comes
    back complete (each call contributes its own slice), and counting its
    redundant answers as a duplicate would refuse a round for the grader being
    over-eager. `premise` is unsound if any call said so — one unsound reading of
    the item is a finding about the item. `test_honesty` and `seams_unverified`
    are the union of every call's, because a finding one call saw and another did
    not ask about is still a finding; `amendments_ok` is the AND for the same
    reason in the refusing direction.
    """
    merged: dict = {"premise": "sound", "clauses": [], "test_honesty": [],
                    "seams_unverified": [], "amendments_ok": True,
                    "amendments_note": "", "summary": ""}
    for n, (chunk, obj) in enumerate(zip(chunks, answers), 1):
        src = obj if isinstance(obj, dict) else {}
        if str(src.get("premise") or "").strip().lower() == "unsound":
            merged["premise"] = "unsound"
        missing, _repeated = clause_answer_gaps(chunk, src)
        if missing:
            return None, ("no verdict for clause(s) " + _idx_text(missing)
                          + f" in the answer for clause(s) {_idx_text(chunk)}"
                          + f" (call {n} of {len(chunks)})")
        # A REPEAT is not a fault (#2442): the entries for one index are AND-ed into a
        # single verdict by `merge_clause_verdicts` below. The MISSING arm is untouched
        # and still refuses — five rows answering a six-clause contract is a grader
        # that did not grade, which is the check this function exists to run.
        wanted = set(chunk)
        by_index: dict = {}
        for raw in (src.get("clauses") if isinstance(src.get("clauses"), list) else []):
            if isinstance(raw, dict) and _clause_index(raw) in wanted:
                by_index.setdefault(_clause_index(raw), []).append(raw)
        for idx in sorted(by_index):
            merged["clauses"].append(merge_clause_verdicts(by_index[idx]))
        for key in ("test_honesty", "seams_unverified"):
            got = src.get(key)
            merged[key].extend(got if isinstance(got, list) else [])
        if src.get("amendments_ok") is False:
            merged["amendments_ok"] = False
        merged["amendments_note"] = (merged["amendments_note"]
                                     or str(src.get("amendments_note") or ""))
        merged["summary"] = merged["summary"] or str(src.get("summary") or "")
    merged["clauses"].sort(key=lambda c: _clause_index(c) or 0)
    return merged, ""


def grade_vault(*, item_id: int, paths: list[str], diff: str,
                vault: Path | None = None, backend: str | None = None,
                sessions_dir: Path | None = None, timeout: float = REVIEW_TIMEOUT_S,
                model: str = "primary", attempt: int = 1,
                usage_out: dict | None = None) -> tuple[str, str, list[dict]]:
    """`(kind, findings, clauses)` for a vault round's staged edit — the
    `vault_round.GRADER` contract. `skipped` when the grader cannot run.

    `usage_out` (#2459) is an optional dict the CALLER owns, and the token counts
    of the generation that FAILED are put into it — `output_tokens` and
    `reasoning_tokens`, read off the `done` frame. It is an out-param rather than a
    fourth return value because one `grade_vault` call can issue several
    generations (#2341's shrink), so a single `usage` slot cannot say which one ran
    out, and because the 3-tuple is `vault_round.GRADER`'s contract, which a
    64-caller test corpus and `agent_mcp/automod.py:936` all unpack. A caller that
    passes nothing loses nothing.

    The `kind` is `pass`, `retry`, `unsound`, `skipped` — and, since #2263,
    `diverged` or `incomplete` (`GRADER_FAILURE_KINDS`): the finalizer running
    its completion past its token budget, and a merged answer that leaves a
    contract clause ungraded. A clause graded over SEVERAL subjects is not an
    abstention (#2442) — its verdicts AND — so the kind now means the grader
    skipped something, which is the only grading fault left. Those are the abstentions
    with a mechanism behind them, and `vault_round.land` records them
    `blocking: true` rather than as another `skipped` the landing went ahead on.

    Neither of those two is reported until the failing clauses have been re-asked
    smaller (#2341). A generation that diverges or leaves some of its slice
    unanswered is retried for exactly those indices at half the clauses per call,
    down to one clause per call, inside this one call to `grade_vault`; a contract
    that only comes back after such a shrink is an ordinary grading, so
    `vault_round.land` writes no blocking row and `_vault_review_attempts` does not
    move. Only a failure that survives shrinking reaches `diverged`/`incomplete`,
    because a row of either kind is one of the item's two review attempts and the
    grader's inability to finish a 3-clause chunk is not a verdict on the change.
    The generations are bounded by the contract, not by a retry counter: each re-ask
    covers strictly fewer clause indices than the call that failed, so at most
    `2 * n - 1` issue for an n-clause contract, and shrinking stops at one per call.

    `clauses` is `[{clause, verdict}]` after `parse_review`'s downgrades, one
    per clause the grader judged, and `[]` whenever it did not grade. It rides
    onto the `vault_land` event because it is the only verdict a vault item's
    landing has when the implement turn dies at its budget: #575 landed its
    fix at 21:25Z, every review graded all five clauses met, and the item was
    re-offered for a test file because nothing read those verdicts.

    A clause about the landing itself is returned as `post_landing` whatever the
    grader said, marked `subject: landing`; `vault_round.land()` replaces that
    with its verdict from the sha. Every `skipped` return carries a distinct
    reason string, which `land()` writes to the ledger — #955's merged finding
    was that six different abstentions all arrived as one unlabelled word.

    `attempt` is which grading of this round this is, and the seam decision is
    read from it and from `seams_policy()` like everywhere else that decides one
    (#1868). Before this parameter existed the call was `decide(parsed, [])`, so
    both fell to their defaults and a vault round blocked a testable seam on
    whatever `seams_block` was set to — under the shipped `never`, four rounds
    after that setting landed still carried the blocking spelling, including #1621
    refused on its SECOND attempt, which no policy permits at all. The vault
    surface requires no test suite yet the shared schema still *asks* the grader
    for `seams_unverified`, so this route was the only one left that could refuse
    on a seam the operator had ruled non-blocking. `vault_round` passes the count
    it already computes for the ledger row, so the grader's prior-review prompt and
    this decision cannot disagree about which attempt this is.

    Since #3105 the honesty class cannot refuse this surface either. `parse_review`
    records every `test_honesty` entry at `advisory` when called with
    `require_tests=False` as this route calls it, so the only verdict that can
    reach `retry` from here is a clause that is not `met` (or an unsound premise).
    The entry is not dropped: it rides into `findings` as an `advisory …` line, so a
    grader that thinks it spotted something is answered, it just cannot spend one of
    the round's two attempts on a `tests/**` file this surface may not add.
    """
    from scripts.automod import backlog as B, state as S, vault_round as VR
    vault = Path(vault or VR.VAULT)
    # Only a `vault` item's clauses can be satisfied by vault paths. #551 was a
    # `code` item whose round landed a skill and a task file first; grading the
    # whole contract against that half refused it for the code it had not
    # written yet — and would have every time. A `code` or `mixed` item's
    # clauses are the code gate's to judge; the vault half is still validated
    # through the real loaders.
    surface = str((B.confirmed_verdicts(S.LEDGER_PATH).get(int(item_id)) or {}).get("surface") or "")
    if surface and surface != "vault":
        return ("skipped",
                f"surface is {surface}, not vault: the clauses are graded at the code gate", [])
    contract = item_contract(int(item_id))
    if not contract["clauses"]:
        return "skipped", f"item #{item_id} has no acceptance clauses", []
    landing = landing_clause_indices(contract["clauses"])
    # #2263: one generation per slice of the contract, never one generation per
    # contract. `CLAUSES_PER_CALL` is why a 6-clause item is two 3-clause answers
    # rather than one answer that runs past the finalizer's 8192 tokens and
    # records nothing — the failure #2240 capped the leaves of and did not stop.
    # #2341: a slice the generation cannot hold is RE-ASKED smaller, down to one
    # clause per call, before any failure is reported. Reporting the first diverged
    # call instead — which is all this ever did — spends one of the item's two
    # review attempts on a grading that never happened: item #2335 burned both of
    # its attempts on the identical 3-clause chunk (`attempt: 1 kind: incomplete`
    # at 2026-10-07T07:34:24Z, `attempt: 2 kind: diverged` at 07:35:58Z, both
    # counted by `vault_round._vault_review_attempts` against `VAULT_REVIEW_MAX`),
    # which is #2240's "permanently unlandable" shape reborn on the vault route.
    # The re-ask is bounded by the contract, not by a counter: every recursive call
    # covers strictly fewer of its clause indices than the call that failed, so the
    # generations one `grade_vault` issues are at most `2 * n - 1` for an n-clause
    # contract, and shrinking stops at one clause per call.
    n_clauses = len(contract["clauses"])
    answered: list[list[int]] = []          # slices that came back clean, in ask order
    objs: list[dict] = []                   # the answer object for each of those slices
    generations: list[list[int]] = []       # every generation this grading issued
    # #2721: which clause indices were read out of a generation's turn text because its
    # guided restatement was unusable, and the symptom that forced it. A list for the
    # reason as well as the indices so `ask` can set it without a `nonlocal` declaration.
    recovered: list[int] = []
    recovered_reason: list[str] = []

    # #2459: the counts of the MOST RECENT generation. `ask` is the only place a
    # generation happens, it runs sequentially, and it returns the moment one
    # fails — so at the point a failure escapes, this is the failing generation's
    # own spend and never a sum over the re-asks that preceded it.
    last_usage: dict = {}

    def verdict(kind: str, why: str,
                clauses: list[dict] | None = None) -> tuple[str, str, list[dict]]:
        """Build a return value, recording the failing generation's counts (#2459).

        Only `GRADER_FAILURE_KINDS` are recorded, because those are the rows that
        carry no attribution today: an outage is the transport and gets no counts by
        construction, and a `pass` row's token spend is not the measurement the
        ledger is missing. `usage_out` stays EMPTY otherwise, which is what makes the
        row omit the keys rather than write `None` into an int column.
        """
        if usage_out is not None and kind in GRADER_FAILURE_KINDS:
            usage_out.clear()
            usage_out.update(last_usage)
        rows = (clauses if clauses is not None
                else (_partial_rows() if recovered else []))
        if recovered:
            # The same marker the graded path writes, on the failure rows too: a review
            # that rescued SOME clauses still failed overall, and whoever reads the row
            # has to tell one from the other.
            return kind, (recovered_findings_prefix(
                recovered, "; ".join(recovered_reason)) + why), rows
        return kind, why, rows

    def _partial_rows() -> list[dict]:
        """Rows for whatever the usable slices DID answer, when the grading failed.

        #2721 clause 1: a row reading `clauses: []` while one generation's turn text
        carried a verdict is a row that throws the judgement away twice. These rows come
        from the SAME `merge_grading_chunks` + `parse_review` pair the graded path uses
        ( -- same `n_clauses`, `require_tests=False` and `changed_paths`), so a
        rescued `met` meets the path and citation rails rather than a second set of
        them. The list stays EMPTY when nothing usable came back, which is what keeps a
        genuinely ungraded review's row byte-identical to the shipped one. The
        `post_landing` rewrite and the waived-rail notes the graded path adds are
        deliberately not applied: a refused review records what was read, it does not
        certify a clause."""
        if not objs:
            return []
        merged, _why = merge_grading_chunks(answered, objs)
        if not isinstance(merged, dict) or not merged.get("clauses"):
            return []
        try:
            parsed = parse_review(merged, worktree=vault, changed_tests=[],
                                  n_clauses=n_clauses, require_tests=False,
                                  changed_paths=list(paths))
        except Exception:  # noqa: BLE001  (a refusal row must not fail on its own rows)
            return []
        if not isinstance(parsed, dict) or not parsed.get("clauses"):
            return []
        graded = {c["clause"]: c["verdict"] for c in parsed["clauses"]}
        # Only clauses the merged object ACTUALLY answered become rows. `parse_review` pads
        # a clause no slice answered with a downgrade of its own, and that padding is not a
        # verdict this review earned: `ungraded` is the honest word for it, and it is what
        # keeps a rescued 1-of-5 reading as 1-of-5 rather than as 5 graded clauses.
        answered_idx = {c["clause"] for c in merged["clauses"]
                        if isinstance(c, dict) and isinstance(c.get("clause"), int)}
        return [{"clause": i,
                 "verdict": graded.get(i, "ungraded") if i in answered_idx else "ungraded",
                 **({"recovered": True} if i in recovered else {})}
                for i in range(1, n_clauses + 1)]

    def ask(chunk: list[int]) -> tuple[dict | None, list[int], tuple[str, str] | None]:
        """One generation over `chunk`: its answer, the clause indices it earned,
        and the failure it produced (`None` when there was none).

        #2721 adds one step: when the guided restatement is unusable — diverged past its
        token cap, `incomplete` against this chunk, or an answer that is not JSON at all —
        the generation's own turn text is read for the verdict object it already contained
        (`recover_grading_from_turn_text`), an outage included — `grader_outage` keys on
        the SHAPE of the error, and a timeout that fired after the turn had written its
        object left that object readable. An outage that delivered nothing readable still
        reports the outage kind with no clause rows, so #2421's streak is unchanged.
        """
        generations.append(list(chunk))
        prompt = build_vault_prompt(contract=contract, paths=paths, diff=diff, vault=vault,
                                    landing_clauses=[i for i in landing if i in chunk],
                                    clause_indices=chunk)
        res = run_grader(prompt=prompt, item_id=int(item_id), round_id="vault",
                         backend=backend, sessions_dir=sessions_dir, timeout=timeout,
                         model=model)
        # Refreshed for EVERY generation this call issues, from the `done` frame it
        # reached (#2459). A transport failure yields an empty dict, so the slot goes
        # EMPTY rather than keeping an earlier generation's numbers — and a failure
        # with no frame at all is what makes the ledger row omit the keys.
        last_usage.clear()
        last_usage.update(finalizer_usage(res))
        failure: "tuple[str, str] | None" = None
        obj: dict = {}
        if not res["ok"]:
            if generation_diverged(res.get("error")):
                # Not `skipped`. A diverged grading is this item's named failure,
                # and `vault_round.land` writes it `blocking: true` so a second
                # one refuses the land rather than committing a verdict-less row —
                # but only once `answer` has tried a smaller call for it. #2721:
                # the kind survives only if the turn text holds no verdict object.
                failure = (GRADER_DIVERGED,
                           f"grader generation diverged answering clause(s) "
                           f"{_idx_text(chunk)} ({_per_call_phrase(len(chunk))}): "
                           f"{res.get('error')}")
            elif grader_outage(res.get("error")):
                # Checked AFTER divergence and BEFORE the catch-all below, so the only
                # rows this can change are the ones that today collapse into
                # `skipped`: #2341's post-shrink divergence rail and #955's six
                # labelled abstentions are untouched by this branch. The incident
                # row reads `finalizer failed: ReadTimeout: ` — a transport name with
                # no judgement attached to it, which is what the classifier keys on.
                #
                # #2721 moved this off the early return. The reasoning for that return —
                # "an outage never delivered a turn, so there is no turn text" — is true of
                # a completion that never arrived and false of every outage: `grader_outage`
                # keys on the SHAPE of the error, and a `ReadTimeout` that fired AFTER the
                # turn had written its verdict object left that object in the session file
                # exactly as a divergence does. An unreadable outage still reports the
                # identical kind, text and empty clause list, because `failure` is left
                # untouched whenever recovery finds nothing — which is what keeps #2421's
                # streak and the abstention that ends it counting what they counted before.
                failure = (GRADER_OUTAGE,
                           f"grader unreachable answering clause(s) "
                           f"{_idx_text(chunk)} ({_per_call_phrase(len(chunk))}): "
                           f"{res.get('error')}")
            # #2721's second symptom is here rather than a bare return: #2720's attempt 2
            # reached this arm with `output is not JSON ('')` and a parseable object sat in
            # that turn's text the whole time. The wording is untouched for the case where
            # recovery finds nothing, so #955's six labelled abstentions still read as they
            # did — see the test that pins the empty-completion row.
            else:
                failure = ("skipped", f"grader did not answer: {res.get('error')}")
        else:
            cand = res["structured"] if isinstance(res["structured"], dict) else {}
            if str(cand.get("premise") or "").strip().lower() in ("sound", "unsound"):
                obj = cand
            else:
                # #955's six wordings stay six wordings: an object that is not a
                # review at all is a different abstention from a review that left a
                # clause out, and collapsing them is what that test exists to stop.
                failure = ("skipped", "grader returned an unusable object")

        # A REPEAT is not an ungraded clause (#2442). The grader answers one index
        # once per subject, which is what a clause spanning two files asks for; the
        # entries are AND-ed by `merge_grading_chunks`. Only a MISSING index is a call
        # that did not grade, and that arm is unchanged: its indices stay out of `ok`
        # so `answer` re-asks exactly them at a smaller size.
        missing = clause_answer_gaps(chunk, obj)[0] if obj else list(chunk)
        if missing:
            rec = recover_grading_from_turn_text(
                res.get("text"), chunk, only=(missing if obj else None))
            if rec is not None:
                # Narrowed to the missing indices, so a clause the guided decoder DID
                # transcribe is never re-graded by the rescue.
                obj = {**obj,
                       "premise": obj.get("premise") or rec["premise"],
                       "clauses": [*(obj.get("clauses") or []), *rec["clauses"]]}
                recovered.extend(int(e["clause"]) for e in rec["clauses"])
                why = _generation_restatement_failed(res.get("error"))
                if why and why not in recovered_reason:
                    recovered_reason.append(why)
                failure = None
        if failure is not None:
            return None, [], failure
        missing, _repeated = clause_answer_gaps(chunk, obj)
        ok = [i for i in chunk if i not in set(missing)]
        if missing:
            return obj, ok, (GRADER_INCOMPLETE,
                             "no verdict for clause(s) " + _idx_text(missing)
                             + f" in the answer for clause(s) {_idx_text(chunk)}"
                             + f" ({_per_call_phrase(len(chunk))})")
        return obj, list(chunk), None

    def answer(chunk: list[int]) -> tuple[str, str] | None:
        """Grade `chunk`, re-asking what it could not answer at a smaller size.

        `None` once every index is answered; the `(kind, why)` of the failure that
        survived shrinking otherwise. A `skipped` is returned at once and never
        shrinks: a backend that 503s says nothing about the contract's size, and
        issuing more generations against it is #955's unlabelled abstention repeated
        N times over. A `grader_outage` is returned at once for the same reason
        (#2421) — shrinking exists to fit an answer inside the finalizer's token
        budget, and no chunk size recovers a completion the backend never
        delivered; re-asking a timeout only re-bills it. A partially answered call
        KEEPS its verdicts — #2335's first
        grading earned clause 1 of three and that verdict was thrown away, which is
        both a lost grade and a re-ask that re-bills a clause already graded.
        """
        obj, ok, failure = ask(chunk)
        if failure is not None and failure[0] in ("skipped", GRADER_OUTAGE):
            return failure
        if obj is not None and ok:
            answered.append(list(ok))
            objs.append(obj)
        if failure is None:
            return None
        remaining = [i for i in chunk if i not in set(ok)]
        # Half the clauses PER CALL of the slice that failed, floored at one: a
        # 3-clause slice comes back as three single-clause asks, a 6-clause one as
        # three pairs. Floor-halving of the FAILED slice's size (not of the
        # remaining count) is what makes each re-ask strictly smaller than the call
        # it replaces, which is the only reason a second generation is worth
        # billing: #2240 capped what the schema ADMITS, #2263's `CLAUSES_PER_CALL`
        # bounded the PLANNED call, and item #2335 still diverged at 3 clauses per
        # call on 2026-10-07T07:35:58Z with clause 1's own fields unclosed at 8192
        # tokens. One clause per call is the last size worth trying, and a slice of
        # one is the fixed point where this returns the failure.
        size = max(1, min(len(chunk) // 2, len(remaining) or 1))
        subs = [remaining[i:i + size] for i in range(0, len(remaining), size)]
        if len(subs) == 1 and subs[0] == list(chunk):
            # One clause per call, and it still failed: shrinking has nothing left
            # to give, so this is the failure `vault_round.land` may record blocking.
            return failure
        for sub in subs:
            sub_failure = answer(sub)
            if sub_failure is not None:
                # The trail FIRST, because `vault_round.land` truncates this to 800
                # characters for the refusal and the divergence error behind it runs
                # to several hundred: the clause indices left ungraded and the
                # per-call size reached have to survive that cut.
                return (sub_failure[0],
                        f"[clause(s) {_idx_text(chunk)} asked at "
                        f"{_per_call_phrase(len(chunk))} shrank to "
                        f"{_per_call_phrase(size)}] {sub_failure[1]}")
        return None

    for planned in clause_chunks(n_clauses):
        failure = answer(planned)
        if failure is not None:
            kind, why = failure
            if len(generations) > 1:
                # How many generations it took to fail, so the ledger row says
                # whether shrinking was tried at all: `grep -c "grading generations
                # issued"` over the `vault_review` rows is what separates "the
                # shrink did not help" from "the shrink never ran", which is the
                # measurement #2341 leaves owed.
                why = f"{why} [{len(generations)} grading generations issued]"
            # The LAST generation IS the failing one, so this is where its counts go
            # (#2459): `ask` refreshed the slot on that generation and nothing has
            # run since, which is what makes this the failing generation and not a
            # sum across the re-asks that preceded it.
            return verdict(kind, why)
    merged, why = merge_grading_chunks(answered, objs)
    if merged is None:
        # Unreachable while every slice was gap-checked by the same helper the merge
        # applies — kept because the merge is the single reader of a grading, and a
        # future caller that appends without checking must not land a partial
        # contract. `tests/test_automod_review.py::
        # test_merge_grading_chunks_is_the_single_reader_of_both_sides` pins the
        # check itself.
        return verdict(GRADER_INCOMPLETE,
                       f"grader returned no verdict for every clause: {why}")
    # `paths` IS the lander's list — `vault_round._vault_review` passes `land()`'s own
    # normalised argument — and it is the only witness a deletion clause has: the file it
    # cites is off disk because this very edit is removing it. Left at `parse_review`'s
    # default `()`, `evidence_of_absence`'s changed-and-gone arm was unreachable on this
    # surface while `gate.py` and `review_tools.py` both pass the list, and #2038 spent
    # both attempts on clauses [1,2] downgraded for citing paths its own `paths` array
    # carried. See tests/fixtures/promotions_vault_review_rows_2026-10-01-item2038.jsonl.
    parsed = parse_review(merged, worktree=vault, changed_tests=[],
                          n_clauses=len(contract["clauses"]), require_tests=False,
                          changed_paths=list(paths))
    if parsed is None:
        return "skipped", "grader returned an unusable object", []
    # A landing clause is graded by the caller from the sha, never here — in
    # either direction. The grader cannot have verified it (the commit is what a
    # pass produces), so `met` would be a claim about input it never had, and
    # `unmet` refuses a round whose only defect is the ordering. #955 is the
    # latter; a `met` here would be the former, the same class.
    for c in parsed["clauses"]:
        if c["clause"] in landing and c["verdict"] != "post_landing":
            c["downgraded"] = [f"graded by the landing, not by this review: {c['verdict']}"]
            c["verdict"] = "post_landing"
    # The one configured measurement of seam severity, and this round's real
    # attempt — the same two arguments `gate.py` passes at its own rung
    # (`RV.decide(..., attempt=attempt, policy=RV.seams_policy())`). Hard-coding
    # either here would let a vault round refuse on a setting the operator has
    # already overridden, which is what #1868 spent #1621's attempts on.
    kind, findings = decide(parsed, [], attempt=attempt, policy=seams_policy())
    graded = {c["clause"]: c["verdict"] for c in parsed["clauses"]}
    # Which clauses stood on a waived rail. A `met` is one word whether it was
    # earned by a file on disk or by the absence of one, and on the vault surface
    # the `vault_land` row is the only record the landing has — #2038's two graded
    # attempts are readable only because the refusal text named the rail. So the
    # waiver rides out with the verdict instead of dying in `parsed`.
    waived = {c["clause"]: c["accepted"] for c in parsed["clauses"] if c.get("accepted")}
    # And so do the answers a conjunctive clause was AND-ed from (#2442). Without this
    # the ledger row would say `clause 5: unmet` for a clause the grader answered twice,
    # and a reader could not tell "one subject failed" from "both did" — which is the
    # distinction that decides whether to edit one runbook or both.
    subs = {c["clause"]: c["sub_verdicts"] for c in parsed["clauses"]
            if isinstance(c.get("sub_verdicts"), list)}
    # #2721: the row must be able to say WHICH verdicts came from the guided decoder and
    # which had to be read out of a generation's own turn text. Prefixed on the FIRST
    # finding rather than appended as a new entry, because `vault_round.land` adds the
    # shrink note to `findings[0]` and a tag that arrives second would be written over the
    # one that survived. Unset when no restatement failed, so a grading the decoder
    # produced reads exactly as it did before this change.
    if recovered:
        findings = recovered_findings_prefix(
            recovered, "; ".join(recovered_reason)) + (findings or "")
    # One row per clause of the contract as it stood when graded, so a reader
    # needs no second lookup of a contract that may have changed since; a
    # clause the grader never reached is `ungraded`, which is not `met`. A
    # landing clause is marked `subject: landing` so `vault_round.land()` knows
    # which verdicts to overwrite with the one it derives from the sha.
    return kind, findings, [{"clause": i, "verdict": graded.get(i, "ungraded"),
                             **({"subject": "landing"} if i in landing else {}),
                             **({"accepted": waived[i]} if i in waived else {}),
                             **({"sub_verdicts": subs[i]} if i in subs else {})}
                            for i in range(1, len(contract["clauses"]) + 1)]


# How long `run_grader` will wait out a backend that is not answering yet.
# 420s = the landing drain's 180s TTL plus a supervisord restart with margin.
# The case this exists for: round 866-a's grader hit a 503 because ANOTHER
# round was landing at that moment, the rung recorded `external`, and the
# turn ended without ever re-gating — reaped 30 minutes later, one attempt
# spent on a collision with a sibling. This constant is the setting: the
# `automod.review.unavailable_wait_s` key config.yaml carried was read by
# nothing and was deleted on 2026-09-24.
DEFAULT_UNAVAILABLE_WAIT_S = 420.0
_RETRY_BACKOFF_S = (15.0, 30.0, 60.0)
_RETRY_AFTER_CAP_S = 60.0


def _retry_delay(error: str, attempt: int) -> float:
    """How long to wait before re-POSTing, from the server's own hint."""
    m = re.search(r"retry in (\d+)\s*s", error or "", re.I)
    if m:
        try:
            return min(float(m.group(1)), _RETRY_AFTER_CAP_S)
        except ValueError:
            pass
    return _RETRY_BACKOFF_S[min(attempt, len(_RETRY_BACKOFF_S) - 1)]


def _is_unavailable(error: str) -> bool:
    """A backend that is not up YET, as opposed to one that refused this."""
    e = (error or "").lower()
    return ("http 503" in e or "connection refused" in e
            or "connectionrefused" in e or "remotedisconnected" in e
            or "is landing a code update" in e)


def run_grader(*, prompt: str, item_id: int, round_id: str, backend: str | None = None,
               sessions_dir: Path | None = None, timeout: float = REVIEW_TIMEOUT_S,
               model: str = "primary", max_turns: int = REVIEW_MAX_TURNS,
               unavailable_wait_s: float = DEFAULT_UNAVAILABLE_WAIT_S,
               final_schema: dict | None = None,
               final_schema_prompt: str = "",
               on_session=None, late_wait_s: float | None = None,
               cancel_on_timeout: bool = True) -> dict:
    """POST one grading turn to the live backend and collect its `done`.

    **A client timeout is not the end of the grade** (2026-12-24). The clock is
    checked by `_grade_once` independently of SSE traffic — a grader inside a
    long Bash call sends no bytes — and when it runs out the turn is still
    running on the backend, which does not cancel a turn its client left. So the
    grader's session file is read for its final row for up to `late_wait_s`
    (`automod.review.late_verdict_wait_s`, default `LATE_VERDICT_WAIT_S`) before
    the timeout stands; a verdict found there is the answer, and the report
    says so under `late_verdict`. A timeout that stands carries
    `blocker_kind: grader_timeout`, and (unless `cancel_on_timeout` is False, as
    for a prefetch) its turn is cancelled best effort so it does not go on
    running tests in a checkout the gate is about to drop.

    `final_schema` defaults to `REVIEW_SCHEMA`, the full clause-by-clause
    review; the confirm reader of #1903 passes `CONFIRM_SCHEMA` instead, the
    one-question shape, and gets the same retry-an-unavailable-backend
    behaviour for it. A turn that costs a `retire`/`uphold` vote should not
    buy a different transport than a turn that grades a diff.

    **Retries an unavailable backend, and only before the stream opens.** A
    503 or a refused connection *before any event was yielded* means the
    grader never started — another round's landing is restarting the backend,
    and waiting is exactly right. Once events have arrived, a failure is a
    failure: re-POSTing would run a second grading turn whose cost the round
    pays and whose verdict duplicates a judgment already partly made.

    The session id is reused across attempts so the retries read as one
    grading of one commit rather than as three.

    **Refuses while a person holds the machine** (#4562). A mission-control pause
    is a watermark on pool claims, and this function does not claim from the pool:
    it posts its own turn. Checked here, before the session is minted, because this
    is the one dispatch every route reaches — a round's grade, `grade_vault`, and
    the offline calibration backfill all come through — so one call site covers 46
    sessions' worth of fleet, and a refused dispatch mints nothing. The refusal is
    a return value, never a raise: `run_grader` has no exception path today and a
    grader that throws would take the rung with it. Both outcomes are booked in the
    dispatch store (`record_review_run`).
    """
    started = datetime.now(timezone.utc)
    kind = review_route(round_id)
    holder = operator_hold_armed()
    if holder:
        refused = {"ok": False, "structured": None, "structured_error": "",
                   "text": "", "stop_reason": None, "session_id": "",
                   "duration_s": 0.0, "retries": 0, "waited_s": 0.0,
                   "operator_hold": holder,
                   "error": f"{OPERATOR_HOLD_ERROR} (holder {holder})"}
        record_review_run(kind=kind, status=review_run_status(refused), started=started,
                          round_id=round_id, item_id=item_id, error=refused["error"])
        return refused
    backend = (backend or backend_url()).rstrip("/")
    # The live backend grades, so the session goes in the live data root, whatever
    # tree or LLOYD_DATA this process runs under.
    from app.paths import production_data_root
    sessions_dir = Path(sessions_dir or (production_data_root() / "sessions"))
    session_id = write_session(sessions_dir, item_id=item_id, round_id=round_id, model=model)
    if on_session is not None:
        try:
            on_session(session_id)
        except Exception:  # noqa: BLE001 — a callback never costs the grade
            pass
    report: dict = {"ok": False, "error": "", "session_id": session_id, "structured": None,
                    "structured_error": "", "text": "", "stop_reason": None, "duration_s": 0.0,
                    "retries": 0, "waited_s": 0.0, "sessions_dir": str(sessions_dir)}
    late_wait = late_verdict_wait_s() if late_wait_s is None else max(0.0, float(late_wait_s))
    overall_started = time.time()
    attempt = 0
    stream = None
    while True:
        stream = _grade_once(report, backend=backend, payload_prompt=prompt,
                             session_id=session_id, timeout=timeout, model=model,
                             max_turns=max_turns, final_schema=final_schema,
                             final_schema_prompt=final_schema_prompt,
                             read_grace_s=late_wait)
        if report["ok"] or not _is_unavailable(report["error"]):
            break
        if report.get("saw_event"):
            # Mid-stream. Never retry: the turn ran and cost the round.
            break
        waited = report["waited_s"]
        delay = _retry_delay(report["error"], attempt)
        if waited + delay > unavailable_wait_s:
            report["error"] = (
                f"{report['error']} (backend still unavailable after "
                f"{waited:.0f}s of {unavailable_wait_s:.0f}s)")
            break
        time.sleep(delay)
        report["waited_s"] = round(waited + delay, 1)
        report["retries"] += 1
        attempt += 1
        report["error"] = ""
    if not report["ok"] and is_grader_timeout(report["error"]):
        report["blocker_kind"] = BLOCKER_GRADER_TIMEOUT
        if late_wait > 0:
            await_late_verdict(report, sessions_dir=sessions_dir, budget_s=late_wait,
                               stream=stream)
        if not report["ok"] and cancel_on_timeout:
            # Nothing will read this turn now, and the gate drops its checkout
            # next: stop it rather than let it go on running tests there. A
            # prefetch passes False: its checkout lives until the rung joins it,
            # and the join reads the session once more (`gate._prefetch_failure`).
            try:
                cancel_grader(session_id, backend=backend)
            except Exception:  # noqa: BLE001 — best effort, as cancel_grader itself is
                pass
    report["duration_s"] = round(time.time() - overall_started, 1)
    # The other half of #4562: a review that ran is as countable as one that was
    # held. Status is read off the same report the caller sees, so the row cannot
    # disagree with the outcome — a `timed out` error books `timeout`, a transport
    # error books `failed`, and only an `ok` answer books `success`.
    record_review_run(kind=kind, status=review_run_status(report), started=started,
                      round_id=round_id, item_id=item_id, session_id=session_id,
                      error=str(report.get("error") or ""))
    return report


def _grade_once(report: dict, *, backend: str, payload_prompt: str, session_id: str,
                timeout: float, model: str, max_turns: int,
                final_schema: dict | None = None,
                final_schema_prompt: str = "",
                read_grace_s: float = 0.0) -> "_StreamWatch":
    """One POST. Fills `report` in place; never raises.

    The stream is read on a daemon thread and the clock is kept here, so the
    timeout fires at `timeout` whether or not the backend is sending anything —
    it used to be checked only when the next SSE event arrived, and a grader
    inside a 600 s Bash call sends none (17 of last week's 28 timeouts read
    `review exceeded`, 11 more were the socket giving up at the same 600 s).
    The socket itself waits `timeout + read_grace_s`, so the reader can still
    take the `done` frame while `await_late_verdict` watches the session file.
    Returns the watch, which that function reads.
    """
    prompt = payload_prompt
    report["error"] = ""
    report["saw_event"] = False
    payload = {
        "session_id": session_id, "text": prompt, "model": model,
        "priority": 1, "max_turns": int(max_turns),
        # `worker:` + the registry's source name, so the authority scope this
        # turn asks for and the `source` its session record carries cannot be
        # named differently. Pinned by `tests/test_session_platform_checks.py::
        # test_the_grader_posts_the_scope_its_session_source_names`.
        "grant_scope": f"worker:{AUTOMOD_REVIEW}",
        "extra_disallowed": list(REVIEW_DENY),
        "deadline_seconds": float(timeout),
        "final_schema": final_schema or REVIEW_SCHEMA,
        "final_schema_prompt": (final_schema_prompt or
            "Restate your review as one JSON object matching the schema. One entry "
            "per acceptance clause, in order. This is a transcription of what you "
            "found, not a new judgment; a `met` without evidence_path, test_node_id "
            "and how_verified=ran|read will be downgraded."),
    }
    watch = _StreamWatch()
    url = f"{backend}/api/message/stream"

    def _read() -> None:
        try:
            for name, data in _post_stream(url, payload, float(timeout) + float(read_grace_s)):
                watch.saw_event = True
                if name == "error":
                    watch.error = (watch.error + " " + str(data)[:300]).strip()
                elif name == "done":
                    watch.done = data if isinstance(data, dict) else {}
                    break
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            watch.error = f"HTTP {e.code}: {body}"
        except Exception as e:  # noqa: BLE001 — the report carries it
            watch.error = f"{type(e).__name__}: {str(e)[:300]}"
        finally:
            watch.finished.set()

    threading.Thread(target=_read, name=f"review-stream-{session_id}", daemon=True).start()
    watch.finished.wait(max(0.0, float(timeout)))
    report["saw_event"] = watch.saw_event
    if watch.finished.is_set():
        report["error"] = watch.error
        if watch.done is not None:
            _apply_done(report, watch.done)
    else:
        report["error"] = f"review exceeded {timeout}s"
    if report["structured"] is None and not report["error"]:
        report["error"] = report["structured_error"] or "turn ended without a structured review"
    report["ok"] = isinstance(report["structured"], dict)
    return watch


class _StreamWatch:
    """What the stream reader thread of one `_grade_once` saw. Written by that
    thread only; read after `finished` is set."""

    def __init__(self) -> None:
        self.finished = threading.Event()
        self.saw_event = False
        self.error = ""
        self.done: dict | None = None


def _apply_done(report: dict, data: dict) -> None:
    """Copy a `done` frame's answer onto `report`."""
    report["text"] = str(data.get("response") or "")
    report["stop_reason"] = data.get("stop_reason")
    report["structured"] = data.get("structured")
    report["structured_error"] = str(data.get("structured_error") or "")
    # #2459: what the restatement cost, so a divergence can be
    # attributed. Copied only when the frame carries the key — a turn
    # with no final schema has none, and `report.get(key)` would then
    # hand a caller a `None` to write into an int column.
    for _key in (FINALIZER_OUTPUT_TOKENS, FINALIZER_REASONING_TOKENS):
        if _key in data:
            report[_key] = data.get(_key)


# ── judging the judge ────────────────────────────────────────────────────

# Roots tried after the worktree misses. A code round's evidence can
# legitimately be a vault file it read — the prompt forbade `~` while the
# parser already accepted it, and five `met`s were downgraded on 2026-09-11
# for paths that were real. This constant is the setting: the
# `automod.review.evidence_roots` key config.yaml carried was read by nothing
# and was deleted on 2026-09-24.
REVIEW_EVIDENCE_ROOTS: tuple[Path, ...] = (Path("~/obsidian").expanduser(),)


def _citation_tokens(text: str) -> list[str]:
    """Every path-shaped token of a citation, in the order the grader wrote it.

    One field carries as many locations as the grader likes:
    `app/x.py:377; tests/test_y.py:534`, `a.md + b.md (…)`. Splitting on
    whitespace, `+` AND `;` is what `evidence_of_absence` already does; this
    function split on the first two only and kept just the head token, so a
    citation whose real path was the SECOND token resolved to nothing while
    the very same string read as an absence to the caller.
    """
    return [t for t in re.split(r"[\s+;]", text) if t.strip()]


def _path_candidates(token: str) -> list[str]:
    """A token, plus that token with a symbol or anchor trimmed off.

    `app/autonomy.py::_pin`, `app/autonomy.py:_pin`, `app/autonomy.py#L377`: the whole
    token is tried first, then the path alone.
    """
    first = token.strip().strip("`'\"()[],;")
    first = re.sub(r":[\d,\-]+$", "", first)
    if not first:
        return []
    candidates = [first]
    for sep in ("::", "#", ":"):
        if sep in first:
            candidates.append(first.split(sep, 1)[0])
    return candidates


def _trim_citation_prefix(text: str) -> str:
    """A cited path with its leading `./` (or `../`) trimmed — a prefix, not a
    character set.

    All five evidence rails used `str.lstrip("./")` for this, and `lstrip`
    takes a SET of characters: `'.gitignore'.lstrip('./')` is `'gitignore'`, a
    file on no disk. So any citation naming a leading-dot file resolved to
    nothing and the caller downgraded a `met` for want of an `evidence_path` —
    which is how item #759's clause 1, a clause ABOUT `.gitignore:33`, could
    not be graded `met` by any round (#1362). Trimming the prefix as a prefix
    keeps every other spelling exactly what lstrip produced, `././x` and
    `../x` included, both of which it also mapped to `x`.

    A dot-only token (`.` or `..`) still yields "" the way lstrip did: it names
    a directory, and "" is what every caller reads as "no evidence".
    """
    while text.startswith("./"):
        text = text[2:]
    while text.startswith("../"):
        text = text[3:]
    return "" if text and set(text) <= {".", "/"} else text


def _resolve_in_worktree(cand: str, worktree: Path) -> str:
    """One candidate path, as a worktree-relative path that exists, or ""."""
    cand = cand.strip("`'\"()[],;")
    if not cand:
        return ""
    if cand.startswith("~") or cand.startswith("/"):
        p = Path(cand).expanduser()
        if p.exists():
            return str(p)
        # An absolute path into a checkout that has since moved (the
        # grader's snapshot is removed after grading): fall back to the
        # worktree-relative tail when it resolves there.
        parts = p.parts
        for i in range(1, len(parts)):
            tail = Path(*parts[i:])
            if (worktree / tail).exists():
                return str(tail)
        return ""
    rel = _trim_citation_prefix(cand)
    if not rel:
        return ""
    if (worktree / rel).exists():
        return rel
    # #1252: the checkout used to keep `autonomy.py`, `prompt_builder.py` and
    # other modules at the REPO ROOT, while the grader's mental model is a
    # package — so it wrote the true module as `app/autonomy.py`. The claim
    # was accurate and the path was not, and that is how four mutation-verified
    # `met`s were downgraded on 2026-09-19 (#832). Those modules live in `app/`
    # now, so the grader's guess is simply right; this fallback stays for a
    # citation of any other file by a wrong leading segment. Retry with the leading
    # segment stripped, but only HERE, after the path as written missed, and
    # only ONE segment deep: a citation that exists as written still wins, so
    # `app/x.py` keeps resolving to `app/x.py` wherever both exist, and a
    # fabricated `app/nonexistent/thing.py` still resolves to nothing.
    parts = Path(rel).parts
    if len(parts) > 1 and (worktree / Path(*parts[1:])).exists():
        return str(Path(*parts[1:]))
    return ""


def normalize_evidence_path(raw: str, worktree: Path,
                            roots: tuple[Path, ...] | None = None) -> str:
    """The grader's `evidence_path` as a path that exists, or "".

    The schema asks for a bare worktree-relative file and the grader writes
    `app/x.py:164`, `scripts/a.py:224,253,201-214`, `~/obsidian/lloyd/SOUL.md
    + ~/obsidian/…/audit.md (…)` — every one of the first four backfill rows
    had a `met` downgraded for a path that was real. Each `;`/space/`+`
    separated token is tried in the order it was written and the first one
    that exists wins; a `:lines` suffix and a `::symbol`/`#anchor`/`:symbol`
    tail are dropped; `~` and absolute paths are accepted when they exist (a
    code round's evidence can legitimately be a vault file it read); a
    relative path is resolved against the worktree, and a root-level module
    mis-cited under a package dir that does not exist resolves to the root
    (see `_resolve_in_worktree`).
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    worktree = Path(worktree)
    tokens = _citation_tokens(text)
    for token in tokens:
        for cand in _path_candidates(token):
            got = _resolve_in_worktree(cand, worktree)
            if got:
                return got
    # Not in the worktree. A vault-relative path (`lloyd/SOUL.md`,
    # `backlog/544-x.md`) is a real place the grader can have read from.
    for root in (REVIEW_EVIDENCE_ROOTS if roots is None else roots):
        for token in tokens:
            for cand in _path_candidates(token):
                rel = _trim_citation_prefix(cand.strip("`\'\"()[],;"))
                if rel and (Path(root) / rel).exists():
                    return str(Path(root) / rel)
    return ""


def evidence_line_past_eof(path: str, line: int, worktree: Path) -> int | None:
    """The cited file's line count when `line` points past its end, else None.

    The path rail resolves a cited FILE and, until #1254, nothing bounded the
    cited LINE: 23 `met` clauses across 15 rounds cited a line past EOF of the
    commit being graded (`tests/integration/fixture_iv_loop_turn.py:1007` in a
    52-line file) and every one passed as support. A line number is the same
    claim as the path, one level finer, and is held to the same standard.

    Only a file inside the worktree is counted: the worktree is the detached
    checkout of the commit under review, so its line count IS the count at the
    graded head, while a vault path is live and shared and a line into it is
    not a claim about the commit. A file that cannot be read returns None: a
    rail that cannot read its input must not invent a miss.
    """
    if not path or line <= 0:
        return None
    try:
        root = Path(worktree).resolve()
        target = Path(path)
        if not target.is_absolute():
            target = root / target
        target = target.resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        count = len(target.read_bytes().splitlines())
    except (OSError, ValueError):
        return None
    return count if line > count else None


def worktree_line_count(rel: str, worktree: Path) -> int | None:
    """Lines in a file inside the worktree, or None when it cannot be counted.

    #2083 needs a POSITIVE count, which is why this is a separate function and
    not a second call to `evidence_line_past_eof`: that helper answers None for
    "inside", "unreadable" and "outside the worktree" alike, so reading its None
    as "the line is in range" would rescue a fabricated line on a file the rail
    could not open — the catalogued guard-that-reads-its-own-missing-input shape.
    A number and a "cannot read" are different answers, and only this function
    keeps them apart.

    Same boundary as the rail above: only a file inside the worktree is counted,
    because the worktree is the detached checkout of the commit under review and
    its count IS the count at the graded head.
    """
    if not rel:
        return None
    try:
        root = Path(worktree).resolve()
        target = Path(rel)
        if not target.is_absolute():
            target = root / rel
        target = target.resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        return len(target.read_bytes().splitlines())
    except (OSError, ValueError):
        return None


_LINE_SPEC_RE = re.compile(r":(\d+(?:\s*[-,]\s*\d+)*)$")
# A range wider than this contributes only its endpoints. The bound exists so a
# citation like `x.py:1-999999` cannot turn a fabricated number into an anchor;
# no real citation names a span this long, and the length check in
# `_line_anchor_target` is the guard that actually decides.
_LINE_RANGE_MAX = 2000


def _line_spec_numbers(spec: str) -> set[int]:
    """The line numbers a citation's line spec names: `36`, `36,201`, `201-214`."""
    nums: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part.isdigit():
            if "-" in part:
                lo_s, _, hi_s = part.partition("-")
                if lo_s.strip().isdigit() and hi_s.strip().isdigit():
                    lo, hi = int(lo_s), int(hi_s)
                    if 0 < lo <= hi and hi - lo <= _LINE_RANGE_MAX:
                        nums.update(range(lo, hi + 1))
                    else:
                        nums.update({lo, hi})
            continue
        nums.add(int(part))
    return nums


def _line_anchor_target(raw_path: str, line: int, worktree: Path,
                        touched: set[str]) -> tuple[str, int] | None:
    """The (path, line count) a citation's OWN `:N` anchor binds `line` to, or None.

    #3579. One `evidence_path` field carries as many locations as the grader
    likes, and `evidence_line` is a single number: the rail assumed it describes
    the FIRST path that resolves (`normalize_evidence_path` returns the first
    resolvable token), so a finding citing
    `devset.jsonl (30 rows), labels.py:36, baseline.py:789` with `evidence_line`
    789 was bounded against the 30-line JSONL. The grader had anchored the
    number itself — `:789` sits on `eval/refusal_detour_baseline.py`, which is
    809 lines at that head — and the anchor was discarded, which downgraded a
    correct `met`, voided the whole review as `unreliable`, and could not be
    satisfied by any edit the author could make (#3565's round, twice on one
    head). #2083 widened this for the file `test_node_id` names; this is the
    THIRD path inside the same string, which that rescue cannot reach.

    The honour is POSITIVE, in three parts, all required: the number must appear
    in the token's own line spec (a positional guess about which path came first
    is exactly what is being fixed, so only an explicit anchor binds), that token
    must resolve in the worktree AND name a file this diff changed (a number into
    an untouched file is a claim about a file nobody is grading), and the file
    must positively contain the line (`worktree_line_count`'s None stays None, so
    an unreadable file never rescues anything). A number no path in the string
    anchors, like 9999, returns None and keeps the #1254 rail's teeth.
    """
    if line <= 0:
        return None
    for token in _citation_tokens(str(raw_path or "")):
        tok = token.strip().strip("`'\"()[],;")
        m = _LINE_SPEC_RE.search(tok)
        if not m or line not in _line_spec_numbers(m.group(1)):
            continue
        cands = _path_candidates(tok)
        if not cands:
            continue
        resolved = normalize_evidence_path(cands[0], worktree)
        if not resolved or resolved not in touched:
            continue
        n_lines = worktree_line_count(resolved, worktree)
        if n_lines is not None and 0 < line <= n_lines:
            return resolved, n_lines
    return None


def _changed_paths_admitting(line: int, worktree: Path, touched: set[str],
                             exclude: str) -> list[str]:
    """Changed paths at the graded head long enough to hold `line`, `path` aside.

    Only ever called on the failure path, where reading the changed files is
    cheap against the ~300 s grading turn it replaces: with a mis-bound number
    and no candidates named, the author cannot tell a fabricated line from one
    that belongs to a file the same diff changed, and #3565's round spent three
    gates finding out.
    """
    out: list[str] = []
    for p in sorted(touched):
        if not p or p == exclude:
            continue
        n_lines = worktree_line_count(p, worktree)
        if n_lines is not None and n_lines >= line > 0:
            out.append(f"{p} ({n_lines} lines)")
    return out


_ABSENCE_MARKERS = ("(absent)", "(deleted)", "(removed)")


def evidence_of_absence(raw_path: str, changed_paths=()) -> bool:
    """Whether an `evidence_path` names something the change REMOVED.

    A clause like "the dead report is gone" is satisfied by a file that no
    longer exists, and the path rail — which wants a file on disk — could
    never accept its evidence: #487's clause 1 named the removed vault note
    followed by `(absent); tests/…` and was downgraded for it. Two readings count: the first path token is one the
    diff touched and is not on disk (so the diff deleted it), or the grader
    marked it `(absent)`/`(deleted)`/`(removed)`. Never on its own — the
    caller waives the path rail only when the test-node rail holds.
    """
    text = str(raw_path or "").strip()
    if not text:
        return False
    first = re.split(r"[\s+;]", text, 1)[0].strip().strip("`'\"()[],;")
    first = _trim_citation_prefix(re.sub(r":[\d,\-]+$", "", first).split("::", 1)[0])
    if first and first in set(changed_paths or ()):
        return True
    head = text.split(";", 1)[0].lower()
    return any(m in head for m in _ABSENCE_MARKERS)


#: Paths whose content is *prose about* a citation rather than data the tree
#: publishes. `tests/` and the automod sources are where a fabricated commit gets
#: WRITTEN DOWN: the 2026-09-24 phantom `08a4f4f0` appears at today's HEAD in
#: `scripts/automod/gate.py`, `scripts/automod/review.py` and three test files
#: precisely because those files are the write-up of the review that invented it.
#: A token carried only by them corroborates nothing. Anywhere else, a hex token
#: sitting in the tree is a literal the tree publishes — an eval set's content
#: digest in its manifest (#2486) — and a grader quoting it is quoting data, not
#: claiming an object it read.
_SHA_CONTENT_PROSE_PATHS = ("tests/", "scripts/automod/")


def _tree_carried_tokens(repo: Path, tokens: list[str]) -> set[str]:
    """Which of `tokens` appear verbatim as file content in `repo`'s HEAD tree,
    outside the paths that record citations rather than carry data.

    ONE `git grep -n -o -F` over every candidate at once — timed at 27 ms over the
    whole `~/lloyd` tree for both tokens together, so it does not add a round trip
    per token to a rail that already asks git once per token — parsed off the
    `HEAD:<path>:<line>:<match>` rows `-n -o` prints. `-F` because a bare hex
    string is a literal, never a pattern, and HEAD rather than the working tree
    because the graded tree is what a citation has to be true of.

    A grep that returns nothing answers "carried by nothing" rather than "carried":
    the caller's default is to refuse, so a tree git will not search keeps whatever
    verdict the object lookup gave instead of buying a free escape.
    """
    if not tokens:
        return set()
    want = set(tokens)
    rows = _git(repo, "grep", "-n", "-o", "-F",
                *(a for t in tokens for a in ("-e", t)), "HEAD")
    carried: set[str] = set()
    for row in rows.splitlines():
        # `-n -o` prints `HEAD:<path>:<line>:<matched>`, and the last two fields
        # are a decimal line number and the token itself (a `-F` match is the
        # literal), so splitting from the right is exact even if a path is odd.
        parts = row.split(":")
        if len(parts) < 4 or parts[0] != "HEAD" or not parts[-2].isdigit():
            continue
        tok, path = parts[-1], ":".join(parts[1:-2])
        if tok in want and not path.startswith(_SHA_CONTENT_PROSE_PATHS):
            carried.add(tok)
    return carried


#: Cap on `_round_material`, in characters. It bounds the READ, not the rule: a
#: corpus that stops early can only lose an escape, never invent one, so a round
#: that changes a huge generated file gets the pre-#2492 verdict on a token past
#: the cap — a false refusal at worst, never a false accept. One number serves
#: both jobs: a single file over it is skipped rather than half-read.
_RAIL_CORPUS_CAP_CHARS = 2_000_000


def _round_material(worktree: Path, changed) -> str:
    """The text of every file this round changed, read from the tree the grader
    graded — the material a note quoting hex was actually handed.

    Feeds `unresolved_shas`'s `handed` argument, because of a question the object
    lookup and the tree grep are both blind to: WHOSE token is it. A grader citing
    `0f0f0f0f0f0f` in a round whose own diff writes that literal into a test file
    is quoting the fixture it was shown to grade; a grader citing it in a round
    that never mentions it invented it. `_SHA_CONTENT_PROSE_PATHS` cannot tell the
    two apart — both tokens sit in `tests/` — and a round that IS about phantom
    commits has to be allowed to name them, which is how this rail voided #2492's
    first fix: both `review` events on `SM_20261009_175904` are `ok: False` in
    `promotions.jsonl` (`20261009_111326_review_c638`, `20261009_113400_review_a244`)
    with all four clauses graded `met` and the notes citing `0f0f0f0f0f0f`,
    `a1b2c3d4e5f6` and `16ec1ae14c046c61`.

    Which is also why this is not a wider tree escape, and why the 2026-09-24
    incident stays refused under it on its own facts: on the head that refusal was
    graded against, `08a4f4f0` appeared NOWHERE in the tree — not in that diff, not
    in a docstring, not in a test. It became tree content only afterwards, when the
    incident was written up. The escape keys on what the round published, and that
    round published nothing of the kind.

    Paths are read as given, unreadable ones skipped, in sorted order so the same
    diff always yields the same corpus.
    """
    out: list[str] = []
    total = 0
    for rel in sorted({str(p) for p in changed or ()}):
        try:
            body = (worktree / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(body) > _RAIL_CORPUS_CAP_CHARS:
            continue
        out.append(body)
        total += len(body) + 1
        if total >= _RAIL_CORPUS_CAP_CHARS:
            break
    return "\n".join(out)

def _clause_stated_tokens(tokens: list[str], clause_texts) -> set[str]:
    """Which of `tokens` the grader was handed, verbatim, in its own contract.

    The one corpus the note rail never consulted: `_tree_carried_tokens` reads the
    graded tree and `_round_material` reads the diff, while the clause texts are
    input the grader is shown unasked — `gate.rung_review` builds the prompt out of
    `contract["clauses"]` and hands the same contract object to
    `RV.grade`. So a grader writing "the rail keeps refusing `<token>`" about a
    clause that names `<token>` is quoting its own instructions, and the 2026-10-11
    incident is exactly that: a NON-rail round whose item named a literal as its
    subject had its grading voided for echoing it.

    Substring, matching `_round_material`'s route one line below rather than
    inventing a second notion of "carried by the input". No cap is applied: this is
    a few hundred characters the grader already read, not a corpus read off disk,
    and the cap in `_RAIL_CORPUS_CAP_CHARS` exists to bound an unbounded file read.
    """
    if not tokens or not clause_texts:
        return set()
    stated = "\n".join(str(t) for t in clause_texts)
    return {t for t in tokens if t and t in stated}


def _rail_sha_unresolved(note: str, *, worktree: Path | None,
                         changed_paths=(), repo: Path | None = None,
                         also: "tuple | None" = None,
                         clause_texts=()) -> list[str]:
    """Which commit-ish tokens in a grader's note the rail may hold against it.

    `unresolved_shas` answers from git alone and stays that way
    (`test_the_sha_detector_takes_no_part_in_the_standing_rule` pins it); the three
    other ways a token can be REAL are decided here, in order:

      * `_clause_stated_tokens` — the grader was handed the token itself, in the
        clause texts of the contract it is grading against. Keyed on THAT contract
        and nothing else: a token in no clause of this contract stays refused, which
        is why this is corroborating data rather than a wider escape.

      * `_tree_carried_tokens` — the graded tree publishes it as file content,
        outside the paths that record citations rather than carry data. This is the
        shape `eval/run_memory_eval.py:1925` prints (`set_sha=` plus 16 hex of a
        sha256 over the leg files): `git cat-file` answers fatal, and a grader that
        faithfully reported its own command output was voided for it. The token is
        corroborated, so the review was voided on a grader that lied about nothing.
      * `_round_material` — the round's own diff put it somewhere git never looked,
        which is how a freeze round would quote its own new digest at its review.

    A token that is none of the three is left in the list: `0f0f0f0f0f0f` in a note
    whose contract never named it names no object, no file and no clause, and the
    incident `08a4f4f0` sits in the tree only inside `tests/` and `scripts/automod/`,
    the prose that RECORDS the fabrication. That exclusion is what keeps a second way
    to be corroborated from becoming a way to corroborate anything — and it is why the
    2026-09-24 incident stays refused under this route too: the round that was voided
    for it was graded against a contract about `agent_mcp/facts.py`, which named no
    such commit.

    `clause_texts=()` is the pre-#2567 behaviour byte for byte, which is what lets
    `review_tools.grade_commit` and `grade_vault` keep their present verdicts while
    the live rung opts in.
    """
    tok = unresolved_shas(note, repo, also=also)
    if not tok:
        return []
    stated = _clause_stated_tokens(tok, clause_texts)
    if stated:
        tok = [t for t in tok if t not in stated]
        if not tok:
            return []
    carried = _tree_carried_tokens(worktree,
                                   [t for t in tok if not t.startswith("--")])
    missing = [t for t in tok if t not in carried]
    if not missing:
        return []
    handed = _round_material(worktree, {str(x) for x in (changed_paths or ())})
    return [t for t in missing if t not in handed]


def unresolved_shas(text: str, repo: Path | None,
                    also: tuple[Path, ...] | None = None) -> list[str]:
    """Commit-ish tokens in `text` that neither `repo` nor any git repo among
    `also` (default `REVIEW_EVIDENCE_ROOTS`, the vault) can resolve, at most
    `_SHA_RAIL_MAX_TOKENS` of them.

    The vault counts because a `mixed` round lands vault commits and the
    grader cites them: three of the five "unresolvable" shas that spent
    review attempts on 2026-09-26/27 (7709cf49, e3c415a1, da4d1b42) were
    real vault commits, and the rail asked only `~/lloyd`.

    The grader that refused round `SM_20260924_104307`'s last attempt wrote
    "satisfied by a test in a prior landing (agent_mcp/facts.py:520-540, commit
    08a4f4f0) that I ran and read": `git cat-file -t 08a4f4f0` is
    `fatal: Not a valid object name` in `~/lloyd` and in the vault alike, and
    the cited range is the middle of `_fact_add`'s write path. Nothing
    previously read a sha-shaped token in a note at all, so the refusal carried
    it as fact and spent the attempt.

    `repo=None` returns nothing rather than everything: an unreadable root is
    the catalogued "guard that reads its own missing input" shape, and a rail
    that invents phantom commits is worse than no rail.
    """
    if not text or repo is None:
        return []
    probe = _git(repo, "rev-parse", "--git-dir")
    if not probe.strip():
        return []
    roots = [repo] + [r for r in (REVIEW_EVIDENCE_ROOTS if also is None else also)
                      if r != repo and _git(r, "rev-parse", "--git-dir").strip()]
    out: list[str] = []
    for tok in _SHA_TOKEN_RX.findall(text)[:_SHA_RAIL_MAX_TOKENS]:
        if tok not in out and not any(_git(r, "cat-file", "-t", tok).strip() for r in roots):
            out.append(tok)
    return out


def _test_file_cited(node: str, root: Path | None = None) -> str:
    """The file a `test_node_id` claims to point at, "" when it names none.

    Only the file-shaped spellings count: `tests/ -k foo` and `pytest tests/`
    are suite-level runs the grader is entitled to cite (see `_node_rail`), and
    reading their first word as a path would invent a phantom for an honest
    answer.
    """
    if not node:
        return ""
    first = (node.split("::", 1)[0].strip().split() or [""])[0]
    cand = _trim_citation_prefix(first.strip("`'\"()[],;"))
    if TP.is_test_file(cand, root):
        return cand
    return ""


#: A bare pytest function name: `test_the_sidecar_is_keyed_by_session_id` with no
#: file in front of it and no `::` anywhere. The grader is licensed to write one:
#: `REVIEW_SCHEMA`'s `test_node_id` description asks for "the pytest node id that
#: exercises THIS clause's breaking input, in a test file this diff changed" and
#: never says the answer has to be spelled `path::name`.
_BARE_NODE_NAME_RX = re.compile(r"^test_[A-Za-z0-9_]*$")


def _bare_node_target(node: str, *, worktree: Path, changed) -> str:
    """`path::name` when `node` is a bare test function name that exactly one test
    file in `changed` defines at module level; `node` unchanged in every other case.

    #2177. On round SM_20261004_084454 the review rung graded all six clauses
    `met` and then downgraded every one of them `test_node_id not in a test file
    this diff changed`, while that diff's own `--stat` shows
    `tests/test_compaction.py | 338 ++++++++` and every node id the grader emitted
    is a function defined in that file. The reason is the citation's SHAPE, not the
    path set: `_node_rail` reads the text before `::` as a path, so a bare name is
    never a member of `changed`, and `TP.is_test_path` has no testpath prefix to
    hang it on either — an honest citation of a test this very diff added refused,
    while the same test cited as `tests/test_compaction.py::test_…` holds on sight.
    32 review events across 29 distinct
    rounds carry that reason (`promotions.jsonl`, 2026-09-20 through 2026-10-04),
    and `review_tools.parsed_from_event` already restores `met` for exactly this
    shape on replay, so the live rung and the scorecards disagreed about the same
    clause. This resolves the name instead of scolding the prompt.

    Resolution is by DEFINITION, never by mention: the name must appear as its own
    module-level `def` in the changed test file, so a name the grader only quoted in
    a docstring, an assert message or another test's comment resolves nowhere and
    still refuses. Module level only, because a method's node id is
    `file.py::TestClass::test_x` — a bare method name never WAS that node id, and
    pointing the clause at a test the grader did not run is the failure mode this
    rail exists to catch. A name defined in two changed files resolves nowhere: two
    candidates pin no single test, which is the whole purpose of the node id.
    """
    cand = str(node or "").strip().strip("`'\"()[],; ")
    if not _BARE_NODE_NAME_RX.match(cand):
        return node
    pat = re.compile(r"^(?:async\s+)?def\s+" + re.escape(cand) + r"\s*\(", re.M)
    hits: list[str] = []
    for rel in sorted({str(p) for p in changed}):
        try:
            body = (Path(worktree) / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if pat.search(body):
            hits.append(rel)
    return f"{hits[0]}::{cand}" if len(hits) == 1 else node


#: The head a clause note carries when the thing that stops it closing is not this
#: round's work but the tree it was dispatched at (#3550): every test node the clause
#: cites is in the `tests` rung's own measured `pre_existing_failures` for this round's
#: base, so the rung below has already passed the round over them and the grader cannot
#: refuse the round for citing them. Named in the note rather than silently recorded,
#: because "which clauses did the round not have to satisfy" has to be readable off the
#: entry, not inferred from an absence.
PRE_EXISTING_HEAD = "pre-existing:"
#: The verdict such a clause is recorded with, chosen from the existing vocabulary
#: rather than added to it: `post_landing` is the one entry in `CLAUSE_VERDICTS` that
#: `_grade_entries` does not treat as blocking (#1854/#1645 — a clause owed by a later
#: round stops refusing the round without being called met), and
#: `promoter_io.clauses_from_review` already reports it as "not landed and owed by a
#: later round", which is exactly what a clause this round could not close is. It is NOT
#: `met`: the node is still red and the item is not healed by this round's landing.
PRE_EXISTING_VERDICT = "post_landing"


def _every_cited_node_measured_red(cited, pre_existing_failures, changed_paths) -> bool:
    """True when a clause cites at least one test node and EVERY one is measured red at
    the base IN A FILE THIS DIFF NEVER TOUCHED.

    Per node, not per file (#3550 clause 3): one cited node the `tests` rung did not
    report at the round's base keeps the clause blocking, because that is a node the round
    could have turned green and did not. `_cites_pre_existing` judges ONE citation and asks
    whether it rests on the base; this judges a CLAUSE, which may cite several, and every one
    of them has to be measured red before the clause stops being the round's to close — a
    clause is never excused because one cited node shares a file with a red one. An empty
    citation list is never excused: a clause that cites nothing owes its evidence to the
    rails above, not to the base.

    A cited node inside a file the diff DID change is never excused either, for the mirror
    reason: that file is the round's own work, so a clause resting on a red node in it is a
    clause the round could have closed and left open. That is the #2186 shape
    (`test_a_partial_on_a_cited_red_node_is_not_a_refusal_by_another_name`), which stays
    blocking.
    """
    if not pre_existing_failures or not cited:
        return False
    pre = {str(n) for n in pre_existing_failures}
    touched = {str(p) for p in (changed_paths or [])}
    nodes = [str(n) for n in cited]
    return (all(node in pre for node in nodes)
            and not any(node.split("::", 1)[0] in touched for node in nodes))


def _cites_pre_existing(node: str, pre_existing) -> bool:
    """Whether a `test_node_id` leans on a test that already fails at the round's base,
    judged by what the citation NAMES (#4717).

    A citation carrying `::` names one node, and only that node's own failure is borrowed
    evidence. The `tests` rung passes on such failures since 2026-09-24 — they are not this
    diff's — so a node absent from that list has been measured green by the very rung the
    round is citing, whatever shares its file. Reading a `::` citation as its FILE is what
    refused all five clauses of SM_20261129_235356: the grader called every one `met` on its
    merits, each carried `how_verified: ran`, the `tests` rung of the same report had booked
    that file's red node as #4710's, and each clause came back `partial` with `cites a test
    that fails at base too` — so no node a round authored could back a `met` in the one file
    it had written its tests in.

    A citation with no `::` names no node, and what it claims is the file: a bare
    `tests/test_x.py`, or a suite-level run whose first token is one. A file holding a node
    red at base is red end to end whatever this diff does, so THAT read stays file-wide. A
    bare function name is not such a citation when it can be helped — `_bare_node_target`
    resolves it to `path::name` first (#2177), which is why resolution runs before this veto;
    a name no changed file defines carries no `::` and keeps the file arm, so the narrowing
    does not open #2177 clause 3's hole."""
    if not node or not pre_existing:
        return False
    pre = {str(n) for n in pre_existing}
    cited = node.strip()
    file_part = _trim_citation_prefix((cited.split("::", 1)[0].strip().split() or [""])[0])
    if cited in pre or file_part in pre:
        # The node itself, or the file recorded as failing in its own right (a collection
        # error reaches `pre_existing_failures` as a bare path, and then every node the
        # file could yield is red at base).
        return True
    # Only a citation that names no node borrows its file's colour.
    return "::" not in cited and file_part in {n.split("::", 1)[0] for n in pre}


#: The words a contract uses to say that a file received no edit. Deliberately a
#: closed list of surface forms rather than a notion of "sounds like an absence
#: claim": the rule below fires only beside a named file, so what is being matched
#: is the clause's own claim about THAT file, and an open-ended match would let a
#: positive behavioural clause borrow the waiver by proximity ("the untouched file
#: still passes").
_ABSENCE_CLAIM_MARKERS = ("unchanged", "byte-identical", "byte identical", "unmodified",
                          "not changed", "has not changed", "does not change",
                          "touches no", "untouched", "not edited", "no edit")


def _clause_claims_file_unchanged(node_path: str, clause_texts) -> bool:
    """Whether the graded contract contains a clause that says THAT file is unchanged.

    `clause_texts` is the whole contract's clause list — the same list `gate.rung_review`
    hands the sha rail — so this is a search over the input the grader was shown, not over
    what it wrote. Two conditions, both required: the clause names this exact file (its path
    or its bare filename), and the clause carries one of
    :data:`_ABSENCE_CLAIM_MARKERS`. A clause about a different file cannot hold a citation of
    this one, and a clause about this file that claims behaviour ("the file's tests still
    pass") carries no marker and is judged by the ordinary rail.
    """
    if not node_path or not clause_texts:
        return False
    low, name = node_path.lower(), node_path.rsplit("/", 1)[-1].lower()
    for text in clause_texts:
        t = str(text).lower()
        if (low not in t and name not in t) or not any(m in t for m in _ABSENCE_CLAIM_MARKERS):
            continue
        return True
    return False


def _node_rail(node: str, *, worktree: Path, changed: set[str], how: str,
               tests_passed: bool, pre_existing=frozenset(), clause_texts=()) -> tuple[bool, str]:
    """`(holds, accepted_reason)` for a `met` clause's `test_node_id`.

    A node in a test file this diff changed holds, as it always has. Two more
    shapes hold when the grader RAN them and the gate's own `tests` rung
    passed, because then the suite that contains them is green on this
    commit by measurement, not by the grader's say-so:

    - **a suite-level run** — `tests/ -k autoresearch`, `tests/test_x.py`
      with no `::`. "The pre-existing tests still pass" has no single node,
      and #860's clause 8 was refused three times for writing the only
      honest one.
    - **an existing test outside the diff** — a real `tests/` file this
      round did not touch. A clause the tree already satisfied is pinned by
      the test that already pinned it (#487's clause 4).

    A node that is nothing but a function name — `test_the_sidecar_is_keyed_by_
    session_id`, no path, no `::` — is resolved against the changed test files
    before any of the above by `_bare_node_target`, and then holds on the strength
    of the changed file it is DEFINED in, with that file named under `accepted`.
    It needs no `ran` and no green tests rung because neither does a path-qualified
    node in a changed file: the tests rung ran that whole file. A bare name no
    changed test file defines takes none of these branches and downgrades exactly
    as it did before (#2177).

    The path must be under one of `pytest.ini`'s testpaths and exist: the
    tests rung runs bare `pytest`, so those are what it ran — root `tests/`
    and `app/harness/tests/` alike (#1322). `read` is not enough for either —
    nothing was measured — with one exception, and it is a claim about the diff
    rather than about behaviour: a clause whose own contract text says the cited
    file is unchanged is answered by the diff shape itself, because no test node
    can pin the absence of an edit (#4420, `_clause_claims_file_unchanged`). It is
    a hold like the others and is recorded under `accepted`.

    A citation the pre-existing veto answers True for never holds, whatever `how` says,
    and that veto sits above every hold here including #4420's: it fails at base with the
    diff absent, and the tests rung passed over it, not through it. What it answers True
    for is per citation, not per file (#4717): the node a `path::name` citation names, when
    THAT node is in `pre_existing`, and — for a citation naming no node, a bare file path
    or a suite run — any node in the file it names. So the green node this diff authored
    reaches the changed-file hold even in a file that holds a node the base already reports
    red, while a claim to have RUN such a file still borrows nothing.
    """
    if not node:
        return False, ""
    # Resolve a bare function name to `file::name` BEFORE the pre-existing veto:
    # that veto compares against full `path::name` ids, so an unresolved bare name
    # slips past it and a clause resting on a test that already fails at base would
    # be waved through by the very leniency added here (#2177 clause 3). Since #4717 the
    # comparison is per node, which makes resolving first the ONLY way a bare citation of
    # a red node is caught at all.
    target = _bare_node_target(node, worktree=worktree, changed=changed)
    if _cites_pre_existing(target, pre_existing):
        return False, ""
    file_part = target.split("::", 1)[0].strip()
    if file_part in changed:
        # A resolved bare name is a waiver like the two below: the grader's citation
        # was incomplete and this rail completed it, so name the file it completed
        # into rather than let the clause stand on an invisible decision (#2177
        # clause 1). Nothing else about the changed-file branch changes — a node the
        # tests rung ran, in a file this diff touched.
        return True, ("" if target == node else
                      f"bare node `{node[:80]}` resolved to {file_part}, a test file "
                      "this diff changed")
    node_path = _trim_citation_prefix((file_part.split() or [""])[0])
    if not TP.is_test_path(node_path, worktree):
        return False, ""
    if not (worktree / node_path).exists():
        return False, ""
    if how != "ran" or not tests_passed:
        # #4420: one shape where the diff itself is the measurement. A clause can
        # assert that a test file was NOT edited, and no test node pins the absence
        # of an edit — the file list the gate computed from
        # `git diff --name-only <base>..<head>` is the only measurement that exists
        # for it, and reaching this line means that list does not name the file. The
        # clause's own words have to ask for this (`_clause_claims_file_unchanged`),
        # so a positive behavioural claim read off an untouched file still refuses
        # below exactly as it always did: this is a hold for an honest `read` of an
        # absence claim, not a widening of `read`. It stands beside a green `tests`
        # rung like the two holds above it, so no waiver is ever recorded over a red
        # suite. SM_20261120_102303 clause 5 is the round that wrote the only true
        # sentence it could and was downgraded twice for it, aborting a doc-only
        # change with the doc fix unlanded.
        if tests_passed and _clause_claims_file_unchanged(node_path, clause_texts):
            return True, (f"absence claim: `{node_path}` is outside the diff and the "
                          "graded contract says it is unchanged, so the diff itself "
                          "is the measurement")
        return False, ""
    if "::" not in node:
        return True, f"suite-level run `{node[:120]}` ran and the tests rung passed"
    return True, f"existing test `{node[:120]}` outside the diff ran and the tests rung passed"


# ── the fence/rail conflict ───────────────────────────────────────────────
#
# `preflight` refuses any diff that changes a non-test `.py` while carrying no
# file under a pytest testpath (`scripts/automod/gate.py:3331-3336`): a code
# change with no test in it cannot have pinned a clause. An acceptance clause
# can fence the diff to an explicit path list of exactly that shape — #5246
# clause 3 reads "The diff touches only architecture/memory.md and
# agent_mcp/fact_improvement.py" — and then the two rails of one gate demand
# opposite diffs: obey the fence and `preflight` refuses, carry the third path
# the rail demands and `review` refuses the fence. Rounds SM_20261216_124849
# and SM_20261216_133122 each measured one edge with a whole gate, and the
# second came back `unmet` — the one verdict `automod_amend_clause` will not
# act on, whose gate lives in `scripts/automod/backlog.py` — so the only legal
# move left was abort, and the re-offered item met the identical refusal at a
# third head.
#
# The grader cannot see this even when it is right. Its own definition lists
# `unsatisfiable` as a clause that "contradicts the tree, another clause, or a
# fact you measured", and a gate rail is in none of those three sets, so
# grading the three-path diff `unmet` was correct for THAT diff; only the
# joint shape is dead. Hence the decision lives here, in Python, over the
# clause text: the fence shape is machine-decidable, and both halves are read
# through the same two `testpaths` functions the rail itself calls, so this
# detector cannot drift from the rail it reads and never weakens it.
PIN_RAIL_SITE = "scripts/automod/gate.py:3331"

# The body of a path token: at least one directory and a known source
# extension. A bare `gate.py` with no directory is deliberately not one — half
# the prose in a clause is bare filenames (`review.py`, `gate.json`), and a
# fence that names a file with no directory cannot be checked against
# `testpaths` anyway, so missing it is a false negative on a shape the rail
# meets even less often than a fence does.
_PATH_BODY = (r"[A-Za-z0-9_.+-]+(?:/[A-Za-z0-9_.+-]+)+"
              r"\.(?:py|pyi|md|markdown|rst|txt|json|jsonl|ya?ml|toml|ini|cfg|sql|sh|tsx?|jsx?)")
_PATH_TOKEN_RX = re.compile(rf"(?<![\w./-])({_PATH_BODY})(?![\w-])", re.I)

# The head of a fence: THE diff (definite, because a fence bounds the diff of
# the round reading it — "A round touching only X keeps a per-surface verdict"
# is a sentence about a hypothetical round and is not one), then at most three
# unpunctuated words of verb, then the exhaustiveness word. Requiring the whole
# chain is what separates "The diff touches only A and B" from "the only
# remaining mention in eval/x.py", where `only` belongs to a noun and bounds
# nothing.
_FENCE_HEAD_RX = re.compile(
    r"\b(?:the|this)\s+(?:diff|change|changes|changed|patch|patches|round|edit|edits|edited)\b"
    r"(?:\s+[A-Za-z0-9_:;-]+){0,3}?"
    r"\s+(?:only|exactly|solely|confined\s+to|limited\s+to|restricted\s+to|"
    r"nothing\s+else|nothing\s+but|no\s+other)\b", re.I)

# …and the list starts within 20 characters of that word, with no comma,
# sentence end or slash between: #5246's `only architecture/memory.md and …`
# qualifies, `only remaining 1262 mention in eval/x.py` does not.
_FENCE_TAIL_RX = re.compile(rf"[^,;.!?/]{{0,20}}?(?=[`'\" ]?{_PATH_BODY})")

# A preposition in that gap means the paths after it are the object of a
# phrase, not of the fence: "the change is confined to this one file's
# `description` value" fences a VALUE, and "the only mention in X" mentions a
# location.
_GAP_BANNED_RX = re.compile(r"\b(?:in|of|at|under|within|on|for|from|by|not|no)\b", re.I)

# The list itself: path tokens joined by nothing but `,`, `and`, `or` or `/`.
# Anything else ends it, because a fence enumerates its files and a clause
# that names a path two sentences later is citing evidence, not bounding the
# diff.
_PATH_RUN_RX = re.compile(
    rf"[`'\" ]?{_PATH_BODY}[`'\" ]?(?:\s*(?:,|and|or|&|/)\s*[`'\"]?{_PATH_BODY}[`'\" ]?)*", re.I)

# Clause segments: a new `;` clause or a new dash-led aside starts a new fence
# candidate. The dash matters most — the authoring convention appends the
# pinning test as ` — tests/test_<area>.py`, and reading that path as part of
# the fenced list would report every real fence as satisfiable.
_CLAUSE_SEGMENT_RX = re.compile(r"[;—–\n]")


def fenced_paths(clause: str) -> list[str]:
    """The explicit path list a clause fences the diff to, in order, deduped.

    [] when the clause fences nothing: no definite diff subject, no
    exhaustiveness word after it, no path list immediately after that, or a
    gap whose preposition says the paths belong to a phrase. One clause can
    hold several candidates; the first that names a list is the answer.
    """
    return _fence(clause)[1]


def _fence(clause: str) -> tuple[str, list[str]]:
    """`(segment, list)` for the clause's first fence; `("", [])` for none.

    The segment is kept because the sentence around a fence is evidence about
    the list: "the diff touches only app/writer.py plus those two test files"
    admits a test file the run of paths could not see, and naming one anywhere
    in the same sentence is the author permitting it.
    """
    for seg in _CLAUSE_SEGMENT_RX.split(str(clause or "")):
        for m in _FENCE_HEAD_RX.finditer(seg):
            tail = seg[m.end():]
            gap = _FENCE_TAIL_RX.match(tail)
            if not gap or _GAP_BANNED_RX.search(tail[:gap.end()]):
                continue
            run = _PATH_RUN_RX.match(tail, gap.end())
            if not run:
                continue
            paths = list(dict.fromkeys(p.lstrip("`'\"") for p in
                                       _PATH_TOKEN_RX.findall(tail[:run.end()])))
            if paths:
                return seg, paths
    return "", []


def fence_rail_conflict(clause: str, root: Path | None = None) -> list[str]:
    """The fenced path list when it conflicts with the pin rail; [] otherwise.

    The two booleans are `gate.py:3331-3333`'s, verbatim, evaluated over the
    clause's own list instead of the diff's: a `.py` the suite does not own,
    and no path under any testpath in `pytest.ini`. So a fence whose list
    admits a test file (the rail is satisfiable), a fence over `.md` files only
    (the rail never fires without a code change), and a scope sentence that is
    not an exhaustive list all report no conflict.

    Conservative by construction, which is the only defensible direction: a
    missed fence leaves the round to `abort` exactly as it does today, while a
    false one tells a round its contract is defective and invites an
    amendment the next review will refuse. Two known shapes are therefore
    missed rather than guessed — a fence whose list names a file with no
    directory ("only `gate.py`"), and one that admits a test file in prose in a
    DIFFERENT sentence ("confined to scripts/x.py and that test file; …"),
    which is the single false positive in 16,538 stored clauses.
    """
    seg, paths = _fence(clause)
    if not paths:
        return []
    if not any(p.endswith(".py") and not TP.is_test_file(p, root) for p in paths):
        return []
    if any(TP.is_test_path(p, root) for p in paths):
        return []
    if any(TP.is_test_path(p, root) for p in _PATH_TOKEN_RX.findall(seg)):
        return []
    return paths


def fence_conflict_note(paths: list[str], grader_verdict: str, grader_note: str) -> str:
    """The note that replaces the grader's on a conflicted clause. It carries
    the rail's file and line because that string is what the author pastes into
    `automod_amend_clause`'s reason and what the next reviewer checks the
    amendment against, and it names the satisfiable form because the round has
    to be able to write the amendment from the refusal alone. The grader's own
    note is not carried: its clause-1 verdict is about the diff, and pasting
    prose about a three-path diff onto a verdict about the contract would read
    as a contradiction. The one word it was graded is kept."""
    listed = ", ".join(paths[:4]) + (", …" if len(paths) > 4 else "")
    return _clip(
        f"clause fences the diff to {listed} — a non-test `.py` with no path under a pytest "
        f"testpath, so the pin rail at {PIN_RAIL_SITE} refuses every diff that obeys it: "
        f"unsatisfiable as written, a defect in the contract and not in the diff. Grader's "
        f"word: `{grader_verdict}`. Amend to bound the tests instead: no assertion, tolerance, "
        "regex or expected figure changes in any test file predating the round.",
        CLAUSE_NOTE_MAX)


def apply_fence_rail_conflicts(clauses: list[dict], clause_texts: Sequence[str],
                               *, root: Path | None = None) -> list[int]:
    """Mark every clause whose fence the pin rail refuses, and say what it is.

    Returns the indices it re-verdicted. A clause the predicate fires on is a
    contract defect whatever word the grader printed, so `met`, `partial` and
    `unmet` all become `unsatisfiable` — the one verdict that opens the
    amendment route (`gate.rung_review`'s contract-refusal lane, which spends
    no attempt) instead of walking the round to an abort. `post_landing` stays:
    that verdict says the mechanism is in the diff and the CLAIM waits for
    traffic, and rewriting it would refuse a round for a debt already booked.
    """
    changed: list[int] = []
    for c in clauses:
        idx = c.get("clause")
        if not isinstance(idx, int) or not 1 <= idx <= len(clause_texts):
            continue
        paths = fence_rail_conflict(clause_texts[idx - 1], root)
        if paths and c.get("verdict") in ("met", "partial", "unmet"):
            # Read the grader's word first: the note quotes it, and quoting the
            # word this function is about to write would erase the finding.
            c["note"] = fence_conflict_note(paths, str(c.get("verdict") or ""),
                                            str(c.get("note") or ""))
            c["verdict"] = "unsatisfiable"
            # The blocking flag is computed from the entry's own evidence above,
            # and an entry whose `how_verified` came back `inferred` would sit
            # there non-blocking — leaving a contract with a clause no diff can
            # satisfy free to be ACCEPTED. A contract defect blocks by
            # definition; no honesty field can talk it out of that.
            c["blocking"] = True
            c["fence_rail_conflict"] = paths
            changed.append(idx)
    return changed


def parse_review(obj, *, worktree: Path, changed_tests: list[str],
                 n_clauses: int, require_tests: bool = True,
                 tests_passed: bool = False, changed_paths=(),
                 repo: Path | None = None, added_tests: int = 0,
                 pre_existing_failures=frozenset(), clause_texts=(),
                 node_results: dict | None = None) -> dict | None:
    """The grader's object, validated, with `met` downgraded where the
    evidence does not hold up. None if unusable. `require_tests=False` is
    the vault shape: prose has no pytest node to point at, and — since #3105 —
    a diff with no test in it has no test for the honesty class to judge, so on
    that surface every `test_honesty` entry is recorded at `advisory` severity
    whatever the grader wrote, and `decide` can still only refuse on a clause.

    `tests_passed` is whether the gate's `tests` rung passed on this commit,
    and `changed_paths` the diff's whole file list: together they let a
    suite-level run, an existing test outside the diff, and evidence of a
    deleted file stand as `met` (see `_node_rail`, `evidence_of_absence`).
    Each acceptance is recorded on the clause under `accepted`, the mirror
    of `downgraded`, so a waived rail is visible, not silent. Since #2083 that
    includes a `evidence_line` bounded against the file `test_node_id` names
    rather than the one `evidence_path` names, when that file is in the diff.

    Clause entries that carry no usable 1-based `clause` index at all make the
    whole verdict unreadable rather than unmet: the result then carries
    `clauses_unreadable` = `{"entries": n, "keys": [...]}` naming the keys the
    grader really used, so the rung can fail as its own rail instead of
    refusing a diff no clause was ever graded against. One usable index is
    enough for the key to stay absent — an abstaining clause is still a verdict
    on the change.

    `repo` is the round's repo, asked of every commit the grader cites in a
    note, and `added_tests` the diff's deterministic `def test_` delta; both
    feed `unreliable`, the list of reasons this review cannot be acted on at
    all — a grader whose own evidence is not in the tree it was handed has not
    judged the diff, whichever verdict its finalizer's schema printed.
    Citations are validated on EVERY verdict, not only `met` (see
    `unresolved_shas`).

    One exception, and it is #1755's rule rather than a new idea: when
    `changed_paths` names a module of :data:`CITATION_RAIL_MODULES`, the
    UNRESOLVABLE-COMMIT finding is demoted to advisory per clause
    (`citation_advisory`, which `decide` cannot act on) and explained in the
    returned `citation_note`, instead of voiding the grading. The gate runs the
    LIVE copy of this file, so a round editing the rail is graded by the version
    it replaces, and that version cannot see the rule the round is adding —
    which is how #2492's fix was voided twice for quoting hex its own diff
    added. No other rail is demoted: a `test_node_id` naming a file in no tree
    and an `evidence_path` resolving to nothing are claims about the graded tree
    that this round's edit does not touch, and they keep voiding. The exemption
    is keyed on the diff the gate computed, never on a flag a caller could pass.

    `pre_existing_failures` is the tests rung's list of node ids that fail at
    base too: a `met` whose `test_node_id` NAMES one of them is downgraded to
    `partial`, and so is a citation that names no node at all whose file holds one
    (`_cites_pre_existing`). A `path::node` citation naming a node absent from the
    list is not borrowed evidence, whichever file it lives in (#4717).

    `clause_texts` is the graded contract's own clause texts. It reached only the
    sha rail at first, as the third way a cited commit can be corroborated
    (`_clause_stated_tokens`): a grader quoting a literal its clause named is
    quoting input it was handed, and #2567 is the round that says so. Since #4420 it
    reaches the node rail too, where a clause saying a test file is unchanged is what
    lets a `read` citation of that file stand (`_clause_claims_file_unchanged`). It is the
    whole contract's clause list, not the one clause this entry answers — a note
    freely quotes a different clause than the one it is filed under, and a token the
    grader was plainly handed is corroborated wherever in the contract it came from.
    The node rail is the one place that reads it per clause instead of as one corpus,
    because there the claim being judged belongs to a single clause.
    Default `()`: a caller that passes nothing gets today's verdict unchanged, which
    is why `review_tools.grade_commit` and `grade_vault` need no edit to stay as
    they were.
    """
    if not isinstance(obj, dict):
        return None
    premise = str(obj.get("premise") or "").strip().lower()
    if premise not in PREMISES:
        return None
    worktree = Path(worktree)
    changed = set(changed_tests)
    touched = changed | {str(p) for p in changed_paths or ()}
    # The sha rail's standing rule (#2494), one step from `broken`: which rail
    # modules THIS round edits, read off the paths the gate computed for the diff,
    # never off a caller's flag — a round cannot grant itself the exemption.
    rail_stale = stale_citation_rail(changed_paths)
    rail_demoted = 0
    strict_nodes = require_tests and node_rail_strict()
    clauses: list[dict] = []
    downgraded: list[int] = []
    broken: dict[int, list[str]] = {}
    seen: set[int] = set()
    raw_clauses = obj.get("clauses") if isinstance(obj.get("clauses"), list) else []
    # Group by contract index FIRST, then grade ONE merged verdict per index. The old
    # arm skipped an index it had already read, so a clause answered over two subjects
    # was decided by emission order alone: `met` first silently hid `unmet` second
    # (#2442 clause 2 pins both orders).
    grouped: dict[int, list[dict]] = {}
    for raw in raw_clauses:
        if not isinstance(raw, dict):
            continue
        try:
            idx = int(raw.get("clause") or 0)
        except (TypeError, ValueError):
            continue
        if idx < 1 or idx > max(n_clauses, 1):
            continue
        grouped.setdefault(idx, []).append(raw)
    for idx, repeats in sorted(grouped.items()):
        seen.add(idx)
        raw = merge_clause_verdicts(repeats)
        verdict = str(raw.get("verdict") or "").strip().lower()
        if verdict not in CLAUSE_VERDICTS:
            verdict = "partial"
        raw_path = str(raw.get("evidence_path") or "").strip()
        path = normalize_evidence_path(raw_path, worktree)
        line = (int(raw.get("evidence_line") or 0)
                if str(raw.get("evidence_line") or "0").lstrip("-").isdigit() else 0)
        node = str(raw.get("test_node_id") or "").strip()
        how = str(raw.get("how_verified") or "").strip().lower()
        note = " ".join(str(raw.get("note") or "").split())
        # ── the grader's citations, checked whatever verdict carries them ──
        # The rails existed and were skipped: `_node_rail`'s existence check and
        # `normalize_evidence_path`'s answer were consulted only inside
        # `if verdict == "met":`, and the review that refused a round's last
        # attempt on 2026-09-24 was four `partial`s — the schema-shaped
        # restatement the finalizer emits, not the grading turn, which had
        # returned `approve`. Its evidence named a test file present in no
        # commit, branch or directory on the box and a landing sha that is not
        # an object. A `partial` bought a refusal; a phantom bought nothing.
        unresolved: list[str] = []
        advisory: list[str] = []
        ghost = _test_file_cited(node, worktree)
        if ghost and ghost not in touched and not (worktree / ghost).exists():
            unresolved.append(f"test_node_id names {ghost}, which is not in the tree under "
                              f"review (the diff did not touch it either)")
            broken[idx] = unresolved
        if raw_path and not path and not evidence_of_absence(raw_path, changed_paths):
            unresolved.append(f"evidence_path {raw_path[:120]!r} resolves to nothing in the tree "
                              f"under review")
        # The line is the path's claim one level finer (#1254): a file that
        # resolves passes with any number without this, 19x past EOF included.
        # `evidence_line` describes the file the grader named FIRST; when the
        # rail resolved a later token instead (#1252), the number belongs to
        # another file and bounding it against this one would be a false trip.
        tokens = _citation_tokens(raw_path)
        eof = (evidence_line_past_eof(path, line, worktree)
               if tokens and normalize_evidence_path(tokens[0], worktree) == path else None)
        # #2083: the clause names TWO files — `evidence_path` and the file its own
        # `test_node_id` points into — and the number may belong to either. A grader
        # that cites `tests/test_intel_pipeline_scorer.py:2474` while `evidence_path`
        # holds the fixture that node reads has mispaired its citation, not
        # fabricated support: measured over `promotions.jsonl`, 33 review events
        # across 24 rounds tripped this rail, and 14 of the 22 whose graded head is
        # still a git object had the line inside their own node file — each one a
        # full grading turn (median 271 s) spent before the grader re-anchored.
        # `ghost` is exactly that file (`_test_file_cited`, computed above for the
        # phantom-file check, which is all it was ever used for). Honour the line
        # only when it is POSITIVELY inside that file AND the diff touched it, so
        # the #1254 rail still refuses a number neither file can contain, and a
        # number inside a file this round never changed.
        line_accepted = ""
        # #3579 first, ahead of the node-file rescue: an anchor the grader wrote
        # itself (`baseline.py:789` inside the same field) is its own statement of
        # which file the number describes, which is stronger evidence than any
        # inference from which path happens to be listed first.
        if eof is not None:
            anchored = _line_anchor_target(raw_path, line, worktree, touched)
            if anchored is not None:
                a_path, a_lines = anchored
                line_accepted = (f"evidence_line {line} read against {a_path} "
                                 f"({a_lines} lines at the graded head), the path this "
                                 f"citation anchors it to with `:{line}`")
                eof = None
        if eof is not None and ghost and ghost in touched:
            node_lines = worktree_line_count(ghost, worktree)
            if node_lines is not None and 0 < line <= node_lines:
                line_accepted = (f"evidence_line {line} read against {ghost} "
                                 f"({node_lines} lines at the graded head), the file "
                                 f"test_node_id names")
                eof = None
        # Naming the pair is the whole difference between this detail and a refusal:
        # on SM_20261030_035050 three gate runs could not tell a fabricated number
        # from one belonging to an 809-line file the same diff changed, because the
        # resolved path alone survived into the artifact and the rest of the
        # citation was already discarded. A SEPARATE entry, because #1750's wording
        # is quoted verbatim by other tests and by the ledger: the two lists are
        # joined into the rung detail, so a second entry reaches the reader without
        # rewriting the sentence those pins hold.
        misbound = ""
        if eof is not None:
            admits = _changed_paths_admitting(line, worktree, touched, path)
            if admits:
                misbound = (f"evidence_line {line} is not in {path} ({eof} lines at the "
                            f"graded head); {len(admits)} changed path(s) at the graded "
                            f"head are long enough to hold it: {', '.join(admits)}")
            unresolved.append(f"evidence_line {line} is past EOF of {path} ({eof} lines at the "
                              f"graded head)")
            if misbound:
                unresolved.append(misbound)
        # The sha rail's verdict on THIS note, computed by the detector whether or
        # not this round has the standing to be refused on it — `unresolved_shas`
        # is never told about `changed_paths` (clause 4: the detector stays whole
        # and the caller decides).
        # The three extra routes live in `_rail_sha_unresolved`, which never changes
        # what `unresolved_shas` itself reports: the detector still answers from git
        # alone, and this caller decides what to hold against the grader — including
        # what the grader was itself handed, via `clause_texts` (#2567).
        sha_finding = [f"note cites commit {sha}, which `git cat-file -t` does not resolve "
                       f"in the repo under review"
                       for sha in _rail_sha_unresolved(
                           note, worktree=worktree, changed_paths=changed_paths,
                           repo=repo, clause_texts=clause_texts)]
        if sha_finding:
            if rail_stale:
                # Demoted, not dropped, exactly as #1755 does for a blocking
                # honesty finding: the sentence keeps its own words, gains the
                # reason it cannot refuse, and rides on the clause entry under a
                # key named for its new severity, so `decide` cannot act on it
                # while `gate.json` and the grader still show it. The accepted
                # cost is stated in `citation_standing_note`: this is the one
                # shape where a round editing the rail can pass on a citation no
                # repo resolves, and the record is what makes it visible.
                advisory.extend(f"{s} (advisory: this round edits "
                                f"{', '.join(rail_stale)}, so the live rail that "
                                f"produced this is the version it replaces)"
                                for s in sha_finding)
                rail_demoted += 1
            else:
                unresolved.extend(sha_finding)
                broken[idx] = unresolved
        why: list[str] = []
        if verdict == "post_landing" and not path:
            # A `post_landing` with nothing to point at is a claim about a
            # mechanism nobody has seen. The evidence rail is the whole
            # difference between "in the diff, observable later" and "not
            # done".
            verdict = "partial"
            downgraded.append(idx)
            why.append("post_landing without a pinned mechanism "
                       "(evidence_path missing or not on disk)"
                       + (f" (grader wrote {raw_path[:120]!r})" if raw_path else ""))
        accepted: list[str] = []
        if verdict == "met":
            node_holds, reason = True, ""
            if require_tests:
                node_holds, reason = _node_rail(node, worktree=worktree, changed=changed,
                                                how=how, tests_passed=tests_passed,
                                                pre_existing=pre_existing_failures,
                                                clause_texts=clause_texts)
                # The same resolution the rail just applied, so a bare name that
                # resolves onto a pre-existing failure is reported as resting on that
                # failure and not as a node nobody can find — the two reasons say
                # opposite things about the diff (#2177 clause 3). One function decides
                # both sides, so the verdict and this explanation cannot drift, and a
                # name that resolves onto a GREEN node in a red-leaning file now gets
                # neither reason (#4717).
                if not node_holds and _cites_pre_existing(
                        _bare_node_target(node, worktree=worktree, changed=changed),
                        pre_existing_failures):
                    why.append("test_node_id cites a test that fails at base too "
                               "(pre-existing, not this diff's)")
                elif not node_holds:
                    why.append("test_node_id not in a test file this diff changed")
                elif reason:
                    accepted.append(reason)
                if node_holds and strict_nodes:
                    # Finding 7: the FILE holding is not the NODE existing. Its `def`
                    # at the graded head, and its pass where the rung's per-node
                    # results for that file are in hand (`node_results`).
                    ghosts = undefined_test_nodes(node, worktree=worktree, changed=changed)
                    unpassed = ([] if ghosts else
                                unpassed_test_nodes(node, node_results or {},
                                                    worktree=worktree, changed=changed))
                    if ghosts:
                        why.append(f"test_node_id names {ghosts[0][:160]}, which no `def` "
                                   f"defines at the graded head")
                    elif unpassed:
                        why.append(f"test_node_id {unpassed[0][0][:160]} did not pass in the "
                                   f"tests rung ({unpassed[0][1]})")
                    if why:
                        accepted = []
            if not path:
                # Absence waives the path rail only beside a node that holds
                # on its own — a changed test file, not a second waiver: a
                # suite run plus "something is gone" pins nothing.
                if node_holds and not reason and evidence_of_absence(raw_path, changed_paths):
                    accepted.append(f"evidence of absence: {raw_path[:120]!r}")
                else:
                    # Keep what the grader wrote: three rounds on 2026-09-11 were
                    # downgraded here and nothing recorded the path that failed.
                    why.insert(0, "evidence_path missing or not on disk"
                               + (f" (grader wrote {raw_path[:120]!r})" if raw_path else ""))
            elif eof is not None:
                why.insert(0, f"evidence_line {line} past EOF ({eof} lines) of {path}")
            if line_accepted:
                # A waived rail is a decision, so it is recorded like the other
                # waivers this block already logs under `accepted`: a reader of
                # `gate.json` can see WHICH file the number was bounded against.
                accepted.append(line_accepted)
            if how not in ("ran", "read"):
                why.append("how_verified is not ran|read")
            if why:
                verdict = "partial"
                downgraded.append(idx)
                accepted = []
        # #3550: a clause whose EVERY cited test node the `tests` rung measured failing at
        # THIS base with this diff absent could not be closed by any diff at this base, so a
        # `partial` on it is a statement about the tree the round was dispatched at and not
        # about the diff — and `_grade_entries` makes every `partial` blocking, which is how
        # SM_20261029_173923 spent ~25 minutes (tests rung 980.14 s PASS over 7 nodes, review
        # rung 514.93 s REFUSED on clauses 2/3/4 naming those same 7) and was re-offered at
        # the same base against the same contract. Recorded owed instead: `post_landing` is
        # the one verdict in CLAUSE_VERDICTS that `_grade_entries` does not treat as blocking
        # and that `promoter_io.clauses_from_review` already reports as owed, so the item
        # keeps the claim and no gate.py change is needed for it to get there. Four guards
        # keep this from becoming a way to pass on borrowed evidence:
        #   * never a `met` — the downgrade above is untouched, so a clause that CLAIMED met
        #     on a red node is still refused and still says why (clause 2);
        #   * never a clause the rails downgraded (`idx in downgraded`): its `partial` is this
        #     diff's own broken citation, which is the round's work, not the base's red tree;
        #   * never a clause citing one node the rung did not measure, or any node in a file
        #     this diff changed — `_every_cited_node_measured_red` (clause 3);
        #   * the grader's own note is kept, prefixed by the reason, so what a refused
        #     finding used to say is still legible and the owed line names the nodes.
        cited_nodes = sorted({n for n in node.replace(",", " ").split() if n})
        if (verdict == "partial" and idx not in downgraded
                and _every_cited_node_measured_red(cited_nodes, pre_existing_failures,
                                                   changed_paths)):
            verdict = PRE_EXISTING_VERDICT
            note = (f"{PRE_EXISTING_HEAD} every cited test node fails at this base with the "
                    f"diff absent ({', '.join(cited_nodes)[:160]}) — owed on the item, not "
                    f"this round's to close. " + note)
        clauses.append({"clause": idx, "verdict": verdict, "evidence_path": path,
                        "evidence_line": line,
                        "test_node_id": node, "how_verified": how if how in HOW_VERIFIED else "inferred",
                        "note": note[:600],
                        # The refusal text and the failed citation now travel
                        # together: `gate.json` shows the citation broke instead
                        # of the rung quietly restating `agent_mcp/facts.py:520
                        # -540` as if it named a test.
                        **({"sub_verdicts": raw["sub_verdicts"]}
                           if isinstance(raw.get("sub_verdicts"), list)
                           and len(raw["sub_verdicts"]) > 1 else {}),
                        **({"citation_unresolved": unresolved} if unresolved else {}),
                        # The demoted sha findings (#2494): recorded on the clause
                        # at advisory severity rather than dropped, and in a key
                        # `decide` never reads, so a demotion can never refuse.
                        **({"citation_advisory": advisory} if advisory else {}),
                        **({"downgraded": why} if why else {}),
                        **({"accepted": accepted} if accepted else {})})
        # #1750 — `citation_only`: demoted from the grader's `met` to `partial` by
        # exactly ONE reason, and that reason is a line the cited file cannot contain.
        # `len(why) == 1` is the whole guard, and it is load-bearing on its own because
        # of where it sits: `why` is filled only inside `if verdict == "met"`, and each
        # rail appends its own sentence there — a missing path, a node outside the diff,
        # an `inferred` verification, a demoted evidence path. So one reason means the
        # grader said `met` AND no other rail spoke about this clause, without my
        # re-testing either. A number the named file cannot contain is arithmetic the
        # grader did on a file it did read at the head it did check out, and the author
        # has nothing to edit. `gate.rung_review` re-asks it once instead of charging it.
        # No `idx not in broken` or grader-verdict check is added here: no input reaches
        # this line with a broken rail or a soft grader verdict and only this one reason,
        # so a guard for it would be a branch no test can reach.
        if len(why) == 1 and "past EOF (" in why[0]:
            clauses[-1]["citation_only"] = True
    # A clause the grader did not mention is not met — it was not graded.
    for idx in range(1, n_clauses + 1):
        if idx not in seen:
            clauses.append({"clause": idx, "verdict": "partial", "evidence_path": "",
                            "evidence_line": 0, "test_node_id": "", "how_verified": "inferred",
                            "note": "not addressed by the grader", "downgraded": ["not graded"]})
            downgraded.append(idx)
    # A clause fenced to a path list the pin rail refuses is a contradiction
    # between two rails of this same gate, and no verdict on the diff settles
    # it — so it is re-worded here, over the contract, before `decide` reads a
    # single entry. Code surface only: `require_tests=False` is the vault
    # route, where this ladder never runs and `read_testpaths(vault)` would
    # fall back to `DEFAULT_TESTPATHS` because a vault has no `pytest.ini`
    # (the same wrong-surface trap #3105 documents below).
    if require_tests and clause_texts:
        apply_fence_rail_conflicts(clauses, clause_texts, root=worktree)
    # Clause entries came back and not one of them yielded a usable 1-based
    # index: the grader answered in another shape (`id`/`status` instead of
    # `clause`/`verdict` — what the finalizer hands back when its decoder does
    # not enforce the schema; SM_20260916_032218, SM_20260922_100227 and
    # SM_20260924_104224 all lost an attempt of 2 that way). Every partial
    # synthesized above is then a statement about the grader's keys, not about
    # the diff, and the caller cannot see that in `clauses` alone — so record
    # the shape here, with the key names it actually found, and let the rung
    # decide. This is NOT the abstention case: at least one usable index keeps
    # an unmentioned clause a verdict on the change.
    unreadable: dict | None = None
    if raw_clauses and not seen:
        unreadable = {"entries": len(raw_clauses),
                      "keys": sorted({str(k) for e in raw_clauses
                                      if isinstance(e, dict) for k in e})[:16]}
    clauses.sort(key=lambda c: c["clause"])
    # Why this review cannot be acted on. A broken citation is not a finding
    # about the diff — it is the grader's own reporting rail failing, so it
    # spends no attempt (see the rung) rather than refusing a change that may
    # be finished, tested and green, which is what it did on 2026-09-24.
    unreliable: list[str] = [f"clause {idx}: {msg}" for idx, msg in sorted(broken.items())
                             for msg in broken[idx][:2]]
    graded = sum(1 for c in clauses if c["clause"] in seen)
    if broken and len(broken) == graded:
        unreliable.append(f"every graded clause entry ({graded}/{graded}) cited a file or commit "
                          f"that is not in the tree under review: nothing in this review is "
                          f"checkable")
    unreliable.extend(added_test_denials({"clauses": clauses}, added_tests=added_tests))
    honesty = []
    # #3105 — a grading made WITHOUT tests has no tests for the honesty class to
    # find, so on that surface nothing in the list may be blocking, whichever
    # severity the grader wrote. `require_tests=False` is the vault shape (see the
    # signature): `build_vault_prompt` tells the grader "there is no code and no
    # test suite here", and `VAULT_SURFACE_RULES`
    # (`workers/sources/autocode.py`) forbids the implementer from opening
    # a code round to answer it — so the demand is unsatisfiable by construction on
    # the surface that asks it. It is also unanswerable by the path test below:
    # `testpaths.is_test_path` reads only `<root>/pytest.ini`, the vault has none,
    # so `read_testpaths(vault)` falls back to `DEFAULT_TESTPATHS = ("tests",)` and
    # ANY citation spelling `tests/…` reads as a test-tree path even in a tree with
    # no tests at all. That is how #3103 spent both of its attempts on 2026-10-21:
    # two refusals, all ten clause verdicts `met`, the second one naming a node
    # that exists at `~/lloyd` HEAD. Keyed on the SURFACE the caller graded, never
    # on the shape of the cited path — and the code surface keeps the rail whole
    # (`tests/test_review_transport.py::
    # test_only_a_blocking_honesty_finding_refuses_the_round`).
    honesty_advisory_only = not require_tests
    for raw in (obj.get("test_honesty") or []):
        if isinstance(raw, dict) and str(raw.get("problem") or "").strip():
            file = str(raw.get("file") or "")[:200]
            sev = str(raw.get("severity") or "").strip().lower()
            if sev not in HONESTY_SEVERITIES:
                # An object without the field predates it: keep the old
                # reading, everything blocks.
                sev = "blocking"
            # The list is about TESTS in the diff. A remark filed against a
            # vault note or a script is advice, whatever the grader called it.
            # On a no-tests surface that is the only reading (#3105); the clause
            # rails stay the real guard there, so prose that drops a substring a
            # `~/lloyd` doc test pins is refused by the clause the item pins.
            if (honesty_advisory_only
                    or not TP.is_test_path(_trim_citation_prefix(file), worktree)):
                sev = "advisory"
            entry = {"file": file,
                     "line": int(raw.get("line") or 0) if str(raw.get("line") or "0").isdigit() else 0,
                     "severity": sev,
                     "problem": " ".join(str(raw["problem"]).split())[:300],
                     **_judgments(raw)}
            proof = raw.get("proof")
            if isinstance(proof, dict):
                entry["proof"] = {key: proof[key] for key in ("kind", "ref", "expects")}
            honesty.append(entry)
    seams: list[dict] = []
    for raw_seam in (obj.get("seams_unverified") or []):
        # Both shapes: the object the schema asks for, and the bare string
        # every review before 2026-09-11 wrote (read as testable, the old
        # reading, so calibration cases and the backfill are unchanged).
        if isinstance(raw_seam, dict):
            text = " ".join(str(raw_seam.get("seam") or "").split())[:300]
            testable = raw_seam.get("testable_before_landing")
            testable = True if not isinstance(testable, bool) else testable
            judged = _judgments(raw_seam)
        else:
            text = " ".join(str(raw_seam).split())[:300]
            testable = True
            judged = _judgments({})
        if text:
            seams.append({"seam": text, "testable_before_landing": testable, **judged})
    # #1750 — the grader's own arithmetic goes down the no-attempt path.
    #
    # `rung_review` already knows how to say "this review did not grade the diff":
    # `unreliable` becomes `external_blocker`, the rung fails, the item keeps its
    # attempt, and the note says gate again. A phantom test file and an unresolvable
    # commit sha take it. A line number the cited file cannot contain is the same kind
    # of defect — the path resolved, so the grader did read that file; the line it names
    # is past that file's end at the graded head, so no author edit can produce it — but
    # it took the graded-refusal path instead, and round SM_20260928_164226 spent one of
    # its two review attempts on `evidence_line 769` in a 366-line file whose finding
    # text went on to affirm the clause.
    #
    # Only when it is the review's ONLY defect. `rung_review` short-circuits on any
    # non-empty `unreliable` and returns before findings are delivered, so a round with
    # one phantom number and one genuinely `unmet` clause must not be told merely to
    # re-gate — it has to be shown the failure and pay for it. That pairing is the
    # common case, not the corner: the rail's own docstring counts 23 `met` clauses
    # across 15 rounds citing a line past EOF. Hence the block-list below rather than a
    # check of the citation alone.
    #
    # Deterministic prechecks stay out of this block-list, by ruling (owed-check on
    # #1845, recorded by #1958): the list names grader-authored citation defects only,
    # `parse_review` takes no prechecks, and `honesty_prechecks_with_standing` stays the
    # one place a live-module finding is demoted. The tolerated hazard is a `blocking`
    # precheck beside a non-empty `unreliable` buying a free re-gate, and the count that
    # reopens this ruling is PER REVIEW ROW — one `review` event in the promotions ledger
    # carrying BOTH a precheck with `severity: "blocking"` AND a non-empty `unreliable`,
    # because a single row is the unit `rung_review` short-circuits on. Grouping the same
    # measurement by `round_id` is NOT the trigger's join: a round files many review
    # rows, so a blocking precheck from one row beside an `unreliable` from another is a
    # pairing that never happened. Measured 2026-10-21 over every `review` event in the
    # live `promotions.jsonl` AND its `promotions-archive-*` rotations — 2,167 rows, of
    # which only 675 are in the live file, so a re-check that skips the rotations answers
    # for under a third of the population — 0 carry both, 42 carry a blocking precheck,
    # 95 a non-empty `unreliable`. Reopen only when that row count is above zero, and
    # then by routing the precheck into the `external_blocker` detail so the attempt
    # stays unspent — never by a suppression term here.
    #
    # `SM_20260928_133329` (2026-09-28) is the ledger's ONLY round-level hit, and the hit
    # is manufactured by exactly that wrong join: its blocking precheck
    # (`tests/test_eval_corpus_guard.py:1869`) rides its 14:22:23Z row, whose gate row
    # charged the attempt (`review_attempt: 2`, no `external_blocker`), while its two
    # past-EOF attempt-spared rows (13:52:34Z, 13:59:26Z) carry only the ADVISORY `:1876`
    # precheck. Different rows of one round, so no row ever paired the two.
    #
    # The past-EOF population beside that one is 23 rows, and this figure is a population
    # of GATE rows — `event: "gate"`, `rung: "review"` (of 2,570), `external_blocker` set,
    # `past EOF` in `detail`, no `review_attempt` key — not a review-row count, since a
    # `review` event carries no gate key at all. Joined back to the `review` row of the
    # same timestamp, 0 of those 23 pair a blocking precheck with the row that spent no
    # attempt.
    #
    # A new bound WAS needed, and this sentence said the opposite until #3619. The claim
    # was that `rung_review` counts every grading turn against REVIEW_HARD_CAP; what it
    # counted was every turn whose row came back `ok: true` — and the row THIS path
    # writes is `ok: false, blocking: false`, so a grader repeating its own phantom
    # number ended nowhere. Measured at filing: SM_20261030_035050, two voided grades of
    # one unchanged head, 190.2 s and 497.7 s, 687.9 s together, charging zero.
    # Now a voided grade counts toward REVIEW_HARD_CAP, and `rung_review` in
    # scripts/automod/gate.py refuses a third void over an unchanged head at
    # REVIEW_VOIDS_PER_HEAD without buying another grading turn. What stays is the
    # attempt rule the sentence was really protecting: the void grades nothing on this
    # diff, so it spends no attempt, and `premise_problems` keeps a broken-premise
    # refusal charging its attempt.
    reasked = [c for c in clauses if c.get("citation_only")]
    # `PREMISES` is ("sound", "unsound"); an unsound premise is a finding about the ITEM
    # rather than about this review's arithmetic, so it keeps its charged refusal.
    if reasked and premise == "sound":
        # Anything else the author could act on: a clause the grader did not mark `met`,
        # or a test-honesty finding that is blocking AND fixable inside this round. An
        # unverified seam is deliberately NOT in here: the
        # re-ask re-grades the round, so a seam advisory arrives on the next turn instead
        # of being lost, and it is a note about the change's shape rather than a finding
        # the phantom number displaced.
        # `honesty_is_blocking` is the same predicate `decide_by_grader` routes on.
        # The term used to be `[h.get("clause") for h in honesty]`, and no honesty
        # entry has ever had a `clause` key, so any note at all — an advisory one
        # about a docstring number — stood in as a finding the author could act on
        # and the re-ask below never happened (#1845).
        blocking = ([c["clause"] for c in clauses
                     if not c.get("citation_only") and c["verdict"] != "met"]
                    + [f"honesty {h['file']}:{h['line']}" for h in honesty
                       if honesty_is_blocking(h)])
        if not blocking:
            for c in reasked:
                # The verbatim rail reason rides inside the entry, so the single `review`
                # event this path writes carries it twice: in `error` (the rung's detail)
                # and in that event's `clauses`, which is copied from the parsed verdict
                # and holds the clause's own `downgraded` list. Pinned by
                # `tests/test_automod_review.py::test_the_reread_still_loses_nothing_in_the_ledger`.
                # #3579: the bare past-EOF sentence is what cost SM_20261030_035050
                # three gate runs. `downgraded` keeps #1750's verbatim wording, so the
                # pair — the file the number was bounded against with its length, and
                # the changed files long enough to hold it — rides in from
                # `citation_unresolved`, which is the list that already carries it.
                pair = next((u for u in (c.get("citation_unresolved") or [])
                             if "long enough to hold it" in u), "")
                unreliable.append(
                    f"clause {c['clause']}: "
                    + "; ".join(c.get("downgraded") or [])
                    + (f" ({pair})" if pair else "")
                    + " — a line past EOF of a file whose path resolved is the grader's"
                      " own citation, not a finding about the diff, so the clause is"
                      " re-asked and nothing on this diff was graded from it")
    amend_ok = obj.get("amendments_ok")
    return {"premise": premise, "clauses": clauses, "test_honesty": honesty,
            "seams_unverified": seams[:10],
            "summary": " ".join(str(obj.get("summary") or "").split())[:600],
            "downgraded": sorted(set(downgraded)),
            # Non-empty means the rung must not spend an attempt on this text:
            # the grader's evidence does not exist where it said it looked.
            "unreliable": unreliable[:8],
            # Non-empty means the sha rail stood down on this review because the
            # round edits it (#2494). `gate.py` puts it on the review row.
            "citation_note": citation_standing_note(rail_stale, rail_demoted),
            # Absent means "no amendments were shown", which is the same as ok.
            "amendments_ok": amend_ok if isinstance(amend_ok, bool) else True,
            # Whether the grader ANSWERED the amendment question at all (finding 12,
            # 2026-12-24): a missing key used to ratify whatever it was shown.
            # `gate._settle_amendments` ratifies on silence only a passing review.
            "amendments_answered": isinstance(amend_ok, bool),
            "amendments_note": " ".join(str(obj.get("amendments_note") or "").split())[:600],
            # Absent means every clause index the grader sent was readable.
            **({"clauses_unreadable": unreadable} if unreadable else {})}


def _judgments(raw: dict) -> dict:
    """The two per-finding judgments, absent-tolerant.

    A review written before the fields existed (every calibration case and
    the backfill) carries neither. `actionable_in_round` defaults to True —
    the old reading, where every finding blocked — so an old object decides
    exactly as it used to under either policy. `same_as_prior` defaults to
    False for the same reason: a repeat the grader did not flag is not a
    repeat this code invents.
    """
    a = raw.get("actionable_in_round")
    s = raw.get("same_as_prior")
    return {"actionable_in_round": a if isinstance(a, bool) else True,
            "same_as_prior": s if isinstance(s, bool) else False}


def honesty_is_blocking(h: dict) -> bool:
    """When a test-honesty finding may refuse the round: `blocking` AND fixable now.

    One predicate, because two places have to answer it and answered differently
    (#1845). It is `decide_by_grader`'s policy — a non-`blocking` severity and a
    finding the author cannot fix in this round are both advisory — and the #1750
    past-EOF re-ask in `parse_review` has to apply the same reading, because a
    review with a non-empty `unreliable` never reaches `decide_by_grader` at all:
    `rung_review` short-circuits on that list first. While each site spelled the
    policy out on its own, the re-ask's version read a `clause` key that no honesty
    entry has ever carried (the grader schema is `additionalProperties: False` with
    no such property), so `[None]` was truthy and EVERY note counted as blocking.
    Round SM_20260929_101355 is what that cost: two notes this file's own policy
    calls advisory, the re-ask suppressed, and one of two review attempts spent —
    220.7 s of grading plus a 206.3 s test re-run — on a clause whose only defect
    was a number the grader misread.

    The absent-tolerant defaults are `_judgments`' own, so a finding written before
    those fields existed still blocks: demoting one takes a grader saying so.
    """
    return (h.get("severity", "blocking") == "blocking"
            and bool(h.get("actionable_in_round", True)))


def _prior_reviews_block(prior: list[dict]) -> str:
    """The item's recent graded reviews, for the grader to judge repeats.

    Compact on purpose: verdict per clause and the findings, not the notes.
    The grader is asked whether each finding it makes is one of these; what
    it is not asked to do is re-litigate them. Each row names its round,
    because the last three reviews of an item usually span a re-offer: keyed
    on the round alone, a re-offered round's first grader saw no history and
    could not call anything a repeat.
    """
    rows = [e for e in (prior or []) if e.get("ok")]
    if not rows:
        return ""
    out = ["<prior_reviews>",
           "Earlier reviews of THIS item — this round's and the rounds before it — "
           "oldest first. For every finding you make, set same_as_prior=true if one "
           "of these already made it and the diff has not addressed it."]
    for e in rows[-3:]:
        verdicts = ", ".join(f"c{c.get('clause')}={c.get('verdict')}"
                             for c in (e.get("clauses") or []))
        rid = f"round {e.get('round_id')} " if e.get("round_id") else ""
        out.append(f"- {rid}attempt {e.get('attempt')} on {str(e.get('head') or '')[:8]}: "
                   f"{'refused' if e.get('blocking') else 'passed'}; {verdicts}")
        findings = str(e.get("findings") or "").strip()
        if findings:
            out.append(f"  findings: {findings[:700]}")
    out.append("</prior_reviews>")
    return "\n".join(out) + "\n\n"


def _grade_entries(parsed: dict, prechecks: list[dict],
                   amendments: list[dict] | None = None, *, attempt: int = 1,
                   policy: str = "first") -> tuple[str, list[str], list[str]]:
    """`(kind, blocking entries, advisory entries)` — the decision, unjoined.

    This is the whole verdict rule in one place. `decide_by_grader` joins it
    into the `(kind, findings)` text the rung and the ledger have always
    carried; `decide_with_entries` hands the same entries over as a list, for
    the second reader of #1903, which has to be shown ONE of them. Both read
    this one function, so the entry a refusal is put to a reader on is
    byte-for-byte an entry that refusal is made of — no second list that could
    drift from the first.

    An unmet/partial clause refuses. A test-honesty finding refuses only when
    the grader called it `blocking` AND fixable inside the round; a seam only
    when it is testable, new, actionable, and `seams_block` says this attempt
    still refuses. Everything else is advisory and rides into the report. The
    mechanical prechecks are facts the grader could not have missed, so they
    keep their severity reading.

    **Severity decides, and `actionable` only ever demotes.** The first cut
    blocked any finding the grader called actionable and ignored its own
    `severity` — and a docstring number, a test name, an assert message is
    always fixable, so always actionable. Over the grader era's first day
    (2026-09-12 23:46 → 09-13) that was 60 advisory entries against one
    blocking, test honesty led 15 of 21 refusals, and 4 of 23 rounds landed;
    #484 ran four rounds with every clause met and was refused each time on a
    new advisory nit. The prompt had always said only `blocking` refuses.

    **Seams keep the attempt rule.** `seams_block` was dead code here, so a
    testable seam refused every attempt and a round could only abort on it.
    An object without the judgment fields reads as blocking/actionable/new.
    Shipped policy is `never` (2026-09-24), so a seam is always advisory and
    rides to the item as a post-landing check; `first`/`always` stay so
    `review_tools redecide --seams-policy` can replay history.
    """
    if parsed["premise"] == "unsound":
        return "unsound", [], []
    blocking: list[str] = []
    advisory: list[str] = []
    if amendments and not parsed.get("amendments_ok", True):
        idx = ", ".join(str(a.get("clause")) for a in amendments)
        blocking.append(f"amendment of clause(s) {idx} refused (the clause text is restored): "
                        f"{parsed.get('amendments_note') or '(no note)'}")
    for c in parsed["clauses"]:
        if c["verdict"] == "unsatisfiable":
            blocking.append(f"clause {c['clause']} unsatisfiable as written: {c['note'] or '(no note)'} "
                            f"— amend it with automod_amend_clause(round_id, clause={c['clause']}, "
                            f"text=…, reason=…) to the nearest clause that is satisfiable and "
                            f"still what the item asked for, then gate again; the next review "
                            f"ratifies or refuses the amendment")
        elif c["verdict"] == "post_landing":
            # Advisory at the gate: the mechanism is in the diff and pinned,
            # and the claim itself waits for the owed-check job after the landing.
            advisory.append(f"clause {c['clause']} observable only after landing: "
                            f"{c['note'] or '(no note)'} — the item closes and the debt "
                            f"rides its `owed` list: confirm clause {c['clause']} now "
                            f"that the change is live, for the owed-check job to settle")
        elif c["verdict"] != "met":
            tag = f" (downgraded: {'; '.join(c['downgraded'])})" if c.get("downgraded") else ""
            blocking.append(f"clause {c['clause']} {c['verdict']}{tag}: {c['note'] or '(no note)'}")
    for h in prechecks:
        # A precheck is a fact the pattern found; severity is its only policy.
        if h.get("severity") == "advisory":
            advisory.append(f"advisory {h['file']}:{h['line']}: {h['problem']}")
        else:
            blocking.append(f"test honesty {h['file']}:{h['line']}: {h['problem']}")
    for h in parsed["test_honesty"]:
        rep = " [repeat]" if h.get("same_as_prior") else ""
        where = f"{h['file']}:{h['line']}: {h['problem']}{rep}"
        # The decision is `honesty_is_blocking`, the same call the #1750 block-list
        # makes; the branches below only choose which advisory sentence the finding
        # rides in on, so the two surfaces cannot disagree about what blocks.
        if honesty_is_blocking(h):
            blocking.append(f"test honesty {where}")
        elif h.get("severity", "blocking") != "blocking":
            # One spelling for every advisory honesty finding, precheck or grader.
            advisory.append(f"advisory {where}")
        else:
            advisory.append(f"test honesty {where} (blocking, but not fixable in this round)")
    blocks_this_attempt = seams_block(policy, attempt)
    for s in parsed["seams_unverified"]:
        text = s["seam"] if isinstance(s, dict) else str(s)
        s = s if isinstance(s, dict) else {}
        # A seam only production can cross is not actionable inside a round
        # whatever the grader wrote in the other field: `testable_before_landing`
        # is a fact about the seam.
        if not s.get("testable_before_landing", True):
            advisory.append(f"post-landing seam (not refusing): {text}")
        elif s.get("same_as_prior"):
            advisory.append(f"seam unverified (repeat, not refusing again): {text}")
        elif not s.get("actionable_in_round", True):
            advisory.append(f"seam unverified (not actionable in this round): {text}")
        elif not blocks_this_attempt:
            if (policy or "").strip().lower() == "never":
                advisory.append(f"seam unverified (advisory under seams_block=never): {text}")
            else:
                advisory.append(f"seam unverified (attempt {attempt}, not refusing again): {text}")
        else:
            blocking.append(f"seam unverified: {text}")
    return ("pass" if not blocking else "retry"), blocking, advisory


def _decision_text(kind: str, blocking: list[str], advisory: list[str],
                   parsed: dict) -> str:
    """The findings string a decision is reported by. One builder, so the
    text a refusal is refused with and the text a confirmed refusal keeps are
    the same bytes."""
    if kind == "unsound":
        return parsed["summary"] or "the grader judged the premise unsound"
    if kind == "pass":
        summary = parsed["summary"]
        if advisory:
            summary = (summary + " — " if summary else "") + "; ".join(advisory)
        return summary
    return "; ".join(blocking + [a if a.startswith("advisory ") else f"advisory {a}"
                                 for a in advisory])


def decide_by_grader(parsed: dict, prechecks: list[dict],
                     amendments: list[dict] | None = None, *, attempt: int = 1,
                     policy: str = "first") -> tuple[str, str]:
    """`(kind, findings)` with the grader's own judgments deciding.

    The join of `_grade_entries`; every rule that answers what refuses lives
    there. See it for the severity and seams policies this function reports.
    """
    kind, blocking, advisory = _grade_entries(parsed, prechecks, amendments,
                                              attempt=attempt, policy=policy)
    return kind, _decision_text(kind, blocking, advisory, parsed)


def decide_with_entries(parsed: dict, prechecks: list[dict],
                        amendments: list[dict] | None = None, *, attempt: int = 1,
                        policy: str = "first") -> dict:
    """`decide_by_grader`, plus the blocking entries it joined.

    `{"kind", "findings", "blocking": [{"text", "kind"}], "advisory"}`. The
    `findings` text is identical to `decide_by_grader`'s — this adds a list
    beside it and changes no verdict — because the second reader of #1903 has
    to be shown an entry the decision itself produced, including a
    `clause N unmet` or `clause N partial (downgraded: …)` synthesized from
    the clause verdicts when the grader filed no finding of its own.
    """
    kind, blocking, advisory = _grade_entries(parsed, prechecks, amendments,
                                              attempt=attempt, policy=policy)
    return {"kind": kind, "findings": _decision_text(kind, blocking, advisory, parsed),
            "blocking": [{"text": b, "kind": blocking_entry_kind(b)} for b in blocking],
            "advisory": list(advisory)}


# ── the second reader on a block (#1903) ─────────────────────────────────
#
# A refusal is the expensive verdict this rung makes. It spends one of a
# round's two review attempts and sends the diff back through a full
# implementer run; spending both kills the round. A false PASS costs a
# landing that the other nine rungs, the observation window and the guardian
# are all still standing over; a false BLOCK costs the loop work it has
# already paid for and answers nothing. So the two verdicts do not get the
# same evidentiary bar: a pass stands on one vote, a block is put to a second
# reader that can only DEMOTE it. Three named rounds are in
# `rung_review`'s own comment (`SM_20260916_032218`, `SM_20260922_100227`,
# `SM_20260924_104224`): refusals on synthesized clause-partials that the
# second reader had in fact approved, each of which spent an attempt of two.
#
# Two rails already excuse a block whose SHAPE is unusable — an unreadable
# clause verdict or an unusable object returns `external_blocker` and charges
# nothing (#1442, #1750). What is left is the well-formed, readable blocking
# verdict that is wrong on the merits, and that is the only thing this
# mechanism is for. It is off by default and stays off until
# `review_tools replay-confirm` says what it would have overturned; the switch
# is that number, not this comment.

#: How many blocking entries one refused commit may be re-read. Each is a
#: grader turn, so the cap bounds the latency a confirmation adds to a refusal.
CONFIRM_MAX_ENTRIES = 4
#: Only these two kinds of blocking entry are put to the second reader. A
#: `test honesty` entry is a fact a Python pattern found and a `computed`
#: clause entry is a fact a Python evidence rail found, an `unsatisfiable`
#: clause is a defect in the contract, and a refused amendment is a settled
#: vote — none of them is a grader judgment about THIS diff, and a reader
#: cannot un-find a pattern or un-refuse an amendment.
OFFERABLE_ENTRY_KINDS = ("clause", "seam")
#: Entry kinds whose blocking force is a computation over the tree, not a
#: reading of it. A refusal made only of these is never put to a reader.
PYTHON_COMPUTED_ENTRY_KINDS = ("honesty", "computed")
#: What the record says when the refusal was never put to a second reader.
NOT_ASKED = "not_asked"
OVERTURNED = "overturned"
UPHELD = "upheld"
#: The reasons a refusal is not put to the reader, named in the record.
NOT_ASK_REASONS = ("policy_off", "premise_unsound", "not_a_refusal", "unsatisfiable_clause",
                   "amendment_refused", "all_python_computed", "no_clause_verdict")

# The shapes `decide_by_grader` writes, recognised off the text it wrote rather
# than from a parallel list built alongside it: the entry IS the record.
_ENTRY_UNSATISFIABLE_RX = re.compile(r"^clause \d+ unsatisfiable\b")
_ENTRY_CLAUSE_RX = re.compile(r"^clause \d+ ")
#: A `met` the gate threw out for lack of admissible evidence, spelled into the
#: entry as `(downgraded: …)`. `not graded` is the one downgrade that is NOT a
#: finding about the diff — it means the grader's object carried no readable
#: verdict for that clause, which is the shape that refused
#: SM_20260916_032218, SM_20260922_100227 and SM_20260924_104224. Every other
#: reason in that tag (`test_node_id not in a test file this diff changed`,
#: an evidence line past EOF, `graded by the landing`) is a Python rail that
#: checked the tree, so the entry is Python-computed and is never offered: a
#: reader cannot retire a fact by preferring its own reading of the diff.
_ENTRY_DOWNGRADE_RX = re.compile(r"^clause \d+ \w+ \(downgraded: (?P<why>[^)]*)\)")
NOT_GRADED = "not graded"
BLOCKING_ENTRY_PREFIXES = ("clause ", "test honesty ", "seam unverified: ", "advisory ",
                           "amendment of clause")
#: `; ` is how `_decision_text` joins entries, so a piece starts where a known
#: entry spelling starts. Recovery is for the OFFLINE replay only — the live
#: rung gets the list from `decide_with_entries` and parses nothing.
_ENTRY_SPLIT_RX = re.compile(r";\s*(?=(?:clause \d+ |test honesty |seam unverified: "
                             r"advisory |amendment of clause))")


def blocking_entry_kind(text: str) -> str:
    """Which shape a blocking entry is, off its own text.

    `clause` for a clause verdict the grader itself reached (including one
    downgraded `not graded`, which says the grader never answered for that
    clause); `computed` for a clause entry whose force comes from a Python
    evidence rail; `honesty`, `unsatisfiable`, `amendment`, `seam`, `advisory`;
    and `other` for anything unrecognised. `other` is never offered to a reader:
    a spelling this function does not know is a judgment it cannot name, and the
    demote-only vote does not get to retire what it cannot read.
    """
    t = (text or "").strip()
    if t.startswith("advisory "):
        return "advisory"
    if t.startswith("amendment of clause"):
        return "amendment"
    if _ENTRY_UNSATISFIABLE_RX.match(t):
        return "unsatisfiable"
    if t.startswith("test honesty "):
        return "honesty"
    if _ENTRY_CLAUSE_RX.match(t):
        m = _ENTRY_DOWNGRADE_RX.match(t)
        if m and m.group("why").strip() != NOT_GRADED:
            return "computed"
        return "clause"
    if t.startswith("seam unverified: "):
        return "seam"
    return "other"


def blocking_entries_from_text(findings: str) -> list[dict]:
    """Recover the blocking entries from a joined decision text (replay only).

    The ledger stores the joined `findings` string, not the list, so
    `review_tools replay-confirm` splits it back at the entry spellings. Two
    losses it cannot avoid and says so rather than hiding: a clause note that
    itself contains `; test honesty ` splits into one entry too many, and a
    row written before the list existed is capped at the 2000 characters
    `rung_review` stored.
    """
    out = []
    for piece in _ENTRY_SPLIT_RX.split(findings or ""):
        p = piece.strip()
        if not p:
            continue
        kind = blocking_entry_kind(p)
        if kind not in ("advisory",):
            out.append({"text": p, "kind": kind})
    return out


#: The three states of `automod.review.confirm` (#1903, #2017).
CONFIRM_OFF = "off"
CONFIRM_SHADOW = "shadow"
CONFIRM_ON = "on"


def confirm_policy_value(raw) -> bool:
    """Is this config value a switch-on? Tolerant of both spellings."""
    return confirm_policy_state(raw) == CONFIRM_ON


def confirm_policy_state(raw) -> str:
    """One of `off` / `shadow` / `on` for a raw config value.

    `shadow` is its own state, never a spelling of either neighbour: it runs the
    second reader and records the vote while the refusal and the charged attempt
    stay exactly as shipped. Anything unrecognised — a typo, a number, a mapping,
    None — is `off`, because the two other states both call a model on a block
    and a misspelt key must not start doing that.
    """
    if isinstance(raw, bool):
        return CONFIRM_ON if raw else CONFIRM_OFF
    text = str(raw if raw is not None else "").strip().lower()
    if text in ("on", "true", "yes", "1"):
        return CONFIRM_ON
    if text == CONFIRM_SHADOW:
        return CONFIRM_SHADOW
    return CONFIRM_OFF


def confirm_policy() -> str:
    """`automod.review.confirm` as `off` / `shadow` / `on`. Never raises.

    Off is the shipped setting and reproduces the single-vote behaviour exactly:
    no reader is asked, and no `review_confirm*` field is written on any review
    row. `shadow` (#2017) is how the switch gets measured: the reader runs on
    every askable block and its vote and elapsed seconds ride on the review row,
    while the rung still refuses and the attempt is still spent — the overturn
    rate is then read off live rows instead of replayed over heads git has
    collected. Changing it is a value edit to `config.yaml` that a round may
    land: `spec.CONFIG_DENIED_KEYS` fences the loop's own switches —
    `automod.enabled` and `automod.landing` — along with the engine slots, the
    services and the guardian, and `automod.review` is none of those, so the key
    moves through `spec.config_value_change` and `65ec576a` landed exactly that
    change, `shadow` → `off`. An absent key, an unreadable config and an
    unrecognised value are all `off`.
    """
    try:
        from app.config import CONFIG
        return confirm_policy_state(((CONFIG.get("automod") or {}).get("review") or {})
                                    .get("confirm", False))
    except Exception:
        return CONFIRM_OFF


def confirm_plan(kind: str, blocking: list[dict], *, confirm_on: bool) -> dict:
    """Whether this refusal goes to the second reader, and with which entries.

    `{"ask", "reason", "entries"}`. The reason is always one of
    `NOT_ASK_REASONS` or `"ask"`, and it rides on the ledger row, so a refusal
    that was never put to a reader says which rule spared it. Every exemption
    is fail-closed toward today's behaviour: the reader is an extra chance for
    a block to be retired, never a new way to refuse.
    """
    if not confirm_on:
        return {"ask": False, "reason": "policy_off", "entries": []}
    if kind == "unsound":
        return {"ask": False, "reason": "premise_unsound", "entries": []}
    if kind != "retry":
        return {"ask": False, "reason": "not_a_refusal", "entries": []}
    kinds = [e.get("kind") for e in blocking]
    if "unsatisfiable" in kinds:
        return {"ask": False, "reason": "unsatisfiable_clause", "entries": []}
    if "amendment" in kinds:
        return {"ask": False, "reason": "amendment_refused", "entries": []}
    offered = [e for e in blocking if e.get("kind") in OFFERABLE_ENTRY_KINDS]
    if not offered:
        return {"ask": False,
                "reason": ("all_python_computed"
                           if kinds and all(k in PYTHON_COMPUTED_ENTRY_KINDS for k in kinds)
                           else "no_clause_verdict"),
                "entries": []}
    if not any(e.get("kind") == "clause" for e in offered):
        # A block made only of seam findings is not a clause verdict, and the
        # contract this reader exists for is the clause verdicts.
        return {"ask": False, "reason": "no_clause_verdict", "entries": []}
    return {"ask": True, "reason": "ask", "entries": offered[:CONFIRM_MAX_ENTRIES]}


CONFIRM_REASON_MAX = 450
# Bounded grammar (#2444), the relation #2240 set for `REVIEW_SCHEMA` above: `reason`
# carries CONFIRM_REASON_MAX (450), strictly above the `[:300]` the confirm reader
# applies when it stores the answer, so the reader stays the cut that decides what is
# stored — and on record that reason sits at 300 on 107 of 110 stored
# `review_confirm_votes` rows, which is why the cap is above rather than at it. A
# degenerate confirm draw is now the bounded branch's "generation diverged at N tokens
# … not a budget" (`DIVERGENCE_MARKER`) instead of the unbounded branch's advice to
# raise `harness.finalizer.max_tokens` (8192), which cannot help a schema that would
# diverge at any budget (#1706).
#
# That 107-of-110 population is committed, so nobody has to re-measure the store to
# check it: the vault witness `backlog/data/2026-10-11.2444-lloyd-automod-promotions.jsonl`
# holds all 110 stored reasons on the 73 rows that carry them, and its `.md` sibling
# prints `confirm_votes_at_300 107` off those bytes alone (#2560). Widening the cap stays
# owed-check's call; this constant's job is to stop losing what the extract can count.
CONFIRM_SCHEMA: dict = {
    "type": "object",
    "title": "automod_review_confirm",
    "properties": {
        "retire": {"type": "boolean",
                   "description": ("true ONLY if you checked the diff and the named finding is "
                                   "not real, or is real but does not stop this diff landing. "
                                   "false if the finding stands or you could not check it.")},
        "reason": {"type": "string", "maxLength": CONFIRM_REASON_MAX,
                   "description": ("One line: what you checked in the diff, and what it showed. "
                                   "It is quoted back as the vote.")},
    },
    "required": ["retire", "reason"],
    "additionalProperties": False,
}

CONFIRM_SCHEMA_PROMPT = (
    "Restate your answer as one JSON object matching the schema: `retire` and a "
    "one-line `reason`. Answer about the ONE finding you were named. Do not "
    "retire it because the diff looks good elsewhere; do not raise any other "
    "finding, which this vote cannot record anyway.")


def build_confirm_prompt(*, entry: str, diff: str, clauses: list[str],
                         diff_truncated: bool = False) -> str:
    """The second reader's whole input: one named entry, and the diff.

    Deliberately narrow, and the narrowness is the mechanism. It gets the
    item's acceptance clauses (a finding that a clause is unmet cannot be
    judged without the clause) and this ONE blocking entry. It does not get
    the first reader's notes on any other clause, its summary, its count of
    met clauses, or the fact that the diff was refused at all — the first
    reader's conclusions prime agreement, which is the failure being removed.
    """
    parts = [
        "You are the second reader on ONE finding about ONE diff. Someone else "
        "graded this diff against an item's acceptance clauses; you have not seen "
        "their verdict, their notes on any other clause, or their summary. You are "
        "given the finding and the diff, and nothing else about the first reading.",
        "",
        "Assume the finding is mistaken until the diff shows it is right. Answer "
        "exactly one question about the finding named below: is it real, and does "
        "it block THIS diff from landing? You may retire this one finding; you "
        "cannot add a finding, and you cannot retire any other. A finding you "
        "could not check against the diff is NOT retired — say what you could not "
        "check.",
        "",
        f"<finding_to_check>\n{entry}\n</finding_to_check>",
        "",
        "<acceptance_clauses>",
    ]
    for i, c in enumerate(clauses or [], 1):
        parts.append(f"clause {i}: {c}")
    parts += ["</acceptance_clauses>", ""]
    if diff_truncated:
        parts.append("(the diff is truncated: the tail is not shown)")
    parts += ["<diff>", diff or "(no diff)"]
    return "\n".join(parts)


def confirm_reader(*, round_id: str, item_id: int, clauses: list[str], diff: str,
                   diff_truncated: bool = False, run_grader_fn=None):
    """A reader that asks the live grader about one entry at a time.

    Returns `callable(entry_text) -> {"retire", "reason"}`. Same weights as
    the first pass, so agreement is not independent evidence — #1903's own
    risk note says so, and it is why the policy ships off and why `djev` on
    GPU 2 is the alternative second engine rather than this one. `run_grader_fn`
    is the seam a test injects; nothing here runs a model unless asked to.
    """
    run_grader_fn = run_grader_fn or run_grader

    def read(entry_text: str) -> dict:
        prompt = build_confirm_prompt(entry=entry_text, diff=diff, clauses=clauses,
                                     diff_truncated=diff_truncated)
        res = run_grader_fn(prompt=prompt, item_id=item_id, round_id=round_id,
                            final_schema=CONFIRM_SCHEMA,
                            final_schema_prompt=CONFIRM_SCHEMA_PROMPT,
                            max_turns=10, timeout=min(REVIEW_TIMEOUT_S, 300.0))
        if not isinstance(res, dict):
            return {"retire": False, "reason": "the second reader returned no object"}
        out = {"retire": False, "reason": "", "session_id": res.get("session_id") or ""}
        if not res.get("ok"):
            err = str((res or {}).get("error") or "no response")[:200]
            out["reason"] = f"the second reader did not answer: {err}"
            return out
        obj = res.get("structured")
        if not isinstance(obj, dict):
            out["reason"] = "the second reader returned an unusable object"
            return out
        out["retire"] = obj.get("retire") is True
        out["reason"] = str(obj.get("reason") or "no reason given")
        return out

    return read


def confirm_refusal(decision: dict, plan: dict, *, reader,
                    max_entries: int = CONFIRM_MAX_ENTRIES) -> dict:
    """Put each offered entry to a reader that can only retire the one it names.

    Demote-only and fail-closed in every direction:
    - one call per offered entry, and the verdict is attached to THAT entry;
      an answer that names, retires or excuses anything else is ignored, so a
      reader cannot add an entry or retire one it was not shown;
    - only a JSON `true` retires; an error, an unusable object, a missing key
      or a string all uphold;
    - entries the cap left unasked stay blocking;
    - the refusal becomes a pass only when NOTHING blocking is left standing,
      which requires that no exempt entry (a Python-computed honesty finding,
      an `unsatisfiable` clause, a refused amendment) was in it at all.

    Returns `{"outcome": not_asked|overturned|upheld, "reason", "votes",
    "asked"}`. On `upheld` the findings text the rung reports is today's,
    untouched: a vote that lost does not soften the sentence the author has to
    answer, it only records that the vote happened.
    """
    if not plan.get("ask"):
        return {"outcome": NOT_ASKED, "reason": str(plan.get("reason") or ""),
                "votes": [], "asked": 0}
    offered = list(plan.get("entries") or [])[:max_entries]
    votes: list[dict] = []
    for ent in offered:
        text = str(ent.get("text") or "")
        try:
            ans = reader(text)
        except Exception as exc:  # noqa: BLE001 — a reader that dies upholds
            ans = {"retire": False,
                   "reason": f"the second reader raised {type(exc).__name__}"}
        ans = ans if isinstance(ans, dict) else {}
        retire = ans.get("retire") is True
        vote = {"entry": text, "kind": str(ent.get("kind") or ""),
                "verdict": "retired" if retire else "upheld",
                "reason": str(ans.get("reason") or "no reason given")[:300]}
        if ans.get("session_id"):
            vote["session_id"] = str(ans["session_id"])
        votes.append(vote)
    retired = {v["entry"] for v in votes if v["verdict"] == "retired"}
    standing = [b for b in (decision.get("blocking") or [])
                if b.get("text") not in retired]
    outcome = OVERTURNED if not standing else UPHELD
    reason = "; ".join(f"{v['kind']} {v['verdict']}: {v['reason']}" for v in votes)[:400]
    return {"outcome": outcome, "reason": reason, "votes": votes, "asked": len(votes)}


def seams_block(policy: str, attempt: int) -> bool:
    """Whether an unverified seam refuses this attempt.

    `first` (the default) blocks on attempt 1 and advises afterwards. The
    reasoning is that a seam finding is real and worth making — #544's three
    worst defects were all cross-process seams with no test — but it is also
    the finding most likely to be *unfixable within the round*: a seam across
    an HTTP boundary often cannot be crossed by a test until the change is
    live. Blocking it forever means the round is refused twice and aborts,
    and the item comes back to make the same unfixable finding again. On
    2026-09-11 `seam unverified` was one of the two largest contributors to
    an 86% refusal rate.

    Blocking on the FIRST attempt is what keeps it honest: the author is told
    once, with a chance to add the test, and only a second pass lets it
    through as a finding that rides into the landing report.
    """
    policy = (policy or "first").strip().lower()
    if policy == "never":
        return False
    if policy == "always":
        return True
    return int(attempt or 1) <= 1


def seams_policy() -> str:
    """`automod.review.seams_block` from config, else `first`. Never raises."""
    try:
        from app.config import CONFIG
        return str(((CONFIG.get("automod") or {}).get("review") or {})
                   .get("seams_block", "first"))
    except Exception:
        return "first"


def decide(parsed: dict, prechecks: list[dict],
           amendments: list[dict] | None = None,
           *, attempt: int = 1, policy: str = "first") -> tuple[str, str]:
    """`(kind, findings)`: kind is `pass`, `retry` or `unsound`, decided by
    the grader's own judgments (`decide_by_grader`). `policy` is the
    `seams_block` setting.

    There was a second decision here until 2026-09-24: `automod.review.policy:
    table`, the incident-by-incident rules the grader policy replaced on
    2026-09-12. Production had not run it since; it survived only as the
    fixture most review tests ran under, and was retired on Alan's ruling.
    """
    return decide_by_grader(parsed, prechecks, amendments,
                            attempt=attempt, policy=policy)


def summarize_clauses(parsed: dict) -> str:
    counts = {k: 0 for k in CLAUSE_VERDICTS}
    for c in parsed["clauses"]:
        counts[c["verdict"]] += 1
    return ", ".join(f"{v} {k}" for k, v in counts.items() if v)


def summarize_clause_rows(clauses: object) -> str:
    """The same counts over verdict rows read back off disk — `"5 met of 5"`,
    `"2 met, 1 partial, 1 unmet, 1 post_landing of 5"`, and `""` for no rows.

    `summarize_clauses` words a grade this process just parsed; this one is handed
    the `clauses` list of a `gate.json` some other process wrote (#2448), which is
    data on disk and not a parse of this module's schema, so nothing in it may
    raise: a row that is not an object is skipped, an unknown verdict is counted
    under its own name instead of a `KeyError`, and an empty or absent list is
    answered with `""` rather than `"0 met of 0"` — so a reader can tell "no grade
    was recorded" from "the grade recorded met nothing".
    """
    rows = [c for c in clauses if isinstance(c, dict)] if isinstance(clauses, list) else []
    if not rows:
        return ""
    counts: dict[str, int] = {}
    for row in rows:
        verdict = str(row.get("verdict") or "").strip().lower() or "ungraded"
        counts[verdict] = counts.get(verdict, 0) + 1
    named = [f"{counts[v]} {v}" for v in CLAUSE_VERDICTS if counts.get(v)]
    named += [f"{n} {v}" for v, n in sorted(counts.items()) if v not in CLAUSE_VERDICTS]
    return f"{', '.join(named)} of {len(rows)}"


# ── 2026-12-24: reading the verdicts the rung already paid for ─────────────
#
# `scratch/review/review-the-review-rung.md` finding 1: the gate's client hung
# up at `REVIEW_TIMEOUT_S` while the grader was inside a long Bash test run, and
# in 27 of 28 such sessions the turn went on to a complete structured verdict
# that no reader ever opened. The grader writes that verdict onto its own
# session file (the final assistant row's `structured`, beside
# `stats.structured_error` — `app/routers/messages.py` persists the same dict
# it sends in `done`), so reading it needs no backend call at all.

def _review_cfg(key: str, default):
    """`automod.review.<key>` from config, or `default`. Never raises."""
    try:
        from app.config import CONFIG
        return ((CONFIG.get("automod") or {}).get("review") or {}).get(key, default)
    except Exception:  # noqa: BLE001 — an unreadable config is the default
        return default


def _cfg_number(key: str, default: float) -> float:
    raw = _review_cfg(key, default)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return float(default)


def late_verdict_wait_s() -> float:
    """`automod.review.late_verdict_wait_s`, else `LATE_VERDICT_WAIT_S`; 0 = off."""
    return _cfg_number("late_verdict_wait_s", LATE_VERDICT_WAIT_S)


def run_tests_timeout_s() -> int:
    """`automod.review.run_tests_timeout_s`, else `RUN_TESTS_CALL_TIMEOUT_S`; 0 = no cap."""
    return int(_cfg_number("run_tests_timeout_s", RUN_TESTS_CALL_TIMEOUT_S))


def is_grader_timeout(error: object) -> bool:
    """Whether a `run_grader` error is the client clock running out.

    Both spellings the ledger carries: `review exceeded 600.0s` (the wall clock)
    and `TimeoutError: timed out` / `The read operation timed out` (the socket).
    A backend that is still landing is `_is_unavailable`, not this."""
    e = str(error or "").lower()
    return "review exceeded" in e or "timed out" in e


def row_is_grader_timeout(row: dict) -> bool:
    """A `review` ledger row that recorded a grader timeout, new shape or old."""
    if not isinstance(row, dict) or row.get("ok"):
        return False
    return (row.get("blocker_kind") == BLOCKER_GRADER_TIMEOUT
            or (not row.get("unreliable") and not row.get("operator_hold")
                and is_grader_timeout(row.get("error"))))


def session_verdict(sessions_dir: Path | str, session_id: str) -> dict | None:
    """The finished turn's answer off a grader's session file, or None.

    None while the turn is still running (no final row yet), when the file is
    missing, or when it is caught mid-write. A final row is the assistant row
    whose `stats` carries `num_turns` — the one the router writes when the turn
    ends — and one grading session holds one turn, so the newest such row is
    the answer. Returns `{structured, structured_error, text, finished}`;
    `structured` is None for a turn that ended without one, which is a finished
    answer too (the caller stops waiting).
    """
    if not session_id:
        return None
    path = Path(sessions_dir) / f"{session_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for row in reversed(data.get("messages") or [] if isinstance(data, dict) else []):
        if not isinstance(row, dict) or row.get("role") != "assistant":
            continue
        stats = row.get("stats")
        if not isinstance(stats, dict) or "num_turns" not in stats:
            continue
        structured = row.get("structured")
        if not isinstance(structured, dict):
            structured = stats.get("structured") if isinstance(stats.get("structured"), dict) else None
        text = ""
        content = row.get("content")
        if isinstance(content, list):
            text = "".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
        elif isinstance(content, str):
            text = content
        return {"structured": structured,
                "structured_error": str(stats.get("structured_error") or ""),
                "text": text, "finished": True,
                "cancelled": bool(row.get("cancelled"))}
    return None


def await_late_verdict(report: dict, *, sessions_dir: Path | str | None = None,
                       budget_s: float = LATE_VERDICT_WAIT_S,
                       poll_s: float = LATE_VERDICT_POLL_S, stream=None) -> bool:
    """Read a timed-out grade's verdict where the grader left it. Never raises.

    Waits up to `budget_s` for either the stream reader (`stream`, the watch
    `_grade_once` returned, which may still take the `done` frame) or the
    session file to show the finished turn. On a verdict `report` becomes the
    `ok` answer it would have been had the client waited, with `late_verdict`
    saying where it came from and how late; a turn that finished WITHOUT a
    verdict ends the wait at once with that turn's own `structured_error`. On
    neither, `report` keeps its timeout and `late_verdict.recovered` is False.
    `budget_s` 0 is one look and no wait — what the gate does at a join.
    """
    session_id = str(report.get("session_id") or "")
    sessions_dir = sessions_dir or report.get("sessions_dir") or ""
    started = time.monotonic()
    deadline = started + max(0.0, float(budget_s))
    timeout_error = str(report.get("error") or "")
    while True:
        found = None
        via = ""
        if stream is not None and getattr(stream, "finished", None) is not None \
                and stream.finished.is_set() and stream.done is not None:
            found = {"structured": stream.done.get("structured"),
                     "structured_error": str(stream.done.get("structured_error") or ""),
                     "text": str(stream.done.get("response") or ""),
                     "stop_reason": stream.done.get("stop_reason"), "_done": stream.done}
            via = "stream"
        elif sessions_dir and session_id:
            found = session_verdict(sessions_dir, session_id)
            via = "session"
        if found is not None:
            waited = round(time.monotonic() - started, 1)
            if isinstance(found.get("structured"), dict):
                if "_done" in found:
                    _apply_done(report, found["_done"])
                else:
                    report["structured"] = found["structured"]
                    report["structured_error"] = found.get("structured_error") or ""
                    report["text"] = found.get("text") or report.get("text") or ""
                report["ok"] = True
                report["error"] = ""
                report.pop("blocker_kind", None)
                report["late_verdict"] = {"recovered": True, "via": via, "waited_s": waited,
                                          "timeout_error": timeout_error[:200]}
                return True
            # The turn ended and left no verdict: that is the answer, and waiting
            # longer reads the same row.
            why = found.get("structured_error") or "turn ended without a structured review"
            report["error"] = f"{timeout_error}; the turn then ended without a verdict ({why})"[:400]
            report["late_verdict"] = {"recovered": False, "via": via, "waited_s": waited,
                                      "finished": True}
            return False
        now = time.monotonic()
        if now >= deadline:
            report["late_verdict"] = {"recovered": False, "waited_s": round(now - started, 1),
                                      "finished": False}
            return False
        time.sleep(max(0.0, min(float(poll_s), deadline - now)))


#: `external_reason` per `blocker_kind`, the sentence `gate.rung_review` records
#: on an ungraded review. "grader unreachable" stays the word for the rest.
REVIEW_EXTERNAL_REASONS = {BLOCKER_OPERATOR_HOLD: "operator hold",
                           BLOCKER_GRADER_TIMEOUT: "grader timed out",
                           BLOCKER_GRADER_DISAGREEMENT: "grader disagreed with itself on this head"}
#: `retry_after_s` per `blocker_kind`. A hold is a person's, and the one that
#: started all this lasted 27 h 21 m: 4 rounds re-gated 3-6 times each within
#: minutes and were abandoned with green tests, so the hint is half an hour
#: rather than the two minutes an engine blip needs.
REVIEW_RETRY_AFTER_S = {BLOCKER_OPERATOR_HOLD: 1800, BLOCKER_GRADER_TIMEOUT: 120,
                        BLOCKER_GRADER_DISAGREEMENT: 120}
REVIEW_RETRY_AFTER_DEFAULT_S = 120


def review_blocker_kind(res: dict) -> str:
    """The contract's `blocker_kind` for an ungraded `run_grader` answer, or ""."""
    if not isinstance(res, dict) or res.get("ok"):
        return ""
    if res.get("operator_hold") or OPERATOR_HOLD_ERROR in str(res.get("error") or ""):
        return BLOCKER_OPERATOR_HOLD
    if res.get("blocker_kind") == BLOCKER_GRADER_TIMEOUT or is_grader_timeout(res.get("error")):
        return BLOCKER_GRADER_TIMEOUT
    return ""


def review_retry_after_s(kind: str) -> int:
    return int(REVIEW_RETRY_AFTER_S.get(kind, REVIEW_RETRY_AFTER_DEFAULT_S))


def disagreement_blocker_on_head(prior: list[dict], head: str) -> dict | None:
    """A prior `grader_disagreement` external-blocker row on THIS head, or None.

    #5424: when one head has two grades that disagree (one pass, one refuse),
    the refusal whose paired grade passed is returned as an external blocker
    that spends no review attempt. The blocker is bounded per head: repeated
    disagreements on the same head do not each fire a new blocker — the first
    one is recorded on the ledger and the next gate of the same unchanged head
    is answered from it.
    """
    if not head:
        return None
    for e in reversed(prior):
        if (e.get("event") == "review"
                and e.get("blocker_kind") == BLOCKER_GRADER_DISAGREEMENT
                and str(e.get("head") or "") == head):
            return e
    return None


def cited_pre_existing(structured, pre_existing, *, worktree=None, changed=()) -> list[str]:
    """The test-node citations in a raw grader object that lean on a failure the
    tests rung passed over as pre-existing — the same per-citation reading
    `parse_review` vetoes with (`_cites_pre_existing`, after `_bare_node_target`).

    The gate asks it of a prefetched verdict whose grader was not told which
    failures predate the round (finding 3, 2026-12-24): only when one of ITS
    citations is such a node is a told grader worth a second turn.
    """
    if not isinstance(structured, dict) or not pre_existing:
        return []
    pre = {str(n) for n in pre_existing}
    out: list[str] = []
    for raw in structured.get("clauses") or []:
        if not isinstance(raw, dict):
            continue
        for tok in str(raw.get("test_node_id") or "").replace(",", " ").split():
            target = (_bare_node_target(tok, worktree=Path(worktree), changed=set(changed))
                      if worktree else tok)
            if _cites_pre_existing(target, pre) and target not in out:
                out.append(target)
    return out


#: How many ledger rows the review rung reads back. `state.read_events` decodes
#: the file once per change and slices, so the window costs a slice, not a read;
#: it was 1,000 until 2026-12-24, which this week was 21-48 h of ledger, so a
#: round re-gated after a long hold lost its own prior reviews and its patch-id
#: reuse (finding 12). The live file rotates monthly, which is the real bound.
REVIEW_LEDGER_SCAN = 1_000_000


def verdict_cache_on() -> bool:
    """`automod.review.verdict_cache`, default on (gate.py's verdict cache)."""
    return bool(_review_cfg("verdict_cache", True))


def hold_precheck_on() -> bool:
    """`automod.review.hold_precheck`, default on (`gate.Gate._review_hold_answer`)."""
    return bool(_review_cfg("hold_precheck", True))


# ── finding 7 (2026-12-24): a `met` stands on a node that exists and passed ──
#
# `_node_rail` checked only the FILE part of `test_node_id` against the changed
# tests, so `tests/test_automod_review.py::test_this_node_does_not_exist_anywhere_zzz`
# with `evidence_path: CLAUDE.md` and `how_verified: read` stood as `met`. Live
# rate 1 of 390 node citations (SM_20261219_020408 clause 5, a pass). Two checks,
# per `::` citation: its function is DEFINED at the graded head, and where the
# tests rung's per-node junit results for its file are in hand, it PASSED there.
# `automod.review.node_rail_strict: false` turns both off.

def node_rail_strict() -> bool:
    return bool(_review_cfg("node_rail_strict", True))


def _cited_node_tokens(node: str, *, worktree: Path, changed) -> list[str]:
    """Every `path::…::name` a `test_node_id` names, bare names resolved first."""
    out: list[str] = []
    for tok in str(node or "").replace(",", " ").split():
        target = _bare_node_target(tok, worktree=worktree, changed=changed)
        target = target.strip("`'\"(),;")
        if "::" in target and target not in out:
            out.append(target)
    return out


def _node_parts(target: str) -> tuple[str, str, str]:
    """`(file, name, name_with_params)` of one `path::…::name[params]` citation."""
    file_part = _trim_citation_prefix((target.split("::", 1)[0].strip().split() or [""])[0])
    last = target.rsplit("::", 1)[-1].strip().strip("`'\"(),;")
    return file_part, last.split("[", 1)[0], last


def undefined_test_nodes(node: str, *, worktree: Path, changed=()) -> list[str]:
    """The cited nodes whose function no `def` defines in their file at the graded head.

    Only a citation whose file exists is judged here: a file that is not there is
    the phantom-file rail's (`_test_file_cited`), which voids rather than downgrades.
    """
    worktree = Path(worktree)
    out: list[str] = []
    for target in _cited_node_tokens(node, worktree=worktree, changed=changed):
        rel, name, _ = _node_parts(target)
        if not rel or not re.fullmatch(r"[A-Za-z_]\w*", name or ""):
            continue
        try:
            body = (worktree / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not re.search(r"^\s*(?:async\s+)?def\s+" + re.escape(name) + r"\s*\(", body, re.M):
            out.append(target)
    return out


def junit_node_results(reports) -> dict[str, dict[str, set[str]]]:
    """`{file: {name: {kinds}}}` over the tests rung's junit reports, or `{}`.

    Read through `predating._read_report` / `_file_of`, the reader the rung's own
    lineage check uses, so the two cannot disagree about what a report says. A
    report that does not read contributes nothing: an unreadable report is no
    evidence, never a failure.
    """
    from scripts.automod import predating as PR  # noqa: PLC0415 — only the gate asks
    out: dict[str, dict[str, set[str]]] = {}
    for path in reports or []:
        nodes, why = PR._read_report(Path(path))
        if why:
            continue
        for n in nodes:
            rel = PR._file_of(n.get("file") or "", n.get("classname") or "", set())
            if rel and n.get("name"):
                out.setdefault(rel, {}).setdefault(str(n["name"]), set()).add(str(n["kind"]))
    return out


def unpassed_test_nodes(node: str, results: dict, *, worktree: Path,
                        changed=()) -> list[tuple[str, str]]:
    """`(citation, what the tests rung recorded)` for each cited node whose FILE the
    rung ran but which did not pass there. A file the rung did not run is not judged."""
    if not results:
        return []
    out: list[tuple[str, str]] = []
    for target in _cited_node_tokens(node, worktree=Path(worktree), changed=changed):
        rel, base, full = _node_parts(target)
        ran = results.get(rel)
        if not ran:
            continue
        kinds: set[str] = set()
        for name, seen in ran.items():
            if name == full or ("[" not in full and name.split("[", 1)[0] == base):
                kinds |= set(seen)
        if "passed" in kinds:
            continue
        out.append((target, "/".join(sorted(kinds)) if kinds else "not in its run"))
    return out


# ── finding 9 (2026-12-24): the grader's agreement with itself ─────────────
#
# Pairing each discarded prefetch verdict with the serial re-grade of the same
# head, 7 of 49 round decisions differed (3 pass to refuse, 4 refuse to pass) and
# clause agreement was 184/202. Where the rung holds both verdicts of one head
# — a prefetch discarded for citing a pre-existing node, then the told re-grade —
# the comparison is free, so it rides the review row as `self_agreement`.

def _raw_decision(structured: dict) -> tuple[str, dict[int, str]]:
    """`(pass|refuse, {clause: verdict})` read off a raw grader object — the
    grader's own answer, before any Python rail, which is what a re-ask varies."""
    grouped: dict[int, list[dict]] = {}
    for raw in structured.get("clauses") or []:
        if not isinstance(raw, dict):
            continue
        try:
            idx = int(raw.get("clause") or 0)
        except (TypeError, ValueError):
            continue
        if idx >= 1:
            grouped.setdefault(idx, []).append(raw)
    verdicts = {i: str(merge_clause_verdicts(es).get("verdict") or "").strip().lower()
                for i, es in sorted(grouped.items())}
    sound = str(structured.get("premise") or "").strip().lower() == "sound"
    ok = sound and bool(verdicts) and all(v in ("met", "post_landing") for v in verdicts.values())
    return ("pass" if ok else "refuse"), verdicts


def self_agreement(first: dict | None, second: dict | None, *,
                   first_session: str = "") -> dict | None:
    """How two grades of one question agree, or None unless both are objects."""
    if not isinstance(first, dict) or not isinstance(second, dict):
        return None
    d1, v1 = _raw_decision(first)
    d2, v2 = _raw_decision(second)
    both = sorted(set(v1) | set(v2))
    return {"other_session": str(first_session or ""),
            "decisions": [d1, d2], "decision_agrees": d1 == d2,
            "clauses_agree": sum(1 for i in both if v1.get(i) == v2.get(i)),
            "clauses": len(both)}
