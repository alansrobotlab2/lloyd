"""The `arch-review:` comment in `config.yaml` must describe the rails the source
runs today, not the ones it ran when the block was written.

The block came in with f80c9d00 (2026-09-11) and `git log -S"skills/ and autonomy/"
-- config.yaml` returned that one commit and nothing after it: the sentence sitting
over the knobs a person actually edits (`enabled`, `daily_max`,
`max_delta_lines`) was never touched, while the code it tunes moved twice.

- **#709** turned the vault sweep inside out. It used to be an allow-list, so
  anything outside the named prefixes was unprotected *by omission*; it is now a
  deny-list — the sweep subtracts `VAULT_UNSWEPT_PREFIXES` (today
  `("backlog/",)`) from the whole vault, so `knowledge/`, `memory/`, `plans/` and
  the daily notes are all swept. The comment named two directories — `skills/` and
  `autonomy/` — which reads as a claim that the rest of the vault survives a review
  turn. It does not.
- **The same change's other half went the opposite way.** A vault `autonomy/` path
  is the autonomy scheduler's own bookkeeping, so `revert_strays` reports it with
  action `kept (scheduler-owned)` — driven by `SCHEDULER_OWNED_VAULT_PREFIXES` —
  instead of restoring it, because checking out a task file un-runs a finished run
  and re-arms the task (the file's own example is task #82, which dispatched twice
  on the night of 2026-09-08). The comment filed that path under "reverts", which
  is the opposite verdict to the one the code reaches.
- **b377bea5 (2026-10-25, #3338)** added `keep_rejected` and the shortened rest
  (`REJECT_REST_SECONDS`, `MAX_REJECT_REQUEUES`, written by `_rest_fields`), so a
  bound refuses the *commit* and keeps the *correction*. "throws away a diff" is
  the pre-#3338 behaviour, and the reason it was removed is the 2026-09-25 Ingest
  corrections, which were refused for one hunk and survived nothing.

`architecture/arch-review.md` carries the current version of all three clauses and
is guarded by `tests/test_architecture_coverage_doc_claims.py`. `config.yaml` is the
surface a person reads before changing a knob and nothing guarded it — the #1759
asymmetry again, one surface corrected and the other left to rot.

The ban reads the **raw bytes** of `config.yaml`. `yaml.safe_load` drops every
comment, so a test written against the parsed mapping would pass whatever this
comment said; `test_the_parsed_mapping_cannot_see_the_block_at_all` is the standing
control for that, and `test_config_yaml_still_parses` is the one for the other
direction — a comment edit that mangles the file.
`test_the_owners_the_block_names_say_what_the_block_says` closes the seam the
rewrite opens: the comment now points
at code owners instead of listing directories, so the test checks the owners still
say what the comment claims, which is the failure mode of naming an owner and then
letting it move.

Style follows `tests/test_stale_mtls_comment_claims.py`: name the corpus, assert it
is present and non-empty before anything is searched, and put a positive control
beside every zero-hit ban so an empty result can only mean clean prose.

The ban is not only the arch-review block any more. #4394 found a second comment in
this file — the block over `prefetch.followup.focus_legs` — telling a reader to run
`eval/run_prefetch_followup_eval.py --arms raw,focus` when that runner declares the
singular `--arm`, so the copy-paste returns an argparse exit 2 and no numbers. The
file's subject is the same one widened: `config.yaml` is read before a knob is turned,
and a command line in it that cannot run is the same defect as a rail description that
is no longer true, so `STALE_PHRASES` carries both kinds and `BROKEN_COMMAND_PHRASES`
says why the command half is a literal rather than the token `--arms`.

#5325 widened it a third way, and this one is the reason the file exists at all. The
same follow-up block said `OFF: the A/B is not run yet` for three weeks after #4296's
owed-check had run the A/B twice, byte-identical, on 2026-11-27 and come home with
numbers that satisfy the block's own adoption rule. A rail claim and a broken command
both have code to diff against; a sentence about whether an experiment has happened
has none, so nothing could notice and the only durable record of the run was an
`owed_settled` ledger row on a closed item. `UNRUN_EXPERIMENT_PHRASES` bans that claim,
and the positive nodes beside it (`test_the_followup_block_says_the_a_b_ran_and_names_its_numbers`
and `test_the_followup_block_s_pointers_resolve`) are what stop the ban being the whole
fix: deleting the sentence would leave the reader of the switch with no reason at all
for the shipped `false`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config.yaml"
MODULE = REPO / "workers" / "sources" / "arch_review.py"

#: The two clauses the sentence carried that the code no longer honours. Banned
#: across the whole raw file, not just this block: the fix is not a rewrite of one
#: paragraph, it is that config.yaml must not contain either claim anywhere.
RAIL_CLAIM_PHRASES = (
    "skills/ and autonomy/",
    "throws away a diff",
)

#: #4394's entry, and it is banned as ONE LITERAL COMMAND rather than as the bare
#: token `--arms`, which is the difference between fixing this and breaking something.
#: config.yaml carries two commands that use that token and only one is wrong:
#: `eval/run_prefetch_cost_eval.py --arms injected,desc_push,desc_pull` is correct,
#: because that runner declares the plural (`ap.add_argument("--arms", ...)` at
#: eval/run_prefetch_cost_eval.py:875). The follow-up runner declares the singular at
#: eval/run_prefetch_followup_eval.py:384, so the plural there is an argparse exit 2
#: and no numbers — pinned by a real parser call in tests/test_prefetch_followup_eval.py.
#: A token ban would have broken the working line to fix the broken one.
BROKEN_COMMAND_PHRASES = (
    "--arms raw,focus",
)

#: #5325's entry, and the third kind of stale claim this file has caught. The block
#: over `prefetch.followup.focus_legs` carried "OFF: the A/B is not run yet" from
#: commit 384360370 (the commit that introduced the arm) through 2026-12-19, which is
#: after #4296's owed-check ran that A/B twice on 2026-11-27 — so for a month the
#: comment over the switch described a measurement that had already happened as one
#: that had not, and the numbers that would have contradicted it sat in a vault ledger
#: row. Banned file-wide like the other two, because the rule is not "fix that
#: paragraph" but "config.yaml must not describe a run that happened as one that has
#: not". The literal is the whole clause and not the fragment `not run yet`, which is
#: ordinary honest prose elsewhere on this box (`app/autonomy.py`'s catch-up message,
#: `scripts/mine-trajectories.py`'s empty-bucket note) and a fragment ban would have
#: reached into those for nothing.
UNRUN_EXPERIMENT_PHRASES = (
    "the A/B is not run yet",
)

STALE_PHRASES = (RAIL_CLAIM_PHRASES + BROKEN_COMMAND_PHRASES
                 + UNRUN_EXPERIMENT_PHRASES)

#: What the ban fires on, kept here so the positive control and the ban are the
#: same code path — a control that searches differently than the ban proves nothing.
def _stale_hits(text: str) -> list[str]:
    return [p for p in STALE_PHRASES if p in text]


def _raw() -> str:
    """The raw text of config.yaml.

    Bytes-then-decode rather than `read_text()` so the file's existence and
    readability are the same failure the ban would report, and the size assertion
    below is about the same bytes the ban searched.
    """
    assert CONFIG.is_file(), f"{CONFIG} is not a file — this test would vacuously pass"
    text = CONFIG.read_bytes().decode("utf-8")
    assert len(text) > 100_000, (
        f"config.yaml read back as {len(text)} chars; the file is 163,101 bytes with "
        "#4059's rewrite in it, so this is a truncated read or the wrong file, and a "
        "zero-hit ban would mean nothing")
    assert "arch-review:" in text, (
        "the corpus does not contain the arch-review block at all: reading the wrong "
        "file, not a clean config")
    return text


def _block() -> str:
    """The comment block immediately above the `arch-review:` mapping key.

    The ban is over the whole file, but the positive clauses have to be about
    THIS comment — a rewrite that moved the prose into an unrelated comment, or
    into the architecture doc, would satisfy a `raw_text contains` assertion while
    leaving the block over the knobs still wrong. So: walk backwards from the key
    over contiguous comment lines and return them with the `# ` stripped, joined
    into one string so sentence-level assertions see the prose as a reader does.
    """
    lines = _raw().splitlines()
    try:
        key = next(i for i, l in enumerate(lines) if l == "    arch-review:")
    except StopIteration:
        raise AssertionError("no `    arch-review:` key line in config.yaml") from None
    start = key
    while start > 0 and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    body = [l.lstrip()[1:].lstrip() for l in lines[start:key]]
    assert len(body) >= 20, (
        f"the comment above `arch-review:` is {len(body)} lines; #4059 left 28, so the "
        "block has been cut down or detached from its key, and a reader of the knobs "
        "would not see the rails")
    joined = " ".join(body)
    assert "architecture review unit" in joined, (
        "the block above the key is not the arch-review prose this test is about — "
        "the positive assertions below would be grading some other comment")
    return joined


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def _sentence_naming(token: str) -> str:
    """One sentence of the block that names `token`, or a failure.

    Per sentence, not per block: the clauses of #4059 are each satisfied by ONE
    sentence saying one thing. A block that mentions the sweep in one sentence and
    `autonomy/` in another has stated neither direction.
    """
    hits = [s for s in _sentences(_block()) if token in s]
    assert hits, f"no single sentence of the arch-review block names {token!r}"
    assert len(hits) == 1, (
        f"{len(hits)} sentences name {token!r}; the block re-states it, so which one "
        "carries the claim is ambiguous")
    return hits[0]


# --- clause 1: every stale claim is gone from the whole file ------------------

def test_the_stale_claims_are_gone_from_config():
    """Nothing in `STALE_PHRASES` appears anywhere in the raw file: the two rail
    claims, #4394's command and #5325's unrun-A/B claim — four literals in three
    groups. The first is the pre-#709 allow-list; the second is
    pre-#3338; the third is `--arms raw,focus`, a command line the runner cannot
    parse; the fourth is a run described as one that has not happened. All four are
    banned file-wide rather than pinned out of one block,
    because the rot this file exists for is a comment that drifted away from the code
    it names and nothing noticed: a re-wording that keeps the claim in another
    sentence is the same bug, and a command that moved blocks is still a command a
    reader will copy.
    """
    assert _stale_hits(_raw()) == [], (
        "config.yaml still claims the rail reverts the vault's skills/ and autonomy/ "
        "list, or that a bound throws a diff away, or still prints the follow-up A/B "
        "with a flag its runner does not take — see the module docstring and "
        "BROKEN_COMMAND_PHRASES for which code moved and when")


def test_the_rail_claim_ban_is_not_vacuous():
    """The positive control #1823 asks for: the same `_stale_hits` call that
    returns `[]` above must fire on the sentence it is meant to catch, verbatim.
    Without this, a renamed constant or a typo in `STALE_PHRASES` turns clause 1
    into a permanent pass, which is exactly how the comment came to be trusted.

    The expected list is the two rail phrases, not all of `STALE_PHRASES`: this is
    the sentence that carried the RAIL claims, and naming the full tuple would make
    the assert pass only if the command literal also turned up in a sentence about
    vault sweeps, which would be a coincidence rather than a control.
    """
    old_sentence = (
        "The source reverts every other write in this repo and in the vault's "
        "skills/ and autonomy/, throws away a diff that breaks its bounds, and "
        "commits the doc to main itself — the model never runs git.")
    assert _stale_hits(old_sentence) == list(RAIL_CLAIM_PHRASES), (
        "the banned phrases no longer match the sentence they were written to ban, "
        "so clause 1 has stopped meaning anything")


def test_the_broken_command_ban_is_not_vacuous():
    """#4394 clause 2, and the same instrument as the control above — `_stale_hits`,
    the ban's own search function, so this cannot report a hit the ban would miss.

    The text is the line config.yaml actually carried, quoted verbatim off the line
    as shipped, and the expectation is ONE hit naming the command: `--arm` singular
    must not fire, and the correct cost-eval line must not either. That second half
    is why the ban is a phrase and not the token — feeding the ban the line that has
    to survive is the only way to show it survives.
    """
    broken_line = (
        "  # --arms raw,focus` over `eval/prefetch_followup_queries.yaml` decides, "
        "and those")
    assert _stale_hits(broken_line) == ["--arms raw,focus"], (
        "the command ban no longer fires on the line it was written to catch, so "
        "clause 1 would pass over a config that still tells a reader to run a command "
        "that exits 2")
    surviving_line = (
        "  # eval/run_prefetch_cost_eval.py --arms injected,desc_push,desc_pull.")
    assert _stale_hits(surviving_line) == [], (
        "the ban now fires on the correct plural too, which means it is banning the "
        "token and would have broken a working command line to fix a broken one")


def test_the_unrun_experiment_ban_is_not_vacuous():
    """#5325 clause 3, and the third pass of the same instrument — `_stale_hits`, the
    ban's own search function, so this cannot report a hit the ban would miss.

    The positive text is the line config.yaml actually shipped, quoted verbatim off
    `config.yaml:2140` as it stood at #5325's triage, and the expectation is exactly
    ONE hit: the ban fires on the claim, not on the sentence around it.

    The negative half is the part that matters most here. `architecture/subliminal.md`
    carries the dated spelling `A/B unrun` inside a paragraph that re-measures itself
    three sentences later, and that prose is legitimate history — a ban that swept the
    short spelling would turn corrected history into a violation and get the paragraph
    deleted instead of left alone. Note also what the ban is NOT: a case-insensitive or
    fragment match, which is why the two neighbours above it are literals too.
    """
    stale_line = (
        "  # either way. OFF: the A/B is not run yet. The command that decides is")
    assert _stale_hits(stale_line) == ["the A/B is not run yet"], (
        "the ban no longer fires on the sentence it was written to catch, so clause 1 "
        "would pass over a config that still tells a reader the A/B is pending when "
        "#4296's owed-check settled it on 2026-11-27")
    dated_history = (
        "**Query (#4032, shipped off):** the A/B unrun as of 2026-11-20; re-measured "
        "2026-12-19 and the arm is still off on a ruling whose numbers were never "
        "published.")
    assert _stale_hits(dated_history) == [], (
        "the ban now fires on the short dated spelling `A/B unrun`, which is legitimate "
        "dated history in architecture/subliminal.md and would have that paragraph "
        "deleted rather than left as the record it is")


# --- clause 1's positive half: the block over followup.focus_legs --------------

def _followup_block() -> str:
    """The comment block above the `followup:` key that holds `focus_legs`, joined.

    Same reason `_block()` exists for the arch-review knobs: a `raw_text contains`
    assertion would be satisfied by the command appearing in any comment in a
    1,860-line file, while the block over the key — the one a person reads before
    flipping the switch — stayed broken. Walking back from the key over contiguous
    comment lines grades the prose where it is read.
    """
    lines = _raw().splitlines()
    try:
        parent = next(i for i, l in enumerate(lines) if l == "  followup:")
    except StopIteration:
        raise AssertionError("no `  followup:` key line in config.yaml") from None
    assert any(l.startswith("    focus_legs:") for l in lines[parent + 1:parent + 4]), (
        "`followup:` no longer holds `focus_legs:` as its key, so the block above it is "
        "not the block over the switch this node grades")
    start = parent
    while start > 0 and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    body = [l.lstrip()[1:].lstrip() for l in lines[start:parent]]
    assert len(body) >= 8, (
        f"the comment above `followup:` is {len(body)} lines; #4032 left 8, so the "
        "block has been cut down or detached from its key and a reader of the switch "
        "would not see the experiment's terms")
    joined = " ".join(body)
    assert "#4032" in joined, (
        "the block above the key is not the #4032 follow-up prose this node is about — "
        "the assertions below would be grading some other comment")
    return joined


#: The two fragments the block over the switch ended with until #5326 adopted the arm:
#: an admission that the ruling had not been made, and the false shipped value that
#: admission explained. Block-scoped (unlike `STALE_PHRASES`, which is a file-wide ban),
#: because a comment elsewhere may legitimately say a ruling is still owed.
_UNMADE_RULING_CLAIMS = (
    "the ship-or-not ruling was never made",
    "which is why this still ships",
)

#: What the block says instead, as the one wording this file grades. Pinned literally so
#: a block that quietly goes back to silence about the decision cannot pass by naming
#: the command and the numbers alone.
ADOPTED_DECISION_CLAUSE = "the key is therefore ON"


def _unmade_ruling_claims(block: str) -> list[str]:
    """Which "the decision is still owed" fragments a block carries. Out of the node for
    the reason every other ban here has a helper: the ban and its control must be one
    code path.
    """
    return [s for s in _UNMADE_RULING_CLAIMS if s in block]


def test_the_followup_block_names_the_command_the_runner_accepts():
    """#4394 clause 1, positive half: the block over `focus_legs: true` prints the
    command that re-runs the A/B behind it.

    Banning the wrong string is only half of it — the reader of this block is being
    told what to run to check a retrieval experiment that is now shipped on, so the
    block must carry `eval/run_prefetch_followup_eval.py --arm raw,focus` contiguously,
    the way it can be copied, and must not carry the plural form of it. The flag itself
    is the runner's to own; tests/test_prefetch_followup_eval.py asks its parser, and
    `app/prefetch.py`'s copy of the same command is pinned there.
    """
    block = _followup_block()
    assert "eval/run_prefetch_followup_eval.py --arm raw,focus" in block, (
        "the block over `focus_legs:` no longer prints the command that decides the "
        f"arm: {block[:200]}…")
    assert "--arms raw,focus" not in block, block[:200] + "…"


def test_the_followup_block_says_the_a_b_ran_and_names_its_numbers():
    """#5325 clause 2, positive half: the block over a shipped-on arm has to say
    what is known about it, not merely stop lying.

    The ban in clause 1 is not enough on its own — a block that went silent about the
    experiment would pass it while leaving the person holding the switch with no
    reason for the shipped value and no idea where to look. So the block must carry
    the date the A/B ran, the two target rates it came back with, and the file that
    holds them. The four figures are asserted as the ledger writes them, because a
    block that named a date and no numbers would let a later reader re-run the A/B
    without knowing what it was meant to reproduce.

    #5326 added the half that only becomes meaningful once the arm ships on: the block
    states the decision, so the two fragments that used to admit it had not been made
    are banned here (and checked against the sentence they were written for), and the
    one wording that replaces them is required. A flipped key under a comment that still
    says the ruling is owed is the same #5325 defect wearing the other sign.
    """
    block = _followup_block()
    assert "the A/B is not run yet" not in block, block[:200] + "…"
    assert "2026-11-27" in block, (
        "the block over `focus_legs:` does not date the A/B, so a reader cannot tell "
        "whether the shipped value predates or postdates the run")
    assert "#4296" in block, (
        "the block does not name where the run came from, which is the only route from "
        "the switch to the rule the numbers are judged against")
    for figure in ("0/3=0.00", "2/3=0.67", "8/9=0.89", "9/9=1.00"):
        assert figure in block, (
            f"the block no longer carries {figure}, so it no longer states that the "
            f"focus arm finished ahead on BOTH target rates: {block[:200]}…")

    # #5326: the key is now ON, so the block must carry the decision and must stop
    # carrying the two fragments that explained the shipped `false`. A flipped key under
    # a comment that still says the ruling is owed is the #5325 defect wearing the other
    # sign, and neither the figures nor the command would notice — hence both halves.
    assert _unmade_ruling_claims(block) == [], (
        "the block over a key that ships ON still admits the ruling was never made, "
        f"which is what the shipped value is now contradicted by: "
        f"{_unmade_ruling_claims(block)}")
    assert ADOPTED_DECISION_CLAUSE in block, (
        "the block no longer states the decision it is shipping on, so a reader holding "
        f"the switch cannot tell an adopted arm from an undecided one: {block[:200]}…")

    # Control for both halves, against the block as it stood before #5326 — written out
    # verbatim because the point is that this wording WAS in the file. Without it a
    # re-wording could quietly empty the tuple or pick a clause nothing else says.
    old_block = (
        "That rule is satisfied on the recorded numbers, yet the ship-or-not ruling was "
        "never made, which is why this still ships false and why the ruling is owed to "
        "#4296's owed-check rather than assumed here.")
    assert _unmade_ruling_claims(old_block) == list(_UNMADE_RULING_CLAIMS), (
        "the banned fragments no longer match the block they were written to catch, so "
        "this ban has stopped meaning anything")
    assert ADOPTED_DECISION_CLAUSE not in old_block, (
        "the required adopted-decision clause is already in the pre-#5326 wording, so it "
        "does not distinguish a ruled arm from an unruled one")


def test_the_followup_block_s_pointers_resolve():
    """The seam #5325 is really about: the block's claim is a POINTER, so the pointer
    has to resolve in the same tree.

    A comment that says "the numbers are in eval/measurements/<file>" is exactly as
    checkable as the file it names, and for a month it named a `<date>` placeholder
    that had never been written — which is why the sentence ban alone would not have
    caught this: the ban asks whether the file named in the comment exists, and nothing
    asked it. Here the block names a concrete dated artifact, so this node reads that
    artifact and requires the same four figures in it, which is the only way a comment
    and an artifact can be shown to agree rather than merely to both exist.
    """
    block = _followup_block()
    assert "eval/measurements/prefetch-followup-2026-11-27.md" in block, (
        "the block over `focus_legs:` no longer names the artifact that holds its "
        "numbers, so the pointer this clause exists to publish is missing again")
    artifact = REPO / "eval/measurements/prefetch-followup-2026-11-27.md"
    assert artifact.is_file(), (
        f"{artifact} is named over the switch but is not in the tree — the exact shape "
        "of the #5325 finding, where the promise outlived the measurement")
    text = artifact.read_bytes().decode("utf-8")
    for figure in ("0/3=0.00", "2/3=0.67", "8/9=0.89", "9/9=1.00"):
        assert figure in text, (
            f"the block quotes {figure} but {artifact.name} does not carry it, so "
            "comment and artifact disagree")


# --- clause 2: owners, not a directory list ----------------------------------

def test_the_block_names_both_code_owners():
    """The rewrite points at `VAULT_UNSWEPT_PREFIXES` and `keep_rejected` instead
    of re-listing directories. The standing rule behind #4059 is "name the owner
    instead of the list", because a list rots the moment the constant moves and a
    reader cannot tell which is stale.
    """
    block = _block()
    for owner in ("VAULT_UNSWEPT_PREFIXES", "keep_rejected"):
        assert owner in block, (
            f"the arch-review block no longer names {owner}; without the owner the "
            "comment is a list again, and lists are what rotted")


def test_the_owners_the_block_names_say_what_the_block_says():
    """The seam the rewrite opens: a comment that points at a constant is only
    true while the constant agrees. Read the module's own AST and check the four
    values the block quotes — the exempt prefixes, the scheduler-owned prefix, the
    rest interval and the re-queue cap — so a later change to any of them is a red
    node naming the comment, not another six weeks of a confident wrong sentence.
    """
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    consts: dict[str, object] = {}
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            consts[node.targets[0].id] = node.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)

    def literal(key: str):
        assert key in consts, f"{key} is not a module-level constant in arch_review.py"
        return ast.literal_eval(consts[key])

    assert literal("VAULT_UNSWEPT_PREFIXES") == ("backlog/",), (
        "the block says backlog/ is the only exempt prefix; that is now false, so the "
        "coverage sentence and the test have to be re-read together")
    assert literal("SCHEDULER_OWNED_VAULT_PREFIXES") == ("autonomy/",), (
        "the block says a vault autonomy/ path is the exception that is kept; the "
        "prefix set moved")
    def seconds(key: str) -> int:
        """An int literal or a `N * 86400` product — `literal_eval` folds Add/Sub of
        numbers but not Mult, and both constants here are written the second way."""
        v = consts.get(key)
        ok = ((isinstance(v, ast.Constant) and isinstance(v.value, int))
              or (isinstance(v, ast.BinOp) and isinstance(v.op, ast.Mult)
                  and isinstance(v.left, ast.Constant)
                  and isinstance(v.right, ast.Constant)))
        assert ok, f"{key} is neither an int literal nor a product of two literals"
        return (v.value if isinstance(v, ast.Constant)
                else v.left.value * v.right.value)

    assert seconds("REJECT_REST_SECONDS") == 4 * 86400, (
        "the block says the refused unit is re-queued in 4 days")
    assert seconds("MAX_REJECT_REQUEUES") == 2, (
        "the block says the shortened rest is capped at 2 refusals")
    assert "keep_rejected" in names and "revert_strays" in names, (
        "one of the two owners the block names is gone from the module")


# --- clause 3: the two directions the old sentence got backwards -------------

def test_the_block_says_a_vault_stray_outside_the_exempt_prefixes_is_reported_not_reverted():
    """#709's direction, re-pointed by #5168. The misleading half #709 fixed was
    that a stray into `knowledge/` or a daily note was thought to survive the turn
    *unseen*, and the fix was to watch the whole vault. #5168 changed what watching
    BUYS, not what it covers: a path-diff cannot tell this unit's write from the
    research worker's, so a watched vault path is booked as reported and left on
    disk, and only the entries this unit's own change ledger names are reverted.
    One sentence must therefore carry five things — the owner constant, a vault area
    outside the exemption, the exempt prefix, the reporting verb, and the negation.
    "booked" alone points a reader at a row that is not there; "reverted" alone is
    the claim whose `unlink` arm deleted three research notes on 2026-12-13.
    """
    s = _sentence_naming("VAULT_UNSWEPT_PREFIXES")
    assert re.search(r"\breport", s, re.I), (
        "the sentence that names the coverage constant never says such a path is "
        "reported, which is what watching a vault path buys since #5168")
    assert re.search(r"\b(?:not|never)\s+reverted\b", s, re.I), (
        "the sentence files a vault stray under reverts again — the wording that "
        "promised a reader the sweep would undo a write it could not attribute")
    assert "vault" in s, "the sentence does not say the vault is the watched area"
    watched = [a for a in ("knowledge/", "memory/", "plans/", "daily note") if a in s]
    assert watched, (
        "the sentence names the constant but no vault area it covers; the whole "
        "point of this clause is that a reader of THIS comment learns a write into "
        "`knowledge/`, `memory/`, `plans/` or a daily note is seen and booked")
    assert "backlog" in s, "the exempt prefix the constant names is not stated"


def test_the_block_says_a_vault_autonomy_stray_is_reported_and_left_alone():
    """The opposite direction, which the old comment had flatly wrong: `autonomy/`
    was filed under "reverts". Demanding the negation AND the reporting verb AND
    the owner is deliberate — "not reverted" alone could be a sentence about the
    scheduler's tree surviving for some other reason, and the reason (a second
    writer owns the path, so the run record carries the stray) is what stops a
    later reader from "fixing" it back.
    """
    s = _sentence_naming("autonomy/")
    assert re.search(r"\b(?:not|never)\s+reverted\b", s, re.I), (
        "the block files a vault autonomy/ stray under reverts again")
    assert re.search(r"\breport", s, re.I), (
        "the block does not say the path is reported to the run record instead")
    assert "SCHEDULER_OWNED_VAULT_PREFIXES" in s or "kept (scheduler-owned)" in s, (
        "the block gives the verdict without the owner or the action string, so a "
        "reader cannot check it or find the branch")


def test_the_block_says_a_bound_refusal_keeps_the_correction():
    """#3338's half of clause 2: the bound refuses the commit and keeps the edit.
    Asserted per sentence and against the re-queue, because "kept" without the
    cadence is still the old half-truth — the correction's value was that the unit
    comes back in days rather than a month.
    """
    s = _sentence_naming("keep_rejected")
    assert re.search(r"commit", s, re.I) and re.search(r"correction", s, re.I), (
        "the sentence does not distinguish the commit the bound refuses from the "
        "correction it keeps")
    assert "REJECT_REST_SECONDS" in s, "the re-queue the keep enables is not stated"


# --- clause 4: the instrument itself ----------------------------------------

def test_the_parsed_mapping_cannot_see_the_block_at_all():
    """Why the ban reads raw bytes. Load the same bytes through `yaml.safe_load`
    and show that neither the stale claim nor the new owners reach the parsed
    mapping: the mapping's `arch-review` value is seven tuning keys, and a test
    written against it would pass on a comment saying anything at all. This is the
    control that keeps "just read the config dict" from being re-proposed.
    """
    parsed = yaml.safe_load(_raw())
    block_keys = parsed["workers"]["sources"]["arch-review"]
    assert not any(isinstance(k, str) and k.startswith("#") for k in block_keys), (
        "comment lines are being parsed as keys, which means the file is malformed "
        "somewhere above and the block is not a comment block")
    seen = yaml.safe_dump(block_keys)
    for token in ("VAULT_UNSWEPT_PREFIXES", "keep_rejected", "skills/"):
        assert token not in seen, (
            f"{token} reached the parsed mapping, so this file's premise — that a "
            "comment-only pin cannot be asserted against the parsed config — is false")


def test_config_yaml_still_parses_and_gained_no_key():
    """The other direction of the same instrument: a comment edit is only safe if
    the file still loads and the `arch-review` mapping still holds exactly the
    knobs it held before. `#4059` is comment-only, and this node is what makes
    that claim checkable rather than asserted in a commit message.
    """
    parsed = yaml.safe_load(_raw())
    keys = set(parsed["workers"]["sources"]["arch-review"])
    # 17 keys, measured off this file at #4059.
    assert {"batch", "daily_max", "enabled", "groups", "inner_voice",
            "interval_seconds", "max_attempts", "max_delta_lines",
            "max_duration_seconds", "max_inflight", "max_open_items",
            "max_shrink_pct", "max_turns", "priority", "retry_spacing_seconds",
            "review_interval_days", "spawn_cap"} == keys, (
        f"the knob set moved ({len(keys)} keys); the block over it is prose for the "
        "person editing these, so it and this node both need re-reading against "
        "whatever changed")
