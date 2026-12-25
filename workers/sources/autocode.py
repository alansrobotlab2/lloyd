"""Implement a backlog item that triage has confirmed, through one automod round.

This is the only automated path from a backlog item to landed code, and it is
deliberately the last link in a chain with two gates in front of it:

  1. `autotriage` must have reached `confirmed` on the item, WITH an
     acceptance check. An item confirmed without one is skipped here, not
     guessed at: "what must become true for this to be done" is the contract
     the round is held to, and a round with no contract cannot fail.
  2. The self-modification loop must be free: enabled, not halted, not BROKEN,
     no promotion under observation, no rollback pending, no round open. That
     is re-checked at run time, because a queue item can sit for a while.

Then one turn, in a real session, following `automod-change-own-code`. The
turn opens the round, does the work, gates it, and either lands it or aborts.
Landing runs detached and the turn ends, exactly as it does when a human
drives it — the three rounds that proved the loop worked were driven this way
by hand, and this is that procedure with the human replaced by a queue.

One attempt per item, unattended. Whatever the turn concludes — landed,
aborted, gate failed, decided the item was not worth it after all — is
recorded and the item is not picked again by this source. A second attempt is
a human's decision.

Why this goes through `/api/message/stream` rather than `run_query`: Inner
Voice attaches in the chat endpoint and nowhere else (the note on
`workers.sources.*.inner_voice` in `config.yaml`), so the chat path is the only
one on which this source's `inner_voice: true` reaches the observer — off
2026-09-12, on again 2026-09-25 — and the only place a round's transcript lands
where anyone can read what the agent actually did. There was a harder version
of this reason until 2026-09-24: `automod_start` would not open a round for a
turn the observer had not attached. IV plan R5 retired it, and
`automod.require_inner_voice` is the key that would restore it — that defaults
false and is set in neither `config.yaml` nor `data/tool_overrides.yaml`, so
nothing on this path depends on it any more.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from workers.queue import WorkQueue, QueueItem, backlog_artifact, round_artifact

logger = logging.getLogger("lloyd-workers.automod")

NAME = "autocode"
#: A long-lived re-admitter: 60-100 iterations, each re-submitting a
#: 150-200k context (the 09-09 203k round missed at iterations 44 and 76).
#: Held by the pool's KV gate while the primary is over budget.
LONG_LIVED = True
# The queue dequeues `priority ASC`: a lower number runs sooner. Research and
# distill jobs sit at 70 and arrive every few minutes, so at 80 the first
# unattended round (job 4476, 2026-09-07) sat queued behind four of them with
# no path to a slot. One round every four hours, gated on the loop being free,
# is the rarest and most valuable job in this pool; it goes first.
DEFAULT_PRIORITY = 40
DEDUP_KEY = "autocode:round"


def round_depth(src_cfg: dict | None = None) -> int:
    """How many rounds may be open at once: `workers.sources.autocode.
    max_inflight`, the same key the queue's claim cap reads, so one number in
    config.yaml sets both. 1 when absent or unreadable — the loop's shape
    from its first day, and what to go back to once the board is caught up."""
    cfg = src_cfg if src_cfg is not None else _source_cfg(NAME)
    try:
        return max(1, int(cfg.get("max_inflight", 1)))
    except (TypeError, ValueError):
        return 1


def _slot_key(slot: int) -> str:
    """Slot 0 keeps the bare key, so a row queued before slots existed still
    coalesces against the first slot across the restart that lands this."""
    return DEDUP_KEY if slot == 0 else f"{DEDUP_KEY}:{slot}"
# The pool back-dates this source's watermark when one of its runs ends
# (`WorkerPool._repoll_on_complete`), so the next round is asked for at the
# next scheduler pass rather than up to `interval_seconds` later.
REPOLL_ON_COMPLETE = True

# Blockers, not findings. Over the loop's first four days implement rounds
# filed 102 items against 7 closed, hit the then-cap of 3 in 21 of 43 rounds,
# and the three that aborted at the gate on 2026-09-08 filed 3, 6 and 5 while
# landing nothing. By 2026-09-11 it was 120 filed against 7 closed, and the
# re-runs of one item filed the same finding three times. A finding the
# round turns up now goes ONTO the item it came from (`## Findings`, counted
# off the file into `findings_appended`); the one thing that still becomes an
# item is a blocker — a finding that stops a clause of this round's contract
# from becoming true — and one of those per round is the shape.
SPAWN_CAP = 1
# 150, not 100. Round SM_20260908_165950 called `automod_land` at iteration 91
# of 100 — nine left for a landing that must be followed by an immediate turn
# end, and #278 died at 101 with a gated, ready change it never landed. The
# budget anchor fires at 75% and 90%, so a cap that is too tight spends its
# warnings during normal work and has nothing left for the real deadline. The
# cost of a larger cap is bounded by `max_duration_seconds` either way.
#
# This number only survives the whole chain: the source asks for it, the
# queue payload carries it, `/api/message/stream` reads it, and
# `messages._turn_budget` clamps it to a ceiling. Until 2026-09-12 that
# ceiling was `agent.max_turns_ceiling` = 120 for every caller and the
# clamp was silent, so this constant read 150 and the turn got 120 —
# which is what killed round 858, at the cap, before it could re-gate.
# The worker ceiling is `agent.max_turns_ceiling_worker` (200) and a clamp
# now logs. Raising this past that ceiling puts it back to being a wish.
DEFAULT_MAX_TURNS = 150

LIVE_ROOT = Path(__file__).resolve().parent.parent.parent

PROMPT = """\
Backlog item #{item_id} on your own board was triaged {triaged_ago} and \
**confirmed**: the premise still holds and there is real work here. Implement \
it through the self-modification loop, following the skill \
`automod-change-own-code` exactly — it holds the procedure for every surface, \
every gate rung and the `review` rung. Read it first; this message is the \
contract, not the procedure.

<item id="{item_id}" status="{status}" priority="{priority}">
# {name}

{body}
</item>

{members}<triage>
Verdict: confirmed
Surface: {surface}
Check that was run: {check}
Evidence: {evidence}
</triage>

**The acceptance check, recorded at triage, is your contract:**

    {acceptance}

As separately checkable clauses — the gate's review rung grades each one, and \
your finalizer reports each one:

{clauses}
{human_clauses}{surface_rules}
The round is done when every clause has become true and a test pins each. If \
you cannot make them true with one small, well-tested change, do not land a \
larger one — abort the round, say why, and the item goes back to a human. \
Open the round with `automod_start(goal, item_id={item_id})` — that is what \
lets the review rung find these clauses.

**What the review grades.** Name each process boundary your change crosses \
and put a test across it. Every clause needs a test node in a file this diff \
changes, or a suite run cited as `tests/ -k <expr>` that was run. Test prose — \
docstrings, names, assert messages — is graded too: keep its numbers and \
claims exact. You get two review attempts per round; each refused commit \
spends one.

**Scope you discover is not scope you take — and it is not a new item \
either.** A second bug, a refactor the fix wants, a missing test: each goes \
**onto this item**, once, as a section: \
`backlog_write_task(task_id={item_id}, description_mode="append", \
description="## Findings (round <round id>)\\n\\n- <what is wrong, where \
(file:line), how to verify>")`. \
One bullet per finding; do not leave them only in your report.

**The one thing that becomes a new item is a blocker**: a finding that stops \
one of this round's clauses from becoming true. File it with \
`backlog_write_task` (board `lloyd`, no `task_id`, tags `spawned-by-autocode` \
and `blocker`, first line "Blocks #{item_id}"), as a handoff a fresh session \
can execute alone; name the id the deferred clause waits on. If \
the tool answers `merged_into: N`, cite N instead. **File at most \
{spawn_cap}.** A second blocker means the item needs a human: stop and report. \
Nothing else becomes an item. A blocker's evidence must be checkable by a \
reader holding only the item: copy any gate or ledger line you quote out of \
that artifact **re-read from disk** for the round's current head, and name the \
path you copied from. Never assert a rung produced output, or name a file, \
unless you read that rung's detail out of the round's `gate.json` and saw the \
file in the tree that rung ran in — and re-read that report before filing a \
blocker or calling `automod_abort`.

{reoffer}**The triage evidence above was measured today, on this tree.** File
sizes, git shas and grep results in it are current: read them, do not re-derive
them. Re-measure only the acceptance check: confirm it fails before you start
and passes when you finish. Absence greps: `git grep`, not `grep -r`. To inspect
a revision without leaving a scratch checkout, use `python -m scripts.automod.hygiene checkout <rev> -- <cmd>` or `git show <rev>:<path>`.

**Pacing.** You have {max_turns} iterations and a {turn_minutes}-minute wall
clock. A full gate takes about {gate_minutes} minutes now (measured), so:
`automod_start` by iteration 6; the failing test by iteration 25; {gate_fit}
Run the tests you changed, never the
whole suite — the gate runs it — **from your worktree, never from `~/lloyd`**:
that tree is the running system, and on 2026-09-22 a suite run there deleted
it. The suite refuses to start there now. A failure that looks pre-existing is
already answered by the `tests` rung's `base_probe`. Commit before every gate:
re-gating the same commit is answered from the ledger without a review. Before
that commit run `python3 -m scripts.automod.reanchor --apply` in the worktree: it
re-points the `path:NNN` citations your diff moved (`static` refuses stale ones). If a `<context>` or
`<budget>` anchor fires, it is not advice — commit and gate, however late: a
gate that passes after your turn ends is landed by the loop, a refused one
comes back with its findings. When a gate passes, `automod_land` at once.
{late_refusal} Never restart an engine or a service from a round
— refused at dispatch; note it on the item.

**Your outcome closes the item — or leaves it open.** The item is a proposal, \
not a promise: find out whether it improves Lloyd, and land it only if it does. \
When this turn ends you restate the result as one JSON object: whether the \
change landed, and **per clause** `met`, `not_met` or `deferred`, with the test \
node id or file:line. Judge each clause on the change itself — `not_met` means \
the change does not satisfy it, never that it is not promoted yet. Once the promotion settles, an all-`met` item is closed \
automatically. `deferred` \
leaves it open and names the ids it waits on. A deferral that names no id is \
recorded as `not_met`. `not_met` re-offers it once for those clauses. Two verdicts close \
it with no landing: `unnecessary` means the work is not needed after all — the \
premise no longer holds, or the acceptance is already true; `rejected` means \
you built or measured it and the evidence says it does not improve things (an \
eval no better, cost above the gain) — put the measurement in `summary`. A \
rejection with evidence beats a landing that improves nothing. A closed item \
is never re-triaged, so `met`, `unnecessary` or `rejected` on evidence you did \
not actually gather is the one claim this loop cannot recover from.

If the gate's scope check REFUSED a path you needed, leave it out, land the \
rest, report it in `human_paths`. Never `git add -f`. A protected path \
or `config.yaml` is not one: both land.

Report what you did, quoting the gate line rather than saying "it passed", \
and end with one line `SPAWNED: <ids of blocker items you filed or were merged \
into, or the word none>`. Work autonomously.
"""


# Rendered into `{surface_rules}` for a `vault` item only; a code item's
# prompt is byte-for-byte what it was. The template reads as a code round —
# `automod_start`, a test pinning each clause, the gate — and a vault item
# followed it: 8 of the first 15 vault turns cut a code round beside their
# vault commits. #575 landed its fix at 21:25Z (vault review: all five clauses
# met), then spent two rounds and ~300 iterations gating a test file for a
# script `~/lloyd` does not own, re-offered when the first died at its budget.
# The vault review already grades without tests (`require_tests=False`); this
# says so to the implementer. Kept out of PROMPT because the template is held
# under 5.5k chars (`test_the_template_stays_bounded`).
VAULT_SURFACE_RULES = """
**This is a `vault` item, and a vault change is not a round.** Edit the paths \
the clauses name under `~/obsidian`, check each clause by reading or running \
the result, then `automod_vault_land(paths, message, item_id={item_id})`. Do \
not call `automod_start`, and do not open a code round to add tests: the vault \
review grades the landed files by reading and running them and asks for no \
test in `~/lloyd`. Where the text below speaks of `automod_start`, a test \
pinning each clause, the gate or a promotion settling, read \
`automod_vault_land` and its review instead. A pinning test you think the \
change deserves is a finding on this item, not part of this turn. When the \
vault review passes with every clause met, stop and report `met` — and if the \
turn ends before it reports, that review's verdict is what closes the item. \
If a clause truly needs code in `~/lloyd`, land the vault half, file that code \
as the blocker described below, and report the clause `deferred` to it.
"""


def _surface_rules(surface: str, item_id: int) -> str:
    """The surface-specific block for the implement prompt; empty but for vault."""
    if str(surface or "").strip().lower() != "vault":
        return ""
    return VAULT_SURFACE_RULES.format(item_id=item_id)


# (No fixed abandon grace: `_abandon_grace_seconds()` reads the config, default 0.)


def _reoffer_block(reason: str, *, prior: tuple[int, ...] | list[int] = (),
                   findings_appended: int = 0, clause_verdicts=()) -> str:
    """The banner an item gets when it is being offered again.

    Worded per verdict. "Never reached a verdict" was true of every re-offer
    until the review rung existed; a review refusal IS a verdict on the
    change, and the next round's first move is to read the findings and
    resume the branch, not to start over.

    `prior` is what earlier rounds of this item filed or merged into. A
    re-offered round told nothing re-derives the same peripheral findings and
    files them again — #549 ran four times in 110 minutes and filed ten
    children, three of them one finding — so the ids are put in front of it
    with the one instruction that stops that: append, do not re-file.
    """
    if not reason:
        return ""
    return (_reoffer_verdict(reason, clause_verdicts)
            + _reoffer_memory(prior, findings_appended))


def _last_review_clauses(item_id: int) -> list[dict]:
    """The per-clause verdicts of the item's most recent graded review, or []."""
    from scripts.automod import backlog as B, state as S
    try:
        for ev in reversed(B.review_events_for_item(S.LEDGER_PATH, item_id)):
            if ev.get("ok") and ev.get("clauses"):
                return [c for c in ev["clauses"] if isinstance(c, dict)]
    except Exception as exc:  # noqa: BLE001 — a banner line is not the round
        logger.warning("#%s: could not read the last review's clauses: %s", item_id, exc)
    return []


def _clause_verdicts_line(clauses) -> str:
    """`clause 1 met; clause 2 partial (downgraded: …): note` — what the
    grader said per clause. The findings prose names what refused; this is
    what did NOT, so a re-offered round does not redo a clause already met."""
    rows = []
    for c in clauses or []:
        tag = f" (downgraded: {'; '.join(map(str, c['downgraded']))[:160]})" if c.get("downgraded") else ""
        note = f": {str(c.get('note') or '')[:160]}" if c.get("verdict") != "met" and c.get("note") else ""
        rows.append(f"clause {c.get('clause')} {c.get('verdict')}{tag}{note}")
    return "; ".join(rows)


def _reoffer_memory(prior, findings_appended: int) -> str:
    if not prior and not findings_appended:
        return ""
    parts = []
    if prior:
        ids = " ".join(f"#{i}" for i in prior)
        parts.append(f"**Already filed by earlier rounds of this item: {ids} — do not "
                     f"file these again.** If you have more on one of them, "
                     f"`backlog_write_task(task_id=<id>, description_mode=\"append\")`.")
    if findings_appended:
        parts.append(f"Earlier rounds also appended {findings_appended} finding(s) under "
                     f"`## Findings` on this item; read them before you re-derive anything.")
    return " ".join(parts) + "\n\n"


def _human_clauses_block(clauses) -> str:
    """Conditions settled after the code lands. Rendered so the round knows
    they exist and knows they are not its to do — or to fake.

    Reporting them is load-bearing (#1210): `close_settled_items` routes its
    whole branch on `acc == "met" and human`, so a met landing with an empty
    list here closes with nothing owed, and the check is lost. Reported, they
    go on the item's `owed` list for the owed-check job (scripts/automod/owed.py);
    not reporting them closes the item anyway, so the clause cannot say 'stay
    open'."""
    clauses = [str(c) for c in (clauses or []) if str(c).strip()]
    if not clauses:
        return ""
    rows = "\n".join(f"    - {c}" for c in clauses)
    return (f"\nThese are settled after you land — the owed-check job measures or "
            f"rules on them. They are not yours to do, and not yours to simulate; "
            f"report them and the item closes with them owed:\n\n{rows}\n")


def _reoffer_verdict(reason: str, clause_verdicts=()) -> str:
    verdict = reason.split(":", 1)[0].strip()
    if verdict == "review_retry":
        m = re.search(r"`automod/(SM_[0-9_]+)`", reason)
        branch = f"automod/{m.group(1)}" if m else "the branch named below"
        verdicts = _clause_verdicts_line(clause_verdicts)
        return (f"**This item is being offered again — the gate's review rung sent its "
                f"previous round back with findings ({reason}).** The work is on "
                f"`{branch}`. Pass `from_branch=\"{branch}\"` to `automod_start` so the new "
                f"worktree starts from it, rebased onto live main; then address each "
                f"finding by name before anything else, and say in your report which "
                f"finding each commit answers. The same grader reads the result, and "
                f"sees its earlier reviews of this item."
                + (f" Its last per-clause verdicts: {verdicts}." if verdicts else "")
                + "\n\n")
    if verdict == "partial":
        return (f"**This item is being offered again — its previous round landed, but "
                f"its own outcome reported clauses not met ({reason}).** The landed change "
                f"is in live main; your round is about the named clauses only.\n\n")
    m = re.search(r"`automod/(SM_[0-9_]+)`", reason)
    if verdict == "incomplete" and m:
        # The last gate's refusal rides in the reason (`backlog._incomplete_carry`):
        # resume the branch and answer it, rather than re-gate the same failure
        # under "ran out of clock" (#5328's second round re-paid 4282 s for one node).
        branch = f"automod/{m.group(1)}"
        refused = "its last gate refused" in reason
        return (f"**This item is being offered again — its previous round's turn ended "
                f"before it saw a verdict on the change ({reason}).** The work is on "
                f"`{branch}`. Pass `from_branch=\"{branch}\"` to `automod_start` so the new "
                f"worktree starts from it, rebased onto live main"
                + ("; then fix what that gate named before anything else, and say in your "
                   "report which commit answers it." if refused else
                   "; `git log`/`git diff` it against your new base and reuse what still "
                   "applies. Say in your report what you reused and what you redid.")
                + "\n\n")
    return (f"**This item is being offered again — its previous round never reached a "
            f"verdict on the change ({reason}).** Read what is there before you start: "
            f"if a branch is named, `git log`/`git diff` it against your new base and "
            f"reuse what still applies rather than rewriting it. Say in your report "
            f"what you reused and what you redid.\n\n")


def _members_block(candidate, all_items: dict | None = None) -> str:
    """For an umbrella: the members it consolidates, so the round can read
    the original findings. Empty for an ordinary item."""
    if not getattr(candidate, "members", None):
        return ""
    from scripts.automod import backlog as B
    all_items = all_items if all_items is not None else {i.id: i for i in B.all_items(None)}
    n = len(candidate.members)
    cap = max(2000, 12_000 // max(1, n))
    blocks = []
    for mid in candidate.members:
        m = all_items.get(int(mid))
        if m is None:
            continue
        blocks.append(f'<member id="{m.id}" status="{m.status}">\n# {m.name}\n\n{m.body[:cap]}\n</member>')
    return ("This item is an **umbrella**: group triage consolidated the members below into "
            "one piece of work, and they close automatically when every clause is met. Read "
            "them for the original findings; do not file follow-ups that restate a member.\n\n"
            + "\n\n".join(blocks) + "\n\n")


def _review_note(events: list[dict], round_id: str | None) -> dict | None:
    """The review rung's refusal for this round, if that is how the gate
    last ended — read off the gate event, which outlives the round dir."""
    if not round_id:
        return None
    last = None
    for ev in events:
        if ev.get("event") == "gate" and ev.get("round_id") == round_id:
            last = ev
    # A review that never ran is not a refusal (2026-12-24): 9 of the week's 20
    # "the review rung sent the round back" abandons were a grader that could
    # not be reached, labelled as a verdict on the diff.
    if (last and not last.get("ok") and last.get("rung") == "review"
            and not last.get("external_blocker")):
        return last
    return None


# What the pacing block says when the ledger holds no full gate to measure: a
# fresh install, a test. Today's real figure, rounded.
DEFAULT_GATE_MINUTES = 15

#: The pacing arithmetic, named because the block now has to say out loud when
#: it fails. On 2026-12-21 the last 20 full gates measured a median of 3084.7 s
#: and a p90 of 4031.5 s against a 3540 s turn (`max_duration_seconds` 3600
#: less `POOL_TIMEOUT_MARGIN_SECONDS`), so `first` came out negative, the clamp
#: sent it to the floor, and every round read "the first `automod_gate` by
#: minute 10" beside "a full gate takes about 51 minutes" inside a 59-minute
#: turn. 57 of the 58 autocode failures in that week's window were that
#: instruction obeyed: the turn died in `automod_gate_wait`, `automod_land`
#: never called.
FIRST_GATE_FLOOR_MINUTES = 10
FIRST_GATE_CEILING_MINUTES = 30
SLOW_GATE_MULTIPLIER = 1.5
GATE_PLAN_MARGIN_MINUTES = 5


def gate_fits_in_turn(turn_minutes: float, slow_minutes: float) -> bool:
    """Whether ANY admissible first-gate minute leaves the turn room to see the
    SLOWEST measured gate through, plus a review refusal's re-gate and the
    landing call and report (`GATE_PLAN_MARGIN_MINUTES`).

    This is the condition a minute mark is a plan under. When it is False there
    is no honest minute to give a round, which is what #5362 is about: the
    floor is not an early plan, it is the arithmetic running out.
    """
    return (FIRST_GATE_FLOOR_MINUTES + SLOW_GATE_MULTIPLIER * slow_minutes
            + GATE_PLAN_MARGIN_MINUTES) <= turn_minutes


def gate_fit_sentence(turn_minutes: int, slow_minutes: float, first_gate_by: int) -> str:
    """The pacing block's third mark: the minute if one fits, the truth if none
    does. Composed from the same figures `_pacing_marks()` clamps, so the number
    a round is told and the verdict on whether it fits cannot disagree.
    """
    if gate_fits_in_turn(turn_minutes, slow_minutes):
        return f"the first `automod_gate` by minute {first_gate_by}."
    return (f"a full gate does NOT fit in this turn — the slowest measured gate "
            f"needs about {round(slow_minutes)} minutes of the {turn_minutes} "
            f"minutes this turn has, so commit and open `automod_gate` as early "
            f"as you can instead of at a planned minute.")


def _pacing_marks() -> dict:
    """`{gate_minutes, first_gate_by, turn_minutes, gate_fit}` for the prompt's
    pacing block, measured.

    The block used to say "the first `automod_gate` by minute 30; after minute
    40 start nothing you cannot gate", written while a gate took five to
    eight minutes. On 2026-09-18 a full gate took a median 995 s, p90 1234 s,
    and the four rounds the clock cost that day opened their gates at minutes
    37, 40, 42 and 45 of 59 — each doing what it had been told.

    `first_gate_by` leaves room for the SLOW gate, one review refusal, and the
    re-gate that follows it (changed test files only, about half a gate), plus
    the landing call and the report. Clamped to [10, 30]: earlier than ten is
    not a plan, and later than thirty was the old advice.

    The clamp is now reported rather than obeyed silently. `turn_minutes` is
    this source's own wall clock, so a round can do the subtraction itself, and
    `gate_fit` says plainly when no first-gate minute leaves room for the
    measured slow gate — the case a 3600 s cap against a 4031.5 s p90 gate puts
    every round in. A figure the round cannot obey is worse than no figure: it
    reads as advice, and the round follows it into its own cancel.
    """
    from scripts.automod import backlog as B, state as S
    from workers.sources import _common as C
    turn_minutes = C.turn_timeout_for(NAME) / 60.0
    try:
        stats = B.gate_duration_stats(S.LEDGER_PATH)
    except Exception:  # noqa: BLE001 — a number for a prompt is never the round
        stats = {"n": 0}
    if stats.get("n"):
        typical, slow = stats["median_s"] / 60.0, stats["p90_s"] / 60.0
    else:
        typical = slow = float(DEFAULT_GATE_MINUTES)
    first = int(turn_minutes - SLOW_GATE_MULTIPLIER * slow - GATE_PLAN_MARGIN_MINUTES)
    mark = max(FIRST_GATE_FLOOR_MINUTES, min(FIRST_GATE_CEILING_MINUTES, first))
    turn_whole = round(turn_minutes)
    return {"gate_minutes": max(1, round(typical)),
            "first_gate_by": mark,
            "turn_minutes": turn_whole,
            "gate_fit": gate_fit_sentence(turn_whole, slow, mark)}


def _landing_seen(round_id: str | None, events: list[dict]) -> bool:
    """Did this round reach `round land`? Read from what the landing itself
    leaves behind, never from what the turn says about it: its live marker
    (`automod_land` writes one before it returns), the promotion under way in
    `current.json`, or a landing row that can only mean the round got there:
    `promoted`, `item_landed`, or a landing that ran and was undone (`land_failed`,
    `land_rescued`). Deliberately not `vault_land` — that row lands the *vault*
    half and is no evidence this round reached `automod_land`, which is the one
    question `reconcile_outcome_landing` needs it to answer honestly.

    The `events` list is a snapshot taken earlier in this run, while the marker
    and `current.json` are read here — so a landing that completes inside that
    window (marker written and cleared, `promoted` appended after the snapshot)
    leaves the snapshot with nothing and the marker already gone, and the round
    that DID land is demoted. Hence the second look: when the snapshot and the
    live marker both come up empty, re-read the ledger at the moment of the
    decision. It is the same file the detached landing appends to, so one fresh
    read is the cross-process check; `events` stays the injected source for the
    tests that hand the function its input.

    Reading the ledger *after* the marker is safe because of the landing's own
    ordering: `round.land` appends `promoted` inside `P.promote`
    (`scripts/automod/promote.py:1581`) and clears the marker in its `finally`
    (`scripts/automod/round.py:383`), so the row exists by the time the marker is
    gone — the two sources cannot both be empty on a completed landing.
    """
    if not round_id:
        return False
    landing_events = {"promoted", "item_landed", "land_failed", "land_rescued"}

    def _row(source: list[dict]) -> bool:
        return any(ev.get("round_id") == round_id and ev.get("event") in landing_events
                   for ev in source)

    from scripts.automod import state as S
    try:
        if S.land_in_progress(round_id):
            return True
        if str((S.read_current() or {}).get("round_id") or "") == round_id:
            return True
    except Exception:  # noqa: BLE001 — an unreadable marker is not a landing
        pass
    if _row(events):
        return True
    try:
        return _row(S.read_events(limit=500))
    except Exception:  # noqa: BLE001 — an unreadable ledger is not a landing either
        return False


def _gate_reached(round_id: str | None, events: list[dict]) -> bool:
    """Did this round's gate ladder run at all? One `gate` row carrying the
    round's id is enough: `gate.py` writes a row per rung
    (`scripts/automod/gate.py:2112`, `:2130`, `:4216`), so a round that was
    never gated has none and a round that was has at least one — whatever the
    rungs decided.

    This is the discriminator for "a landing was OWED". A round that reached its
    gate had a diff it meant to ship, and the only way out of a gate that does
    not end in a landing is a turn that ran out of budget before it called
    `automod_land` — which is how #3729 came to be booked `done` at
    2026-11-03T11:02:15 while its round `SM_20261103_100438` has `gate` rows, no
    `promoted`/`item_landed` row, and six commits `main` never received. A round
    that opened and never gated is a different thing — the work was never
    started, and `unnecessary` on a premise found false there is exactly the
    close the schema means. `_review_note` already filters these same rows by
    `round_id`; the second ledger look mirrors `_landing_seen`, because the gate
    is a detached process and its rows can land after the snapshot.
    """
    if not round_id:
        return False

    def _row(source: list[dict]) -> bool:
        return any(ev.get("round_id") == round_id and ev.get("event") == "gate"
                   for ev in source)

    if _row(events):
        return True
    from scripts.automod import state as S
    try:
        return _row(S.read_events(limit=500))
    except Exception:  # noqa: BLE001 — an unreadable ledger proves nothing owed
        return False


def _item_scoped_landing_events(events: list[dict], *, round_id: str | None,
                                item_id: int | None, surface: str,
                                session_id: str | None) -> list[dict]:
    """The events for the `landed` reconciliation, widened to the item's whole
    landing history when the run's snapshot cannot see its landing row.

    The caller's snapshot is the last 200 rows of the ledger
    (`_record_run`'s `read_events(limit=200)`). As at 2026-11-16 those 200 rows
    covered 3 h 52 min of traffic, and the cap is not a speed guard:
    `scripts/automod/state.py:read_events` does `target.read_text()` and slices
    `out[-limit:]` afterwards, so the whole ledger measured 227 ms against 287 ms
    for the tail. Item #4085 paid for that tail. Its successful `vault_land`
    (commit `c09326122ccb7ff998767955ce8dd96cebabb412`, 2026-11-12T06:33:26Z) was
    row 15018 of 16,484 — 1,465 rows between it and the tail — so a later attempt
    of the SAME item, whose `landed: true` was true, was reconciled against a
    window that could not contain the row, was demoted to `landed: false`, spent
    the item's one unattended attempt, and went back to `draft` for a triage turn
    to close work that had been on the vault's `main` for four days.

    The second look mirrors `_landing_seen` above, and widens REACH only, never
    attribution: the widened list goes to the same
    `backlog.round_landing_rows`, which still matches a `vault_land` on the
    `item_id` the ROW carries and consults the round or the harness-stamped session
    only for a row that carries none. #2888 (rows naming two other items on this
    item's own session) and #2039 (closed on #2027's sha) both still demote at this
    reach — measured, not asserted: of the 15 vault-surface
    `outcome_landing_mismatch` rows in that 16,513-row ledger exactly one (#4085)
    had a prior successful `vault_land` naming its own item, so the other 14 keep
    firing. A row written by an EARLIER attempt of the item is still that item's
    landing; that is what "already landed" means, and it is the thing the tail was
    throwing away.

    Deliberately not applied to the turn's own fields. `_round_opened_since` and
    `_vault_commits_since` above read `events`, and the second filters `ts >=
    started` on purpose — #4085's real `finished` row correctly carries
    `round_id: null` and `vault_commits: []`, because the earlier commit belongs to
    a different turn. Only the `landed` attribution was over-narrow.

    The re-read fires only when the snapshot found no landing row AND the turn
    claims it landed AND no landing is in flight — the exact shape that would
    otherwise be demoted — so the ordinary path still pays one read.
    """
    from scripts.automod import backlog as B, state as S

    def _matches(source: list[dict]) -> bool:
        return bool(B.round_landing_rows(source, round_id=round_id, item_id=item_id,
                                         surface=surface, session_id=session_id))

    if _matches(events):
        return events
    try:
        whole = S.read_events(limit=10**9)
    except Exception:  # noqa: BLE001 — an unreadable ledger is not a landing either
        return events
    return whole if _matches(whole) else events


def _abandon_grace_seconds() -> int:
    """How long a round left open waits before the reaper acts: none.

    The grace waited for the Inner Voice observer's ambient follow-up — #278's
    rescue, a second turn queued into the session after the first ended. That
    follow-up is gone whether or not the observer watches this source: since
    the IV plan's R2 (2026-09-24) the observer's one LLM judgment is the
    terminal review, BEFORE the turn ends, and the `result` judgment and the
    ambient lever that sent #278's follow-up were retired. So the grace no
    longer tracks `inner_voice` (switching the observer back on for autocode,
    2026-09-25, would otherwise have held every round open for 20 minutes for
    a rescue that cannot come) and the reaper's own rescues —
    `_land_if_passed`, `_regate_if_unreviewed`, `_gate_if_ungated` — are the
    first responders. `workers.sources.autocode.abandon_grace_seconds` sets
    one if a future post-turn rescue ever needs it back."""
    try:
        return max(0, int(_source_cfg(NAME).get("abandon_grace_seconds", 0) or 0))
    except (TypeError, ValueError):
        return 0


#: One reaper pass at a time. It is called from four threads (housekeeping,
#: the held-loop retry, boot settle, turn end), and `land_detached` /
#: `gate_detached` check their marker, spawn, then write it — two overlapping
#: passes could start one landing twice or run `commit_pending` concurrently.
_REAP_LOCK = threading.Lock()


def reap_abandoned_rounds(now: float | None = None, *,
                          finished_session: str | None = None) -> list[dict]:
    """`_reap_abandoned_rounds`, one pass at a time: a caller that finds a pass
    already running returns [] at once rather than queueing behind it."""
    if not _REAP_LOCK.acquire(blocking=False):
        logger.debug("reaper: a pass is already running; this one stands down")
        return []
    try:
        return _reap_abandoned_rounds(now, finished_session=finished_session)
    finally:
        _REAP_LOCK.release()


def _reap_abandoned_rounds(now: float | None = None, *,
                           finished_session: str | None = None) -> list[dict]:
    """Close rounds this source opened that nobody finished — after a grace
    period when someone may still finish them, and only while nothing is
    happening in their session.

    The grace is #278's. Its implement turn died at the 100-iteration cap
    with the change written, tested and un-gated, and the ledger row said
    `max_turns`. Two minutes later the Inner Voice observer queued an ambient
    follow-up into that same session — "the round ended at the cap with no
    report; if the gate passed, land it" — and that second turn gated, landed,
    and the whole feature was live at 17:34. A reaper that aborted at turn end
    would have raced the rescue and thrown away 875 lines the gate then
    passed. So while that follow-up existed the observer was the first
    responder and this the backstop, a fixed twenty minutes after the turn
    ended. It no longer exists (`_abandon_grace_seconds`), and a grace with
    nothing to wait for only held the loop closed: 15 rounds in the week to
    2026-09-14 waited a median 26 minutes each. So `_run_and_record` calls
    this the moment the turn ends, passing the session that just ended so its
    own wind-down is not read as activity, and the rescues below are #278's
    made deterministic.

    **Work the turn never gated is gated, not destroyed** (2026-09-25,
    `_gate_if_ungated`): the leftover edits are committed and the round is
    gated with `land_on_pass`. Before this an abort's `worktree remove
    --force` threw away whatever the turn had not committed, and a finished
    change went back to the pool for a whole new round — 139 rounds in a week.

    Two protections the grace was silently providing are explicit instead: a
    round whose detached gate is still running (`S.gate_in_progress`) or whose
    landing is in flight (`S.land_in_progress` — waiting for idle, or
    re-gating after `main` moved) is never reaped. The branch is kept — it is
    the only record of what was attempted — and the item is told where it is.

    **A round whose gate PASSED is landed, not closed** (2026-09-18,
    `_land_if_passed`): the deterministic form of #278's rescue, which went
    away with the observer. Everything else here is unchanged by it — a gate
    that failed, a commit made after the gate, a turn that ended on
    `unnecessary` or `rejected`, a landing that already failed once, all close
    as they always have.

    A second pass (2026-09-17) closes an **orphan**: a round a tool opened
    (`opened_by: tool` on its `round_start`) that no implement row names.
    SM_20260917_003459 was opened by a turn that had already written its
    `finished` row — a person typed `continue` into the autocode session
    after the reaper removed its worktree — so nothing above could key on
    it, `_loop_is_free` read it as open, and the loop stood still until a
    human aborted it. Reaped once its opener session is quiet and it is at
    least `ORPHAN_ROUND_MIN_AGE_SECONDS` old; a CLI round (`opened_by: cli`,
    or no key at all) is a person's and never touched.
    """
    from scripts.automod import state as S, worktree as W
    now = now or time.time()
    grace = _abandon_grace_seconds()
    events = S.read_events(limit=500)
    # `infra_failed` too: a turn can open a round and then lose its stream, and
    # a round nobody will ever close blocks `_loop_is_free` for every item
    # behind it.
    finished = [e for e in events if e.get("event") == "backlog_implement"
                and e.get("phase") in ("finished", "infra_failed") and e.get("round_id")]
    closed = {e.get("round_id") for e in events
              if e.get("event") in ("promoted", "round_aborted", "round_abandoned")}
    try:
        from app.sessions_io import active_sessions_snapshot
        busy = {s.get("session_id") for s in active_sessions_snapshot()}
    except Exception as exc:  # noqa: BLE001
        # Closed, not open: with no grace, "could not tell which sessions are
        # busy" would otherwise read as "none are" and abort a live round.
        logger.warning("reaper: session snapshot unavailable, reaping nothing: %s", exc)
        return []
    busy.discard(finished_session)
    current = S.read_current() or {}
    reaped: list[dict] = []

    def _reapable(rid: str) -> bool:
        if rid in closed or current.get("round_id") == rid:
            return False
        if not W.worktree_path(rid).exists():
            return False
        return not (S.gate_in_progress(rid) or S.land_in_progress(rid))

    for e in finished:
        rid = e["round_id"]
        age = now - float(e.get("ts") or 0)
        if age < grace or e.get("session_id") in busy or not _reapable(rid):
            continue
        # A turn whose cancel the backend refused may still be running — a
        # Bash child still writing in the worktree — however the snapshot
        # reads; its round waits as an orphan's would.
        if e.get("cancel_accepted") is False and age < ORPHAN_ROUND_MIN_AGE_SECONDS:
            continue
        # A resume of the author's session is queued or running on this round
        # (`_resume_if_refused`): the round is that turn's, as it was the first's.
        if _resume_in_flight(rid, events, now):
            continue
        # A gate that PASSED at the commit the round still holds is one call
        # short of landed, and the turn that would have made it is over.
        landing = _land_if_passed(rid, e, events, now)
        if landing is LANDING_HELD:
            # A landing hold stands over this round. It is NOT an answer of
            # "nothing to rescue": falling through would reach `_reap_round`,
            # which aborts the round and re-offers its item, spending a whole
            # new round on a change that has already passed every rung — the
            # opposite of what the hold asks for. Park it: no record, no
            # landing, round left open for a later pass, which lands it the
            # moment the hold clears or expires.
            continue
        if landing is not None:
            closed.add(rid)
            reaped.append(landing)
            continue
        # A gate that never got a verdict from the grader is not a refusal:
        # gate it again rather than spend a whole new round on a collision.
        regate = _regate_if_unreviewed(rid, e, events, now)
        if regate is REGATE_DEFERRED:
            # Owed but not yet due: the blocker asked for `retry_after_s`.
            continue
        if regate is not None:
            reaped.append(regate)
            continue
        # A refusal the author never saw — the gate finished after the turn
        # did — goes back to the author's session with its findings, not to a
        # whole new round.
        resumed = _resume_if_refused(rid, e, events, now)
        if resumed is not None:
            closed.add(rid)
            reaped.append(resumed)
            continue
        # Work the turn wrote and never gated — or changed after its last
        # gate — is gated by the loop rather than thrown away.
        ungated = _gate_if_ungated(rid, e, events)
        if ungated is not None:
            reaped.append(ungated)
            continue
        why = (f"implement turn ended ({e.get('stop_reason')}) and the round "
               f"stayed open for {int(age // 60)} min with nothing running in "
               f"its session" if grace else
               f"implement turn ended ({e.get('stop_reason')}) with the round still "
               f"open, no gate or landing running, and nothing the reaper could "
               f"rescue")
        why = f"{why}: {_abandon_cause(rid, events)}"
        _reap_round(rid, e.get("item_id"), why, reaped)
    # Orphans: opened by a tool, named by no implement row, opener quiet.
    named = {e.get("round_id") for e in events
             if e.get("event") == "backlog_implement" and e.get("round_id")}
    for e in events:
        if e.get("event") != "round_start" or e.get("opened_by") != "tool":
            continue
        rid = str(e.get("round_id") or "")
        if not rid or rid in named or rid in closed:
            continue
        age = now - float(e.get("ts") or 0)
        if age < ORPHAN_ROUND_MIN_AGE_SECONDS or e.get("session_id") in busy or not _reapable(rid):
            continue
        closed.add(rid)
        why = (f"opened by a tool from session {e.get('session_id') or '?'} {int(age // 60)} min "
               f"ago, no implement turn names it, and nothing is running in that session — "
               f"an orphan the loop would otherwise read as open forever")
        _reap_round(rid, e.get("item_id"), why, reaped)
    return reaped


# How old a tool-opened round with no implement row must be before the reaper
# treats it as an orphan. The opener's turn is normally still running (its
# session is busy, so the age never matters); the floor is for the seconds
# between `automod_start` returning and the turn's next tool call.
ORPHAN_ROUND_MIN_AGE_SECONDS = 600


class _Held:
    """Sentinel type for `LANDING_HELD`; its own repr so a log line naming it
    reads as the verdict and not as an object address."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "LANDING_HELD"


#: `_land_if_passed` found a round landable in every way it checks, but a
# landing hold (`state.set_landing_hold`, `round hold`) stands over it.
# Distinct from None, which means "not landable — close it as today": a held
# round must stay open and be landed by a later pass, so the caller has to tell
# the two apart (`tests/test_reaper_lands_passed_gates.py`).
LANDING_HELD = _Held()


def _note_landing_hold(rid: str, finished: dict, hold: dict, head: str,
                       now: float | None) -> None:
    """Append the one `land_hold_declined` row this hold earns, at most once.

    The row is what keeps a parked green gate from being a mystery: it names the
    round, the hold's reason and its expiry, so a reader of the ledger can tell
    a rescue that stood down on purpose from one that never noticed. Dedup is
    the marker's stamp (`state.stamp_landing_hold_declined`), not a ledger read:
    the reaper reads a 500-row tail window, and a row that scrolled out of it
    would be written again on the next pass.
    """
    from scripts.automod import state as S
    if not S.stamp_landing_hold_declined(rid):
        return
    try:
        expires_at = float(hold.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires_at = 0.0
    at = time.time() if now is None else float(now)
    reason = str(hold.get("reason") or "")
    expires_iso = str(hold.get("expires_iso") or "")
    rec = {"event": "land_hold_declined", "round_id": rid, "item_id": finished.get("item_id"),
           "head": head, "hold_reason": reason, "hold_expires_at": expires_at,
           "hold_expires_iso": expires_iso,
           "hold_remaining_s": max(0, int(expires_at - at)),
           "reason": (f"the gate passed at {head[:8]} and the turn is over, but a landing hold "
                      f"says not yet: {reason or '(no reason given)'} — the round stays open and "
                      f"is rescued on a later pass, or when the hold expires at {expires_iso}")}
    S.append_event(rec)
    logger.info("round %s: passed-gate rescue stood down for a landing hold (%s, until %s)",
                rid, reason or "(no reason given)", expires_iso)


def _land_if_passed(rid: str, finished: dict, events: list[dict],
                    now: float | None = None) -> dict | None | _Held:
    """Start the landing of a round whose gate passed and whose turn is over.
    The record of it, `LANDING_HELD` when a landing hold says not yet, or None
    when the round is not landable and the reaper should close it as it always
    has.

    #278's rescue, made deterministic. That round died at its iteration cap
    with the change written, and two minutes later the Inner Voice observer
    sent "if the gate passed, land it" into the session; the second turn
    landed it. Cut 1 of senses-not-supervision switched the observer off for
    unattended turns (2026-09-12) and replaced its stall, budget and context
    nudges with deterministic anchors — but not this one, so from then on a
    round that was gated and green when its turn ended was aborted and its
    item re-offered for a whole new round. On 2026-09-18 that was four rounds:
    three turns ended while the gate was still running (it passed minutes
    later; a full gate had grown from five minutes to sixteen) and one saw the
    pass with 146 s left and obeyed "stop calling tools". With the two rounds a
    model aborted after a pass it misread, a quarter of that day's implement
    time went to redoing changes that had already passed every rung.

    Landable means exactly what `automod_land` requires, plus what only the
    reaper can know:

      * the round's gate report is `ok` AND names the commit the worktree
        still holds — a commit made after the gate was never judged;
      * the turn did not end on an item verdict (`unnecessary` / `rejected`
        close the item with no landing; the author decided);
      * nothing has tried to land it before — no `promoted`, `land_failed` or
        `land_rescued` row — or the newest `land_failed` was external and the
        round has had fewer than `LAND_ATTEMPT_CAP` landings
        (`_landing_retry_due`, 2026-12-24). A landing that failed on the round's
        own account is a ledger verdict the re-offer already reads;
      * promotions are not halted, the guardian is not BROKEN, and the loop is
        enabled — `round land` would refuse, and refusing is not worth a process.

    Read AFTER all five, and consulted by nobody else, is the sixth input: a
    landing hold (`state.landing_hold`) naming this round, which says the change
    is right to land but not yet — #5258 was landed ~3 h before the nightly
    packet its landing was meant to wait behind. It is read last so it cannot
    cancel a refusal that was already there (a held round under a halt still
    closes as it always has), and it is read nowhere else so that `round land`
    and `automod_land` keep behaving as they do today. Being held is not being
    closed: the return is `LANDING_HELD`, and the caller parks the round.

    The landing is `round.land_detached`, the same spawn `automod_land` makes,
    so everything downstream is unchanged: it waits for the other round's
    turn, queues for the lock, chases a moved `main` by re-gating, and is
    watched by the guardian. The item closes on the turn's own outcome when it
    reported one, and on the review rung's grading when it reported none
    (`backlog.code_review_outcome`). Kill switch:
    `workers.sources.autocode.land_passed_gates`.
    """
    from scripts.automod import backlog as B, round as R, state as S, worktree as W
    cfg = _source_cfg(NAME)
    if not bool(cfg.get("land_passed_gates", True)):
        return None
    outcome = finished.get("outcome")
    if isinstance(outcome, dict) and outcome.get("acceptance") in B.ITEM_VERDICT_OUTCOMES:
        return None
    retry = _landing_retry_due(rid, events, now, enabled=bool(cfg.get("land_retry_external", True)))
    if retry is LANDING_HELD:
        return LANDING_HELD
    if retry is None:
        return None
    attempt = int(retry)
    try:
        report = json.loads((S.ROUNDS_DIR / rid / "gate.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    head = W.head(W.worktree_path(rid)) or ""
    if report.get("ok") is not True or not head or str(report.get("head") or "") != head:
        return None
    if S.is_halted() or S.is_broken() or not S.is_enabled(LIVE_ROOT):
        return None
    hold = S.landing_hold(rid, now)
    if hold is not None:
        _note_landing_hold(rid, finished, hold, head, now)
        return LANDING_HELD
    started = R.land_detached(rid, by="reaper")
    if started.get("error"):
        logger.warning("round %s passed its gate but its landing could not start: %s",
                       rid, started["error"])
        return None
    item_id = finished.get("item_id")
    why = (f"its turn ended ({finished.get('stop_reason')}) with the gate passed at {head[:8]} "
           + ("and no landing" if attempt == 1 else
              f"and its last landing failed for a reason outside the round; landing attempt "
              f"{attempt} of {LAND_ATTEMPT_CAP}")
           + f"; the loop started one (pid {started['pid']})")
    rec = {"event": "land_rescued", "round_id": rid, "item_id": item_id, "head": head,
           "pid": started["pid"], "reason": why, "verb": "landing", "attempt": attempt}
    S.append_event(rec)
    if item_id is not None:
        B.note_item(int(item_id), f"automod round {rid}: {why}.")
    logger.info("round %s: %s", rid, why)
    return rec


# How many times the reaper will re-gate one round whose grader could not be
# reached. Each is a few minutes (the ladder reuses the rungs the ledger has
# for that commit and re-runs the review); a grader down for longer than two
# of them is the re-offer's problem, and the item keeps its attempt either way.
REGATE_CAP = 2
#: Blockers that say nothing about the grader or the suite being broken — a
#: person holds the machine, or the suite lock was busy — and so spend no
#: re-gate (2026-12-24, the `blocker_kind` contract). `SM_20261220_175133`'s
#: two re-gates went 16 s apart against an operator pool hold.
REGATE_UNCHARGED_KINDS = frozenset({"operator_hold", "tests_lock_timeout"})
#: The bound on uncharged re-gates, so a hold that never lifts still ends in a
#: close; their spacing doubles from `retry_after_s` (`_regate_wait_s`).
REGATE_UNCHARGED_CAP = 8
REGATE_SPACING_CEILING_S = 3600.0
#: A blocker that names no `retry_after_s` is re-gated at once, as before; the
#: real producers all name one (120 s for the grader, longer for a hold).
DEFAULT_RETRY_AFTER_S = 0.0
#: The tests rung's external blockers the reaper re-gates (the contract's two
#: kinds). A historical tests row flagged external without a kind was a red
#: tree at base, which no re-gate answers; it closes as it always has.
REGATE_TESTS_KINDS = frozenset({"tests_lock_timeout", "suite_infra"})


class _Deferred:
    __slots__ = ()

    def __repr__(self) -> str:
        return "REGATE_DEFERRED"


#: `_regate_if_unreviewed` found a re-gate owed but not yet due: the blocker's
#: `retry_after_s` has not passed since the gate wrote its report. The round is
#: parked for a later pass, like `LANDING_HELD`, never closed.
REGATE_DEFERRED = _Deferred()


def _blocker_kind(rung: dict) -> str:
    """The rung's `blocker_kind` (the 2026-12-24 contract), or the same answer
    read off the older fields: the review's `external_reason`, a LockHeld detail."""
    data = rung.get("data") if isinstance(rung.get("data"), dict) else {}
    kind = str(data.get("blocker_kind") or "")
    if kind:
        return kind
    if str(data.get("external_reason") or "") == "operator hold" or data.get("operator_hold"):
        return "operator_hold"
    if rung.get("name") == "tests" and "LockHeld" in str(rung.get("detail") or ""):
        return "tests_lock_timeout"
    return ""


def _regate_wait_s(rung: dict, uncharged_before: int) -> float:
    """How long after the report a re-gate is due: the blocker's own
    `retry_after_s`, doubled per uncharged re-gate already made, capped."""
    data = rung.get("data") if isinstance(rung.get("data"), dict) else {}
    try:
        after = float(data.get("retry_after_s") or DEFAULT_RETRY_AFTER_S)
    except (TypeError, ValueError):
        after = DEFAULT_RETRY_AFTER_S
    if _blocker_kind(rung) in REGATE_UNCHARGED_KINDS:
        after = max(after, 60.0) * 2 ** min(uncharged_before, 5)
    return min(max(0.0, after), REGATE_SPACING_CEILING_S)


def _predating_skip_answered(rid: str, started: dict, finished: dict) -> bool:
    """True when a `gate_detached` answer means the predating guard declined to
    re-gate, and the reaper has therefore nothing left to start.

    The answer must not fall into the generic `error` branch, which reads as "the
    gate could not start" and warns. Nothing failed here: `round.gate_detached`
    found the SAME (base, head) already refused on the predating rail by an earlier
    round, with nothing the rail reads moved, and returned that prior verdict
    instead of re-running the suite (#4861 — 6,830 s of tests rung re-paid on three
    identical (base, head) pairs, two of them in turns that then died at
    `turn_timeout`). The round still gets no rescue event, because no child was
    spawned; the first time only, the item is told which refusal stands, so the
    wait is visible to a human and not merely an absence.
    """
    from scripts.automod import backlog as B

    if not started.get("predating_regate_skipped"):
        return False
    if not started.get("already_marked"):
        why = (f"not re-gated: {started.get('error') or ''}"
               f" ({started.get('saved_seconds', 0)} s of tests rung saved)")
        item_id = finished.get("item_id")
        if item_id is not None:
            B.note_item(int(item_id), f"automod round {rid}: {why}.")
        logger.info("round %s: %s", rid, why[:300])
    return True


def _regate_if_unreviewed(rid: str, finished: dict, events: list[dict],
                          now: float | None = None) -> dict | None | _Deferred:
    """Re-gate a round whose turn is over and whose ONLY failed rung was a
    review that could not run. The record of it, or None when the reaper
    should close the round as it always has.

    The sibling of `_land_if_passed`, for the state one step earlier. On the
    night of 2026-09-18, 17 of 51 review attempts ended `review could not run:
    HTTP 503 ... Lloyd is landing a code update` — another round's landing had
    the backend draining — and the turns, told the grader was unreachable,
    wrote their report and stopped. The reaper then aborted each round and the
    item was re-offered for a whole new turn: #832 took five rounds, #800
    four, #1250, #789 and #874 three each, about eleven rounds redone for a
    change that was finished, committed and green on every rung that ran. The
    gate had already said so in its own words: "the grader, not the diff".

    Re-gated only when all of this holds:

      * the gate report names the commit the worktree still holds, its one
        failed rung is `review`, and that rung carries `external_blocker` —
        a graded refusal, or any other red rung, closes as before;
      * the turn did not end on an item verdict, and nothing has tried to
        land the round;
      * fewer than `REGATE_CAP` re-gates of this round so far;
      * promotions are not halted, the guardian is not BROKEN, the loop is on.

    What happens next needs nothing new: while the gate runs the round is not
    reapable (`S.gate_in_progress`); a pass is landed by `_land_if_passed` on
    the reaper's next look, and a graded refusal is closed and re-offered with
    its findings. Kill switch: `workers.sources.autocode.regate_unreviewed`.

    **Discipline (2026-12-24).** The one failed rung may be any rung that
    carries `external_blocker` — the tests rung's lock timeout and suite
    infrastructure now do (the `blocker_kind` contract), not only the review.
    A re-gate is not due until the blocker's `retry_after_s` has passed since
    the report was written (`REGATE_DEFERRED` parks the round meanwhile): 27
    re-gates over 16 rounds in the week to 12-23 promoted 3, and one cap of
    two was spent 16 s apart against an operator hold. An `operator_hold` or
    `tests_lock_timeout` spends no re-gate of `REGATE_CAP`; its spacing doubles
    per re-gate instead, and `REGATE_UNCHARGED_CAP` bounds it.
    """
    from scripts.automod import backlog as B, round as R, state as S, worktree as W
    if not bool(_source_cfg(NAME).get("regate_unreviewed", True)):
        return None
    outcome = finished.get("outcome")
    if isinstance(outcome, dict) and outcome.get("acceptance") in B.ITEM_VERDICT_OUTCOMES:
        return None
    mine = [ev for ev in events if ev.get("round_id") == rid]
    if any(ev.get("event") in ("promoted", "land_failed", "land_rescued") for ev in mine):
        return None
    rescues = [ev for ev in mine if ev.get("event") == "gate_rescued"]
    uncharged = [ev for ev in rescues if ev.get("blocker_kind") in REGATE_UNCHARGED_KINDS]
    gate_path = S.ROUNDS_DIR / rid / "gate.json"
    try:
        report = json.loads(gate_path.read_text(encoding="utf-8"))
        written = gate_path.stat().st_mtime
    except (OSError, ValueError):
        return None
    head = W.head(W.worktree_path(rid)) or ""
    if report.get("ok") is not False or not head or str(report.get("head") or "") != head:
        return None
    failed = [r for r in report.get("rungs") or [] if isinstance(r, dict) and not r.get("ok")]
    if len(failed) != 1:
        return None
    if not (failed[0].get("data") or {}).get("external_blocker"):
        return None
    kind = _blocker_kind(failed[0])
    if failed[0].get("name") != "review" and not (
            failed[0].get("name") == "tests" and kind in REGATE_TESTS_KINDS):
        return None
    if kind in REGATE_UNCHARGED_KINDS:
        if len(uncharged) >= REGATE_UNCHARGED_CAP:
            return None
    elif len(rescues) - len(uncharged) >= REGATE_CAP:
        return None
    if S.is_halted() or S.is_broken() or not S.is_enabled(LIVE_ROOT):
        return None
    at = time.time() if now is None else float(now)
    due = written + _regate_wait_s(failed[0], len(uncharged))
    if at < due:
        logger.debug("round %s: re-gate after %s not due for %.0f s", rid, kind or "a blocker",
                     due - at)
        return REGATE_DEFERRED
    started = R.gate_detached(rid, by="reaper", land_on_pass=True)
    if _predating_skip_answered(rid, started, finished):
        return None
    if started.get("error"):
        logger.warning("round %s: its grader was unreachable but the re-gate could not start: %s",
                       rid, started["error"])
        return None
    item_id = finished.get("item_id")
    why = (f"its turn ended ({finished.get('stop_reason')}) on a gate whose `{failed[0].get('name')}` "
           f"rung could not run at {head[:8]} ({str(failed[0].get('detail') or '')[:160]}); the "
           f"loop gated it again (pid {started['pid']}"
           + (f"; {kind}, no re-gate spent" if kind in REGATE_UNCHARGED_KINDS else "") + ")")
    rec = {"event": "gate_rescued", "round_id": rid, "item_id": item_id, "head": head,
           "pid": started["pid"], "reason": why, "verb": "gating",
           "rung": failed[0].get("name"), **({"blocker_kind": kind} if kind else {})}
    S.append_event(rec)
    if item_id is not None:
        B.note_item(int(item_id), f"automod round {rid}: {why}.")
    logger.info("round %s: %s", rid, why)
    return rec


# How many times the reaper gates a round its turn left ungated. One: the
# gate's own verdict is then on the ledger, and a round it refuses is closed
# and re-offered with the findings like any other refusal.
UNGATED_CAP = 1


def _gate_if_ungated(rid: str, finished: dict, events: list[dict]) -> dict | None:
    """Gate a round whose turn ended with work in it that no gate has judged.
    The record of it, or None when the reaper should close the round as it
    always has.

    The largest single loss the loop had (week to 2026-09-25): 139 of 489
    rounds were aborted as "implement turn ended with the round still open, no
    gate or landing" — 100 of them on `stop`, the model writing its closing
    report with the change in the worktree and never calling `automod_gate` —
    and 39 more as "the review rung sent the round back and the turn ended
    without abort or re-gate". Each went back to the pool for a whole new
    round. Worse, an abort is `worktree remove --force`: whatever the turn had
    not committed was destroyed, not kept on the branch.

    So, when the turn is over and neither `_land_if_passed` nor
    `_regate_if_unreviewed` applies:

      * uncommitted edits in the round's worktree are committed first
        (`W.commit_pending`) — the gate judges commits, and the abort would
        delete them;
      * the round is gated if it has a change against its base AND no gate
        report names the commit it now holds (never gated, or committed after
        its last gate — a fix for a review refusal the turn never re-gated);
      * the gate is started with `land_on_pass`, so a pass lands at once
        rather than on the reaper's next look.

    Not for a turn that ended on an item verdict (`unnecessary` / `rejected`:
    the author decided), a round something already tried to land, a round
    this has gated `UNGATED_CAP` times, or a stopped loop. A gate that fails
    is then an ordinary refusal: the reaper's next look finds a report at the
    worktree's HEAD, this returns None, and the round is closed and re-offered
    with the findings — the verdict a whole new round would otherwise have
    had to reach from scratch.

    The item then closes on the review rung's grading, not the turn's
    outcome, which described a change no gate had seen
    (`backlog.settled_landings`, `ungated_rescued_rounds`). Kill switch:
    `workers.sources.autocode.gate_ungated`.
    """
    from scripts.automod import backlog as B, round as R, state as S, worktree as W
    if not bool(_source_cfg(NAME).get("gate_ungated", True)):
        return None
    outcome = finished.get("outcome")
    if isinstance(outcome, dict) and outcome.get("acceptance") in B.ITEM_VERDICT_OUTCOMES:
        return None
    mine = [ev for ev in events if ev.get("round_id") == rid]
    if any(ev.get("event") in ("promoted", "land_failed", "land_rescued") for ev in mine):
        return None
    if sum(1 for ev in mine if ev.get("event") == "gate_rescued"
           and ev.get("kind") == "ungated") >= UNGATED_CAP:
        return None
    if S.is_halted() or S.is_broken() or not S.is_enabled(LIVE_ROOT):
        return None
    wt = W.worktree_path(rid)
    try:
        import yaml
        spec = yaml.safe_load((S.ROUNDS_DIR / rid / "run_spec.yaml").read_text(encoding="utf-8")) or {}
        base = str((spec.get("code") or {}).get("base_commit") or "")
    except (OSError, ValueError, yaml.YAMLError):
        return None
    if not base:
        return None
    try:
        report = json.loads((S.ROUNDS_DIR / rid / "gate.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report = None
    # Re-anchor stale path:NNN citations in the working tree before the
    # leftovers are committed. The gate's static rung refuses a diff that
    # left a citation on a line this diff moved, and a reaper-gated round
    # has no implement turn to run the repair command the refusal names.
    # head=None reads the working tree, so uncommitted edits are covered;
    # the tool is idempotent, so an already-clean tree is a no-op. A failure
    # is logged and never allowed to block the gate.
    try:
        from scripts.automod import reanchor as RA
        rep = RA.run(wt, base, None, apply=True)
        if rep.files_written:
            logger.info("round %s: reaper re-anchored citations in %s before committing leftovers",
                        rid, ", ".join(rep.files_written))
    except Exception as exc:  # noqa: BLE001 — a repair failure is not a gate blocker
        logger.warning("round %s: reaper reanchor before commit failed (%s: %s); "
                       "the gate will judge the leftovers as they are",
                       rid, type(exc).__name__, exc)
    committed, detail = W.commit_pending(
        wt, f"automod {rid}: work the implement turn left uncommitted\n\n"
            f"Committed by the reaper so the gate can judge it (the turn ended "
            f"({finished.get('stop_reason')}) without gating).")
    head = W.head(wt) or ""
    if not head:
        return None
    if report is not None and str(report.get("head") or "") == head:
        # Judged at exactly this commit already: a pass is `_land_if_passed`'s,
        # a refusal is a verdict.
        return None
    if not W.changed_paths(wt, base):
        return None
    started = R.gate_detached(rid, by="reaper", land_on_pass=True)
    if _predating_skip_answered(rid, started, finished):
        return None
    if started.get("error"):
        logger.warning("round %s: its turn left it ungated but the gate could not start: %s",
                       rid, started["error"])
        return None
    item_id = finished.get("item_id")
    prior = "never gated" if report is None else (
        f"last gated at {str(report.get('head') or '')[:8]}, changed since")
    why = (f"its turn ended ({finished.get('stop_reason')}) with work in the round {prior}"
           f"{'; ' + detail if committed else ''}; the loop gated it at {head[:8]} and will "
           f"land it if it passes (pid {started['pid']})")
    rec = {"event": "gate_rescued", "kind": "ungated", "round_id": rid, "item_id": item_id,
           "head": head, "pid": started["pid"], "committed": bool(committed),
           "reason": why, "verb": "gating"}
    S.append_event(rec)
    if item_id is not None:
        B.note_item(int(item_id), f"automod round {rid}: {why}.")
    logger.info("round %s: %s", rid, why)
    return rec


def _reap_round(rid: str, item_id, why: str, reaped: list[dict]) -> None:
    from scripts.automod import backlog as B, round as R, state as S
    # `or {}`: `abort` always returns a dict, but a caller that stubs it out to
    # `None` — which two existing tests do — must not turn a reaper that reads
    # the close's answer into a reaper that crashes on it.
    closed = R.abort(rid, reason=why) or {}
    # `abort` copied whatever the LIVE checkout had uncommitted at this moment
    # into the round's state dir and named it in its own row (round.py
    # `preserve_live_dirt`). This row is the one an item reader sees, so the
    # paths have to be here too: the note below otherwise points only at the
    # branch, and an orphan live edit is not on the branch — telling a person
    # "its work is on branch automod/x" about an edit that is not on it is how
    # the edit stays lost.
    dirty = [str(p) for p in (closed.get("live_dirty_paths") or [])]
    rec = {"event": "round_abandoned", "round_id": rid, "item_id": item_id,
           "branch": f"automod/{rid}", "reason": why, "live_dirty_paths": dirty}
    for key in ("live_dirty_patch", "live_dirty_dir", "live_dirty_untracked",
                "live_dirty_error"):
        val = closed.get(key)
        if val:
            rec[key] = list(val) if key == "live_dirty_untracked" else str(val)
    S.append_event(rec)
    if item_id is not None:
        where = f"Its work is on branch `automod/{rid}` in ~/lloyd."
        if dirty:
            # Name a destination only when one exists to be read. A close whose
            # copy failed has to say so rather than point at a path that was
            # never written, which is how a reader loses an hour.
            # An empty directory is not a copy. `preserve_live_dirt` creates
            # `live-dirty/` before it runs `git diff`, so the dir can exist and
            # hold nothing — pointing a person at it as where their work "went"
            # is the same lie as `copied to None`, one step harder to find.
            saved = closed.get("live_dirty_patch") or (
                closed.get("live_dirty_dir") if closed.get("live_dirty_untracked") else "")
            paths = ", ".join(f"`{p}`" for p in dirty)
            where += (f" The live checkout also had uncommitted edits at close — {paths} — "
                      "which are NOT on that branch; "
                      + (f"they were copied to `{saved}`." if saved else
                         f"they were NOT copied ({closed.get('live_dirty_error') or 'no reason recorded'})."))
        B.note_item(int(item_id), f"automod round {rid} abandoned: {rec['reason']}. {where}")
        # #3600: the note above is true whatever happens next, so it is written first;
        # the move back into the pool is the one thing here that can be wrong. `abort`
        # took THIS round's worktree with it (`round.abort` → `W.remove(keep_branch=True)`),
        # so an item the shared predicate still counts mid-round is mid-ANOTHER round, and
        # `up_next` hands the pool a fresh round of an item whose earlier change is sitting
        # on `main` under observation. Measured over the ledger: 2 of 291 item-bearing
        # abandons did exactly that — #3112 at 2026-10-21T18:03:41Z, and #3524 at
        # 2026-10-29T17:27:05Z while `SM_20261029_150548`'s 16:47:56Z promotion had not
        # settled (it did, at 17:30:07Z). `desired_statuses` walks a wrong status back on
        # its next pass, so the harm is not the end state but the window: readiness holds
        # an item only while a gate or landing is RUNNING (`items_being_gated_or_landed`,
        # narrow by design), so inside it the item is offerable.
        held = _unfinished_round_note(rid, int(item_id))
        if held is not None:
            B.note_item(int(item_id), held)
        else:
            B.set_status(int(item_id), "up_next", "its round was abandoned; back in the pool")
    logger.warning("reaped abandoned round %s (%s)", rid, rec["reason"])
    reaped.append(rec)


#: How `board_steward.unfinished_rounds` names a round that is not over, and what a
#: person reading an item note needs instead. Rendered here rather than passed through
#: because the note is prose about a board, and `promoted` alone reads like success.
#: The keys are that function's `ROUND_STATES`, in that order; nothing is computed from
#: them, only worded.
_ROUND_STATE_WORDS = {
    "promoted": "its landing is promoted and has not settled (still under observation)",
    "worktree": "its worktree is still open",
    "gate": "a gate is running in it",
    "landing": "a landing is running in it",
}


def _unfinished_round_note(reaped_rid: str, item_id: int) -> str | None:
    """A note saying the item stays where it is because another round of it is unfinished — or None.

    Returning None means "move it, as the reaper always has": the item is not in
    `scripts.automod.backlog.items_with_unfinished_rounds`, so nothing about it is
    mid-round and the common case is untouched.

    The decision is that ONE shared predicate's, called with the ledger and nothing else
    — it returns item ids, which is all a reaper of a closed round can ask. No round
    exclusion is passed to it, and none is needed: `R.abort(reaped_rid)` ran before this,
    so the reaped round carries no worktree, and `_reapable` refused to reap a round that
    is `current.json`'s or has a gate or landing running, so what is left that can hold an
    item is another round — which is precisely the case worth holding for. Restating the
    liveness test here instead (promoted rows, worktrees, gate markers) would put a second
    copy of a rule with four signals next to the one that already has them, and the two
    would drift the way the board steward's prompt-grounding and this machine writer
    drifted apart when `75b221c3` fixed only the prompt: the steward was shown a round
    state this reaper was free to ignore.

    The round the note NAMES comes from `board_steward.unfinished_rounds`, the same public
    helper that grounds the steward's prompt, so a person and the steward read one round
    id for one item. It names the OLDER round when the state belongs to there — #3524's
    shape — which is the difference between a note that says where to look and one that
    points at the round that was just closed.
    """
    from scripts.automod import backlog as B, state as S
    try:
        unfinished = B.items_with_unfinished_rounds(S.LEDGER_PATH)
    except Exception as exc:  # noqa: BLE001
        # Hold, and say so. The predicate's own convention is that unsure means unfinished
        # (`backlog.py`, "fails closed"), and this file already refuses to act on a signal
        # it could not read rather than reading silence as all-clear — the reaper reaps
        # nothing when the session snapshot fails. The direction matters too: a skipped
        # move leaves the item `in_progress`, which `desired_statuses` re-decides on its
        # next pass, while a wrong `up_next` is offerable until then.
        logger.warning("round %s: item %s left in its status: the unfinished-round "
                       "predicate could not be read (%s: %s)", reaped_rid, item_id,
                       type(exc).__name__, exc)
        return (f"automod round {reaped_rid} was reaped, but this item's status was LEFT "
                f"UNCHANGED — not moved to `up_next` — because its round state could not "
                f"be read ({type(exc).__name__}: {exc}) and an item whose state is unknown "
                f"is not handed back to the pool.")
    if item_id not in unfinished:
        return None
    from workers.sources.board_steward import unfinished_rounds
    try:
        live = unfinished_rounds(S.LEDGER_PATH, {item_id}).get(item_id)
    except Exception:  # noqa: BLE001 — the name is prose; the decision is already made
        live = None
    if live is not None:
        rid, states = live
        # Joined with `+` because that is how the board steward's own line renders the
        # same tuple (`round_state=promoted+not settled`), so the note on the item and the
        # steward's line about it are one vocabulary.
        why_round = " + ".join(_ROUND_STATE_WORDS.get(s, s) for s in states) or \
            "its state is unfinished"
        source = f"round `{rid}` is unfinished — {why_round}"
    else:
        # No state rendered for it: the predicate fired on a signal that names no live
        # round (a `started` row with nothing after it, say). Say which rounds the item's
        # history holds rather than naming the closed one as if it were the live one.
        others = [str(r.get("round_id")) for r in
                  (B.implement_history(S.LEDGER_PATH).get(item_id) or [])
                  if r.get("round_id") and str(r["round_id"]) != reaped_rid]
        source = (f"another of this item's rounds is unfinished"
                  f"{': ' + ', '.join(f'`{r}`' for r in others) if others else ''}")
    logger.warning("round %s: item %s left in its status: %s", reaped_rid, item_id,
                   source.replace("`", ""))
    return (f"automod round {reaped_rid} was reaped, but this item's status was LEFT "
            f"UNCHANGED — it was NOT moved to `up_next` — because {source}. "
            f"`items_with_unfinished_rounds` still counts this item mid-round, so a fresh "
            f"round of it would be started while that one is not over; the item goes back "
            f"to the pool when it finishes.")


def _backend_boot_ts() -> float | None:
    """When this backend process started — or None anywhere else.

    Only the backend runs the pool and the turns it starts, so only here does
    "started before this process" mean "died with its predecessor". From a
    CLI the same test is true of every live turn. The process, not the pool:
    `POST /api/workers/enable` stops and restarts the pool in place, while the
    chat path keeps a turn running after its client goes away.
    """
    from workers.pool import get_pool
    if get_pool() is None:
        return None
    try:
        import psutil
        return float(psutil.Process().create_time())
    except Exception:  # noqa: BLE001 — an unknown boot settles nothing
        return None


def infra_failed_row(item_id: int, *, session_id: "str | None",
                     round_id: "str | None", num_turns: "int | None",
                     errors: list[str], stop_reason: "str | None" = None,
                     boot: "float | None" = None) -> dict:
    """One `infra_failed` ledger row, built by the only two writers of that phase.

    `backend_boot` is the field `implement_outcomes` collapses claims on: every row
    one backend boot produces is ONE charge against the item's outage budget, not a
    charge per row. `settle_orphaned_turns` names the boot in prose inside `errors`
    as well, and the reader reads it back out of there for the rows written before
    this field existed, so both spellings of one boot must key alike.
    """
    return {"event": "backlog_implement", "item_id": item_id, "phase": "infra_failed",
            "session_id": session_id, "round_id": round_id, "num_turns": num_turns,
            "stop_reason": stop_reason, "errors": [str(e)[:300] for e in (errors or [])[:5]],
            "backend_boot": boot}


def _orphan_round(starts: list[dict], item_id: int, since_ts: float, boot_ts: float) -> str | None:
    """The round a dead turn opened: the last `round_start` between its
    `started` row and the boot, unless that round's spec binds another item.

    Bounded above by the boot on purpose. `_round_opened_since` takes the last
    round at or after a time, which after a restart can be the NEXT item's
    live round — and handing that id to the reaper aborts it.
    """
    from scripts.automod import state as S
    import yaml
    for ev in reversed(starts):
        ts = float(ev.get("ts") or 0)
        if not (since_ts <= ts < boot_ts) or not ev.get("round_id"):
            continue
        rid = str(ev["round_id"])
        try:
            spec = yaml.safe_load((S.ROUNDS_DIR / rid / "run_spec.yaml").read_text()) or {}
            bound = (spec.get("item") or {}).get("id")
        except (OSError, ValueError, yaml.YAMLError):
            bound = None
        if bound is not None and int(bound) != int(item_id):
            continue
        return rid
    return None


def settle_orphaned_turns(boot_ts: float | None = None) -> list[dict]:
    """Write the terminal row a turn killed with the backend never wrote.

    `execute` records `started`, then `finished` or `infra_failed` when the
    turn returns. A process that dies in between writes neither, and a
    `started` row with nothing after it is exactly what a live turn looks
    like: `items_with_unfinished_rounds` calls the item mid-round, and
    `reap_abandoned_rounds`, which reads only terminal rows, never sees its
    round. On 2026-09-15 systemd-oomd killed the whole unit at 04:48:34Z two
    minutes into #1131's round; supervisord had everything back in half a
    minute, and every autocode poll declined "a round is already open" for
    the next thirteen and a half hours.

    A turn runs inside the backend process, so one whose `started` row
    predates this process's boot cannot still be running. Its row is
    `infra_failed` — a crash is not a judgment on the item, and
    `implement_outcomes` charges it to the item's outage budget and never to its
    attempt budget, which is what makes the note written below true — carrying
    the round it opened, which the reaper then closes under its usual guards (a
    detached gate or landing survives a backend restart, and still protects the
    round). Rows written after the boot are this process's own and are never
    touched.
    """
    from scripts.automod import backlog as B, state as S
    boot = _backend_boot_ts() if boot_ts is None else boot_ts
    if not boot:
        return []
    orphans = [(iid, rows[-1]) for iid, rows in B.implement_history(S.LEDGER_PATH).items()
               if str(rows[-1].get("phase") or "") == "started"
               and 0 < float(rows[-1].get("ts") or 0) < boot]
    if not orphans:
        return []
    starts = [e for e in S.read_events(limit=10**9) if e.get("event") == "round_start"]

    def stamp(t: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    settled: list[dict] = []
    for iid, row in orphans:
        ts = float(row["ts"])
        rid = _orphan_round(starts, iid, ts, boot)
        why = (f"the backend restarted at {stamp(boot)} under a turn started {stamp(ts)}; "
               f"no terminal row was written")
        rec = infra_failed_row(iid, session_id=None, round_id=rid, num_turns=None,
                               stop_reason="backend_restarted", errors=[why], boot=boot)
        S.append_event(rec)
        B.note_item(iid, f"implement turn lost: {why}; not counted as an attempt "
                         f"(charged once to the item's outage budget, "
                         f"backend boot {stamp(boot)})"
                         + (f" (round {rid})" if rid else ""))
        logger.warning("backlog #%s: %s (round %s)", iid, why, rid)
        settled.append(rec)
    return settled


# Once per process. Every row older than the boot is settled by the first pass
# that succeeds, and rows written afterwards are never this pass's business.
_boot_settled = {"done": False}


def _settle_boot_orphans() -> None:
    """`settle_orphaned_turns`, then the reaper for the rounds it named — at
    the first poll after a boot rather than at housekeeping's next 900 s tick."""
    try:
        if settle_orphaned_turns():
            for r in reap_abandoned_rounds():
                logger.info("%s round %s after a backend restart: %s",
                            r.get("verb", "reaped"), r["round_id"], r["reason"])
        _boot_settled["done"] = True
    except Exception as exc:  # noqa: BLE001 — retried at the next poll
        logger.warning("settle_orphaned_turns failed: %s", exc)


def _loop_is_free(depth: int | None = None) -> tuple[bool, str]:
    """Every gate the loop itself enforces, checked here first so a queued
    item does not spend a full agent turn discovering it cannot proceed.

    `depth` rounds may be open at once (`round_depth`). Everything else is
    unchanged by it: a `landing` promotion still holds every new round back,
    which is also what lets a landing wait out the other round's turn."""
    depth = round_depth() if depth is None else max(1, int(depth))
    from scripts.automod import state as S, worktree as W

    if not S.is_enabled(LIVE_ROOT):
        return False, "automod.enabled is false"
    if S.is_halted():
        return False, "promotions are halted"
    if S.is_broken():
        return False, "guardian is BROKEN"
    current = S.read_current()
    # The chamber (`automod.chamber`): only `land` needs the observation
    # window closed. The turn and the gate touch the round's worktree and the
    # canary ports, and triage and digest turns already run on the live
    # backend while a promotion is observed. So an `observing` promotion no
    # longer holds the next round back — its landing waits for the settle
    # (`promote.wait_for_settle`). A `landing` one still does: the backend is
    # about to restart underneath whatever starts.
    if current and not (current.get("state") == "observing" and S.chamber_enabled(LIVE_ROOT)):
        return False, (f"promotion {str(current.get('commit'))[:8]} is under "
                       f"observation ({current.get('state')})")
    if S.read_rollback_request():
        return False, "a rollback request is pending"
    # A landing holds the automod lock across its whole promotion — the
    # under-lock re-gate (449 s on 2026-09-17, of which the tests rung was
    # 408 s) and then `wait_idle` — and `automod_start` refuses on that same
    # lock file. Neither of the two reads below can see that hold:
    # `current.json` is only written as `landing` once the promoter is running
    # inside the lock, and the registered-worktree read goes quiet at exactly
    # the moment a landing is rewriting the tree — and a *failed* one comes
    # back empty, which is the same answer as "nothing is open" (see
    # `worktree.list_registered`). So this read comes first and comes from the
    # same file the refusal is read from: a round that starts inside the window
    # can neither open, and its own turn is the one `wait_idle` then waits out
    # on a budget longer than the turn's ceiling (`idle_hard_max_wait_s` 9600
    # vs `max_duration_seconds` 9000 since 2026-12-24; 4500 vs 3600 before) —
    # #1210's turn sat 8m35s from dispatch to `round_start` while the landing
    # burned the same window.
    lock = S.landing_lock()
    if lock:
        return False, (f"round {str(lock.get('owner'))[len('land-'):]} holds the automod lock "
                       f"since {lock.get('since')} (pid {lock.get('pid')})")
    # Only worktrees the loop itself owns count as an open round: the round
    # worktrees and the review/calibration checkouts, all under
    # `~/lloyd-work`. `git worktree list` also reports anything a model or a
    # human added elsewhere — on 2026-09-13 a round's own scratch checkout at
    # `/tmp/wt484` was left behind and blocked every implement poll for
    # eleven hours ("a round is already open (1 worktree(s))") with nothing
    # in flight. A stray registration is logged, never counted or removed.
    # A read that fails is not an empty list: it declines, because both the
    # depth guard and the landing guard are satisfied by zero.
    try:
        paths = W.prune_orphans(LIVE_ROOT)
    except W.WorktreeListUnavailable as exc:
        return False, f"cannot list round worktrees: {exc}"
    owned, stray = _loop_worktrees(paths)
    # Said when the set changes, not on every 60 s look.
    if set(stray) != _last_strays["paths"]:
        _last_strays["paths"] = set(stray)
        if stray:
            logger.info("autocode: ignoring %d worktree(s) that are not a round under %s: %s",
                        len(stray), _LOOP_WORKTREE_ROOT, ", ".join(stray[:3]))
    if len(owned) >= depth:
        return False, (f"a round is already open ({len(owned)} worktree(s))" if depth == 1 else
                       f"{len(owned)} round(s) open, depth {depth}")
    # A round that has passed its gate is about to land, and its landing
    # waits out every autocode turn in flight (`promote.wait_for_rounds`).
    # `current.json` only reads `landing` once the promoter is running; in
    # between, a freed slot starts a fresh turn the landing must then sit
    # behind for its whole length. On 2026-09-17 #1204's gate passed at
    # 17:03:34 and the other slot was claimed at 17:03:53.
    landing = _rounds_about_to_land(owned)
    if landing:
        if landing[0] == FLUSH_HOLD:
            return False, "a restart flush is running (the land train)"
        return False, f"round {landing[0]} passed its gate and is landing"
    return True, "free"


#: The stray registrations `_loop_is_free` last logged.
_last_strays: dict[str, set] = {"paths": set()}


#: What `_rounds_about_to_land` names while a flush holds the loop.
FLUSH_HOLD = "(flush)"


def _rounds_about_to_land(worktrees: list[str]) -> list[str]:
    """Open loop rounds whose last gate passed, or whose landing is running —
    and whose landing will RESTART the services.

    The hold exists so a freed slot does not start a turn the landing must
    then wait out, because the restart would kill it. A landing that changes
    nothing either service has loaded restarts nothing and waits for nobody
    (`promote.restart_needed`), so it holds nobody back either: on the night
    of 2026-09-18 that was 10 of 19 promotions, each of which kept every slot
    empty from its gate's pass until it landed — up to a whole observation
    window behind the promotion before it. A round whose report cannot be
    read, or names no paths, holds as before.

    The land train (`automod.landing.defer_restart`): a gated round whose
    landing will only MERGE (`promote.landing_is_eager` is []) restarts
    nothing now either, so it holds nobody back; an eager one (a venv,
    `agent-services/`) still does. And while a flush is running
    (`flush.running`, live pid) every slot is held — the flush's restart is
    exactly the one a new turn must not start under.
    """
    from scripts.automod import state as S
    out: list[str] = []
    try:
        if S.flush_in_progress():
            out.append(FLUSH_HOLD)
    except Exception:  # noqa: BLE001 — an unreadable marker is not a flush
        pass
    for raw in worktrees:
        # The id nearest the leaf (`<root>/SM_x/home/lloyd`): inside a gate the
        # root itself sits under the gating round's `SM_…/home`, so the first
        # `SM_` component names the round running the tests, not this one.
        rid = next((part for part in reversed(Path(raw).parts) if part.startswith("SM_")), "")
        if not rid:
            continue
        try:
            report = json.loads((S.ROUNDS_DIR / rid / "gate.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report = None
        landing = bool(S.land_in_progress(rid))
        if not landing and not (isinstance(report, dict) and report.get("ok") is True
                                and not S.gate_in_progress(rid)):
            continue
        if isinstance(report, dict) and report.get("ok") is True and not _landing_restarts(
                rid, str(report.get("head") or ""), report.get("changed_paths"), report):
            continue
        out.append(rid)
    return out


# `{(round, head): (asked at, restarts)}`. `_loop_is_free` runs on every
# declined look, a minute apart, for as long as a gated round waits; the
# answer for one commit changes only if a process imports one of its files
# meanwhile, and the promoter asks again, under the lock, either way.
_RESTART_VERDICTS: dict[tuple[str, str], tuple[float, bool]] = {}
_RESTART_VERDICT_TTL = 120.0


def _landing_restarts(rid: str, head: str, changed, report: dict | None = None) -> bool:
    """Whether landing this gated round will restart the services NOW. Fails
    closed: anything unreadable is a restart, and the round holds. On the land
    train a landing that needs a restart but is not eager leaves it to the
    flush, and holds nothing."""
    if not head or not isinstance(changed, list) or not changed:
        return True
    now = time.time()
    hit = _RESTART_VERDICTS.get((rid, head))
    if hit and now - hit[0] < _RESTART_VERDICT_TTL:
        return hit[1]
    try:
        from scripts.automod import promote as P
        restarts, _ = P.restart_needed([str(p) for p in changed], in_backend=True)
        if restarts and not P.landing_is_eager([str(p) for p in changed], report):
            restarts = False
    except Exception:  # noqa: BLE001
        restarts = True
    if len(_RESTART_VERDICTS) > 64:
        _RESTART_VERDICTS.clear()
    _RESTART_VERDICTS[(rid, head)] = (now, bool(restarts))
    return bool(restarts)


_LOOP_WORKTREE_ROOT = Path.home() / "lloyd-work"


#: The directory names under the loop's root that ARE a loop checkout: a round
#: (`SM_<stamp>`, and the rehearsal's `SM_<stamp>-drill`) and a review or
#: calibration checkout (`review_<label>`). Everything else under the root is
#: somebody's scratch.
_LOOP_WORKTREE_PREFIXES = ("SM_", "review_")
#: A digit-led `SM_` name that is not exactly a minted round id (`SM_<8>_<6>`, or
#: its `-drill`) is a session's scratch named after a round, not a round:
#: `SM_20261222_130302-base-613ca43bc/home/lloyd`, cut by hand at a round's base,
#: counted as an open round from 2026-12-22 13:03, and the guard logged "3 round(s)
#: open, depth 2" 16 times by 12-24 10:17 (`SM_5281_check` is the same shape).
#: Letter-led names (`SM_A`, the tests' rounds) are left to the prefix rule.
_PSEUDO_ROUND = re.compile(r"SM_\d(?!\d{7}_\d{6}(?:-drill)?$).*")


def _loop_worktrees(paths: list[str]) -> tuple[list[str], list[str]]:
    """`(owned, stray)`: registered worktrees that are a loop checkout, and not.

    Owned is decided by NAME, not by being under `~/lloyd-work`. On 2026-10-01
    worker sessions left four scratch checkouts there (`1858-base`, `base1961`,
    `check-1919-owed`, `check-1929-owed`); each counted as an open round, the
    first took one of the two slots for two days, and from 08:20Z to 14:04Z
    the loop read "4 round(s) open, depth 2" with 58 items ready and nothing
    in flight. It is 2026-09-13's `/tmp/wt484` stall again, one directory in.

    The main checkout is neither — it is the repo. Resolved, so a symlinked
    home cannot make an owned worktree look stray."""
    root = str(_LOOP_WORKTREE_ROOT.resolve())
    live = str(Path(LIVE_ROOT).resolve())
    owned, stray = [], []
    seen: set[str] = set()
    for raw in paths:
        try:
            resolved = str(Path(raw).resolve())
        except OSError:
            resolved = raw
        if resolved == live:
            continue
        top = resolved[len(root) + 1:].split("/", 1)[0] if resolved.startswith(root + "/") else ""
        if not top.startswith(_LOOP_WORKTREE_PREFIXES) or _PSEUDO_ROUND.fullmatch(top):
            stray.append(raw)
        elif top not in seen:
            # One round, one entry. The review rung registers its snapshot as a
            # second worktree INSIDE the round's own directory
            # (`<round>/gate-state/review-<head>`), and counted per registration
            # a single round in review read as two open rounds: at depth 2 the
            # other slot could not start for as long as any review ran — 16.2 h
            # of review time in the week to 2026-11-22.
            seen.add(top)
            owned.append(raw)
    return owned, stray


def _age_phrase(ts: float | None) -> str:
    if not ts:
        return "recently"
    days = max(0, int((time.time() - float(ts)) // 86400))
    return "today" if days == 0 else f"{days} day{'s' if days != 1 else ''} ago"


HOUSEKEEPING_KEY = "last_housekeeping"
_last_decline: dict[str, Any] = {"why": "", "at": 0.0}
#: A standing decline is said again at INFO this often. Once-per-reason kept the
#: log readable and made a six-hour stall (2026-10-01) one line long.
DECLINE_RELOG_SECONDS = 1800.0


def _log_decline(why: str) -> None:
    """One decline: INFO when the reason is new or has stood for
    `DECLINE_RELOG_SECONDS` since it was last said, DEBUG otherwise."""
    now = time.monotonic()
    fresh = why != _last_decline["why"] or now - float(_last_decline["at"]) >= DECLINE_RELOG_SECONDS
    if fresh:
        _last_decline["at"] = now
        # Scorecard row 14 classes idle minutes by the reason in force (2026-12-24).
        from scripts.automod import scorecard as _SC
        _SC.ledger_decline(why)
    _last_decline["why"] = why
    (logger.info if fresh else logger.debug)("autocode: not queueing — %s", why)


def _housekeeping_due(queue: WorkQueue, src_cfg: dict) -> bool:
    """Whether the board passes are due: once per `interval_seconds`.

    They used to ride the source's own watermark. Now that a declined round
    check is retried in `retry_seconds`, they need their own, or a 60-second
    retry would walk the whole board — reap, close, reconcile, expire — every
    minute a round is under observation.
    """
    wait = int(src_cfg.get("interval_seconds", 900))
    last = queue.wm_get(NAME, HOUSEKEEPING_KEY)
    if last:
        try:
            from datetime import datetime, timezone
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()
            if elapsed < wait:
                return False
        except ValueError:
            pass
    return True


async def enqueue_if_due(queue: WorkQueue, src_cfg: dict) -> str | None:
    """Housekeeping on its own clock, then: is the loop free, and is there work?

    Returns `DECLINED` when the loop is not free, or when the enqueue
    coalesced against a round row still in flight, so the pool looks again in
    `retry_seconds` instead of a whole `interval_seconds` — `execute`
    re-checks the gates at run time, so looking early is safe. Anything else
    (nothing confirmed, enqueued) returns None and the watermark advances as
    it always has.
    """
    from datetime import datetime, timezone

    from scripts.automod import backlog as B, state as S
    from workers.sources import DECLINED

    # Both board walks off the event loop: each reads every item file and the
    # ledger several times (~2 s for `select_confirmed` alone), and this loop
    # serves every HTTP request and streams every chat turn.
    if not _boot_settled["done"]:
        await asyncio.to_thread(_settle_boot_orphans)
    if _housekeeping_due(queue, src_cfg):
        await asyncio.to_thread(_housekeeping, src_cfg)
        queue.wm_set(NAME, HOUSEKEEPING_KEY, datetime.now(timezone.utc).isoformat())
    # A `landing` record nothing is running holds every round below forever
    # (2026-10-26: a reboot under a flush, 2.3 days, 128 items). Released
    # first, so its merged commits are pending when the flush is asked.
    await asyncio.to_thread(_release_stranded_quietly)
    # The land train, before the free check: at a natural gap the flush takes
    # it, and its marker then holds the next round (`_rounds_about_to_land`).
    await asyncio.to_thread(_maybe_flush, queue)
    # `git worktree prune` + `list` under the hood: a git lock a landing holds
    # would otherwise stall every request this loop serves.
    free, why = await asyncio.to_thread(_loop_is_free)
    if not free:
        # Once per reason at INFO: at a 60 s retry the same sentence would
        # otherwise fill the log for the forty minutes a round runs.
        _log_decline(why)
        # The reaper, at the retry cadence while the loop is held. It ran at
        # turn end and then only with housekeeping, so a round whose gate
        # finished AFTER its turn did — three of 2026-09-18's four lost rounds
        # — sat for up to `interval_seconds`, and an open round with a passed
        # gate is exactly what `_rounds_about_to_land` holds the other slots
        # for. It is cheap (the ledger's tail, the session snapshot) and its
        # conditions are the ones it has at turn end; what it finds is either
        # landed (`_land_if_passed`) or closed, a minute after the gate says.
        await asyncio.to_thread(_reap_quietly)
        return DECLINED
    # The gear change (2026-09-15): while autotriage's sweep still has open
    # items to read, no round starts. The round hold would otherwise keep the
    # sweep to the gaps between rounds — a third of the wall clock — and a
    # day of no landings buys every item on the board a reading and a rank.
    # Rounds resume by themselves when `sweep_pending` reaches 0. Ships off
    # like the sweep itself; config.yaml turns both on for the sprint.
    if bool(src_cfg.get("yield_to_sweep", False)):
        pending = await asyncio.to_thread(B.sweep_pending, S.LEDGER_PATH)
        if pending:
            why = f"yielding to the backlog sweep ({pending} item(s) unread)"
            _log_decline(why)
            return DECLINED
    # A round row still queued or running coalesces any enqueue below. Asked
    # first, because `select_confirmed` walks the whole board (~2 s) and a
    # decline is retried every `retry_seconds`.
    depth = round_depth(src_cfg)
    slot = None
    for i in range(depth):
        if not await asyncio.to_thread(queue.has_live, _slot_key(i)):
            slot = i
            break
    if slot is None:
        _log_decline("enqueued, not yet claimed: the previous round's row is still in flight")
        return DECLINED
    if await asyncio.to_thread(B.select_confirmed, S.LEDGER_PATH) is None:
        # Nothing confirmed yet — but triage confirms one every few minutes
        # while it has work, and a full `interval_seconds` wait here left a
        # fresh confirmation idle for up to 15 minutes. Look again in
        # `retry_seconds` (the look is a board walk off the event loop).
        # Logged like every other decline: an input-starved loop otherwise
        # reads, in the log, exactly like one that is not running.
        _log_decline("nothing ready: no confirmed item in the implement pool")
        return DECLINED
    new_id = queue.enqueue(
        source=NAME, kind="round",
        payload={"max_turns": int(src_cfg.get("max_turns", DEFAULT_MAX_TURNS)),
                 # Carried in the payload like the budget, so a queued item runs
                 # under the config that was live when it was enqueued.
                 "structured_outcome": bool(src_cfg.get("structured_outcome", True))},
        priority=int(src_cfg.get("priority", DEFAULT_PRIORITY)),
        dedup_key=_slot_key(slot),
    )
    if new_id is None:
        # Coalesced: the previous round's queue row is still `running`. The
        # loop reads free the moment `automod_abort` removes the worktree, but
        # the turn then spends one to three minutes on its finalizer, and
        # returning None here stamped the watermark as a spent interval — the
        # next look came 900 s later. 56 such gaps in the week to 2026-09-14,
        # median 12.6 min, ~20 h of a free loop. It is a decline: look again
        # in `retry_seconds`.
        logger.debug("autocode: not queueing — the previous round's row is still in flight")
        return DECLINED
    logger.info("Enqueued backlog implement id=%d (slot %d of %d)", new_id, slot + 1, depth)
    # A round went out: the next decline is news, whatever it says.
    _last_decline["why"] = ""
    # One row per look. With a slot still empty, the next look is a retry
    # away rather than an interval — a decline in everything but name.
    return DECLINED if slot + 1 < depth else None


def implement_turns_in_flight(queue: WorkQueue | None = None, *,
                              exclude_key: str | None = None) -> int:
    """This source's live slot rows (queued, claimed or running), less
    `exclude_key` — the count `promote.flush_due` reads as a natural gap at 0.
    One definition for the backend's flush trigger and `round status`, which
    runs in its own process and opens the shared queue by its configured path."""
    if queue is None:
        from workers.queue import configured_db_path, get_queue
        try:
            queue = get_queue()
        except Exception:  # noqa: BLE001 — not the backend: no singleton yet
            queue = get_queue(configured_db_path())
    slots = sum(1 for i in range(round_depth())
                if _slot_key(i) != exclude_key and queue.has_live(_slot_key(i)))
    # A resume turn is an implement turn too: a flush restart would kill it.
    try:
        return slots + _live_resume_rows(queue)
    except Exception:  # noqa: BLE001 — the slot count still stands
        return slots


def _maybe_flush(queue: WorkQueue | None = None, *, exclude_key: str | None = None) -> None:
    """Start a land-train flush when `promote.flush_due` says so. Never raises.

    Asked on every look (before the free check, so a flush wins a natural gap
    over the next round) and at the end of every implement turn. The count of
    implement turns in flight is this source's live slot rows, less the turn
    asking (`exclude_key`): zero is the natural gap, where the drain is
    cheapest. With nothing pending this reads one missing file and returns."""
    try:
        from scripts.automod import state as S
        if not S.read_pending():
            return
        from scripts.automod import round as R
        live = implement_turns_in_flight(queue, exclude_key=exclude_key)
        started = R.maybe_flush(by="autocode", rounds_in_flight=live)
        if started:
            logger.info("autocode: land-train flush — %s", started)
    except Exception as exc:  # noqa: BLE001
        logger.warning("land-train flush trigger failed: %s", exc)


def _release_stranded_quietly() -> None:
    """`promote.release_stranded_landing`, guarded: never raises."""
    try:
        from scripts.automod import promote as P
        out = P.release_stranded_landing(by="autocode")
        if out:
            logger.warning("autocode: released a stranded landing record for %s "
                           "(requeued %s, not in main %s)", str(out.get("commit"))[:8],
                           out.get("requeued"), out.get("not_in_main"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("stranded-landing check failed: %s", exc)


def _reap_quietly() -> None:
    """`reap_abandoned_rounds`, guarded: a backstop never takes the scheduler down."""
    try:
        for r in reap_abandoned_rounds():
            logger.info("%s round %s while the loop was held: %s",
                        r.get("verb", "reaped"), r["round_id"], r["reason"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("reap while held failed: %s", exc)


def _housekeeping(src_cfg: dict) -> None:
    """The board passes, never beside a turn end's (`_turn_end_passes`)."""
    with _BOARD_PASS_LOCK:
        _housekeeping_passes(src_cfg)


def _housekeeping_passes(src_cfg: dict) -> None:
    """The board passes. Each is guarded: none may take the scheduler down."""
    from scripts.automod import backlog as B, state as S

    try:
        reap_abandoned_rounds()
    except Exception as exc:  # the backstop must never take the scheduler down
        logger.warning("reap_abandoned_rounds failed: %s", exc)
    try:
        # Landed items used to stay open forever: nothing joined `promoted`,
        # `settled` and `finished` back to the item. Same rule as the reaper —
        # this must never take the scheduler down.
        for r in B.close_settled_items(S.LEDGER_PATH,
                                       close_members=bool(src_cfg.get("close_members_on_settle", True))):
            logger.info("backlog #%s landed: %s (acceptance=%s)", r["item_id"],
                        "closed" if r["closed"] else "noted, left open", r["acceptance"])
    except Exception as exc:
        logger.warning("close_settled_items failed: %s", exc)
    try:
        # The regression check reads a promotion after it settles, so its
        # rollback lands on an item the closer above already closed.
        for r in B.reopen_reverted_landings(S.LEDGER_PATH):
            logger.info("backlog #%s reopened to %s: landing %s was reverted",
                        r["item_id"], r["to"], r["commit"][:8])
    except Exception as exc:
        logger.warning("reopen_reverted_landings failed: %s", exc)
    tri = _source_cfg("autotriage")
    try:
        # Before the reconcile, so a released member is judged in the same
        # pass.
        for r in B.unfold_spent_umbrellas(S.LEDGER_PATH):
            logger.info("umbrella #%s unfolded, %d member(s) released: %s",
                        r["umbrella_id"], len(r["released"]), r["reason"])
    except Exception as exc:
        logger.warning("unfold_spent_umbrellas failed: %s", exc)
    try:
        # One automatic second life, through triage, before the reconcile
        # would park the item for a human. See `B.retriage_spent_items`.
        for r in B.retriage_spent_items(S.LEDGER_PATH,
                                        enabled=bool(src_cfg.get("retriage_spent", True))):
            logger.info("backlog #%s sent back through triage: %s", r["item_id"], r["reason"])
    except Exception as exc:
        logger.warning("retriage_spent_items failed: %s", exc)
    try:
        # A `confirmed` with no contract back to triage, before the reconcile
        # would file it as `up_next` that no round can serve.
        for r in B.retriage_contractless_confirmations(
                S.LEDGER_PATH, enabled=bool(src_cfg.get("retriage_spent", True))):
            if r.get("capped"):
                logger.warning("backlog #%s: contractless again after %d re-triages; owed "
                               "a decision", r["item_id"], r["attempts"])
            else:
                logger.info("backlog #%s sent back through triage: %s", r["item_id"], r["reason"])
    except Exception as exc:
        logger.warning("retriage_contractless_confirmations failed: %s", exc)
    if bool(_source_cfg("owed-check").get("apply", False)):
        try:
            # A close owed-check ruled and the carrier guard refused is retried
            # once every human-only step is discharged or carried; nothing else
            # ever comes back for it. Only while owed-check applies its rulings.
            from scripts.automod import owed as _O
            for r in _O.retry_carrier_refused_closes(S.LEDGER_PATH):
                logger.info("backlog #%s: owed-check close retried (refused %s): closed=%s",
                            r["item_id"], r["refused_at"], r.get("closed"))
        except Exception as exc:
            logger.warning("retry_carrier_refused_closes failed: %s", exc)
    try:
        # Status is the pipeline's state machine and the ledger is its source
        # of truth: every poll, anything the two disagree on moves. This is
        # also what migrated the board on 2026-09-09.
        for r in B.reconcile_statuses(S.LEDGER_PATH,
                                      enabled=bool(src_cfg.get("status_pipeline", True)),
                                      retriage_enabled=bool(src_cfg.get("retriage_spent", True))):
            logger.info("backlog #%s: %s → %s", r["item_id"], r["from"], r["to"])
    except Exception as exc:
        logger.warning("reconcile_statuses failed: %s", exc)
    try:
        # Held confirmations enter the pool as rounds drain it. Triage releases
        # at the start of its own runs too; this is the path that still works
        # when triage is switched off, so nothing it held can strand. Floor and
        # switch come from triage's config block, which owns the gate.
        for r in B.release_held_confirmations(
                S.LEDGER_PATH, floor=int(tri.get("implement_pool_floor", B.IMPLEMENT_POOL_FLOOR)),
                enabled=bool(tri.get("hold_confirmations", True))):
            logger.info("backlog #%s released from hold: %s", r["item_id"], r["reason"])
    except Exception as exc:
        logger.warning("release_held_confirmations failed: %s", exc)
    try:
        # The hard bound: a self-filed draft nothing picked up in
        # `expire_spawns_after_days` (B.spawn_expiry_days) is closed, tagged,
        # reopenable. Same rule as the two above — never takes
        # the scheduler down. Off: held items only accumulate, visible in the
        # triage skip summary and the scorecard gauge, never lost.
        for r in B.expire_stale_spawns(S.LEDGER_PATH,
                                       enabled=bool(src_cfg.get("expire_spawns", True))):
            logger.info("backlog #%s expired after %s d untouched", r["item_id"], r["age_days"])
    except Exception as exc:
        logger.warning("expire_stale_spawns failed: %s", exc)
    try:
        # One scorecard row a day, so the report has a trend. Nothing else
        # writes the file (see `scorecard.record_if_due`).
        from scripts.automod import scorecard as SC
        if SC.record_if_due() is not None:
            logger.info("scorecard row recorded")
    except Exception as exc:
        logger.warning("scorecard record failed: %s", exc)
    try:
        # Work-root hygiene: a read-only plan once a day on its own thread, one
        # `hygiene_plan` ledger row; it acts only under
        # `automod.hygiene.apply_unattended`, which ships off.
        from scripts.automod import hygiene as HY
        HY.housekeeping_tick()
    except Exception as exc:
        logger.warning("hygiene pass failed: %s", exc)


def _escalate_review_disagreement(candidate, round_id: str | None) -> bool:
    """When the round just recorded is a review disagreement: note it, tag it
    and write `review_escalated`. True when it escalated.

    Nobody is told. Until 2026-10-05 this announced "#N needs you" once the
    item's automatic second life was used up; twelve fired in the fourteen days
    before, and each was answered by reading the grader's finding and doing what
    it recommended. The item's spent attempt already leaves a `decide` entry on
    its owed list, the owed-check job rules on it — reopen, reopen with the
    clause amended (`owed.amend_item_clause`), or close — and offers open items
    owed a decision first. A toast for a call that is not the listener's is one
    a person learns to ignore."""
    from scripts.automod import backlog as B, state as S
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH).get(candidate.id, ("", ""))
    if not detail.startswith("review disagreement"):
        return False
    B.note_item(candidate.id, f"escalated: {detail}")
    B.tag_item(candidate.id, add=("review-disagreement",))
    S.append_event({"event": "review_escalated", "item_id": candidate.id,
                    "round_id": round_id, "reason": detail[:400],
                    "decider": "retriage" if _second_life_owed(candidate) else "owed-check"})
    return True


def _second_life_owed(candidate) -> bool:
    """Whether housekeeping, not a person, handles this spend next: an
    umbrella is always unfolded (`backlog.unfold_spent_umbrellas`); any
    other item is re-triaged while `retriage_spent` is on and it has not had
    its one re-triage. `backlog.second_life_owed` is the definition; the
    reconciler's spent park reads it too."""
    from scripts.automod import backlog as B, state as S
    try:
        return B.second_life_owed(
            candidate, S.LEDGER_PATH,
            retriage_enabled=bool(_source_cfg(NAME).get("retriage_spent", True)))
    except Exception:  # noqa: BLE001 — when unsure, tell the human
        return False


def _source_cfg(name: str) -> dict:
    """Another worker source's config block, or `{}` when config is unreadable."""
    try:
        from app.config import CONFIG
        return dict(((CONFIG.get("workers") or {}).get("sources") or {}).get(name) or {})
    except Exception:  # noqa: BLE001
        return {}


def _round_opened_since(events: list[dict], since_ts: float, *,
                        item_id: int | None = None,
                        session_id: str | None = None) -> str | None:
    """The round this turn opened: the latest `round_start` since it began.

    By time alone that was exact while one round ran at a time. With two
    (`max_inflight` > 1) the latest row may be the OTHER turn's, and a
    `finished` row naming the wrong round hands the reaper a round that is
    still being worked on. `round_start` has carried the opener's
    `session_id` and the `item_id` since the orphan fix: a row that names
    either one and names someone else is not ours. A row naming neither (a
    ledger from before those fields) matches as it always did.
    """
    for ev in reversed(events):
        if ev.get("event") != "round_start" or float(ev.get("ts") or 0) < since_ts:
            continue
        theirs_s, theirs_i = ev.get("session_id"), ev.get("item_id")
        if session_id and theirs_s and theirs_s != session_id:
            continue
        if item_id is not None and theirs_i is not None and int(theirs_i) != int(item_id):
            continue
        return ev.get("round_id")
    return None


def _red_tree_settled_at_pickup(candidate) -> dict:
    """Ask a red-tree item's own nodes whether they are still red, before the attempt.

    Blocking (one pytest run in one throwaway worktree, bounded by
    `gate.PICKUP_PROBE_TIMEOUT`) — `execute` calls it through `asyncio.to_thread`
    so a hung probe cannot idle the worker's event loop.

    Every failure mode, including this function's own, answers `attempt`. Not
    probing is always safe; closing on a probe that never ran is the one way to
    make a live red tree read as fixed.
    """
    from scripts.automod import backlog as B, gate as G, worktree as W
    try:
        # Finding 11 (2026-12-23 review): the probe runs on the pool's clock,
        # before the turn, so every re-offer of a red-tree item paid it again out
        # of the turn's budget (#5335, #5347, #5331: 3213-3280 s against 3526).
        # A conclusive "still red" at this HEAD is the same answer until HEAD
        # moves, so it is kept per (item, HEAD) for `PICKUP_PROBE_CACHE_TTL_S`.
        head = W.head(LIVE_ROOT) or ""
        # The deciding functions ride in the key: constant in production, and a
        # test that substitutes either can never be answered from another's run.
        key = (int(candidate.id), head, id(B.close_healed_red_tree_at_pickup),
               id(G.red_tree_state_at_head))
        hit = _PICKUP_PROBE_CACHE.get(key) if head else None
        if hit and time.time() - hit[0] < PICKUP_PROBE_CACHE_TTL_S:
            return {**hit[1], "cached": True}
        # One tree for both halves of the decision: the nodes are run at THIS
        # tree's HEAD, and the ancestry rule is checked against the same sha.
        out = B.close_healed_red_tree_at_pickup(
            candidate, lambda nodes: G.red_tree_state_at_head(nodes, live_root=LIVE_ROOT),
            live_root=LIVE_ROOT)
        if (head and out.get("action") == "attempt" and str(out.get("head") or "") == head
                and str(out.get("reason") or "").startswith("still red at")):
            if len(_PICKUP_PROBE_CACHE) > 256:
                _PICKUP_PROBE_CACHE.clear()
            _PICKUP_PROBE_CACHE[key] = (time.time(), dict(out))
        return out
    except Exception as exc:  # noqa: BLE001 — a broken probe must not stop the loop
        return {"action": "attempt",
                "reason": f"pickup probe errored: {type(exc).__name__}: {exc}"}


#: `{(item id, live HEAD, deciders): (when, the probe's "still red" answer)}`.
_PICKUP_PROBE_CACHE: dict[tuple, tuple[float, dict]] = {}
PICKUP_PROBE_CACHE_TTL_S = 6 * 3600.0


def _decline_in_flight(item_id: int, *, name: str = "", slot: str | None,
                       held_by: str, also_held: list[int] | None = None) -> dict:
    """Say *skipped, already in flight* — and say who holds it, in the ledger.

    The declining slot writes a `backlog_implement` row with `phase: "declined"`
    and no `started` row — `declined`, not `skipped`, because a `skipped` row
    takes the item's latest `started` with it (`B.implement_history`), and that
    `started` is the holder's. Both halves matter. A `started` row here would make the
    item's outcome `spent` and take an item out of rotation because someone
    looked at it; and the bare sentence *"skipped, already in flight"* is
    indistinguishable from *"no candidate"* to anyone reading the ledger a day
    later, which is the distinction #3370 asks to keep. So the row names the
    item and the holder — the other slot's queue key, which is what actually
    holds the claim — plus every other held id, so a scheduler with two free
    slots and one item reads as *"the other one has it"* rather than as an idle
    loop.

    **Dispatch-side only, deliberately, and the sibling check this does NOT add
    is `scripts/automod/round.py::start` refusing a second open round for the
    same item.** That is defence in depth behind this one, #3370 lists it as out
    of scope and owes the ruling on it, and `round.py` is not in this diff — the
    guard lives where the candidate is chosen, so no second session is ever
    dispatched to discover the collision at its first `automod_start`.
    """
    from scripts.automod import state as S
    S.append_event({"event": "backlog_implement", "item_id": item_id,
                    "phase": "declined", "slot": slot, "held_by": held_by,
                    **({"name": name[:200]} if name else {}),
                    **({"also_held": list(also_held)[:10]} if also_held else {}),
                    "summary": f"skipped, already in flight: item {item_id} is held "
                               f"by {held_by}"})
    print(f"[autocode] item {item_id} declined: already in flight in {held_by}")
    return {"status": "skipped", "item_id": item_id, "held_by": held_by,
            "summary": f"skipped, already in flight: #{item_id} is held by {held_by}"}


#: Selection and its claim are one step. Off the event loop, two slots select
#: in two threads, and without this both would name the same item and the
#: second would decline it while another item was ready.
_SELECT_LOCK = threading.Lock()
#: The turn-end board passes and housekeeping's never walk the same item files
#: at once; both run in threads.
_BOARD_PASS_LOCK = threading.Lock()


def _select_and_claim(slot: str | None) -> tuple[Any, str | None, list]:
    """`(pair, held_by, held)`: the candidate, and the claim on it, in one step.

    Blocking (a whole-board walk, ~2 s) — `execute` runs it in a thread. `pair`
    is None when nothing is ready, and `held` then lists what another slot holds;
    `held_by` names the slot that already holds the candidate."""
    from scripts.automod import backlog as B, state as S
    with _SELECT_LOCK:
        pair = B.select_confirmed(S.LEDGER_PATH)
        if pair is None:
            return None, None, B.implement_held_confirmed(S.LEDGER_PATH)
        return pair, B.claim_for_implement(slot, pair[0].id), []


def _offer_blocks(candidate, triage, warm: dict | None) -> tuple[str, dict]:
    """(re-offer banner + strategy block, arm fields). Ledger reads: run in a thread."""
    strategy, arm_fields = _strategy_for(candidate, triage, warm)
    return _reoffer_for(candidate.id) + strategy, arm_fields


def _record_start(candidate, budget: int, slot: str | None, arm_fields: dict,
                  warm: dict | None) -> None:
    """The `started` row and the board move. `set_status` walks the board: run in a thread."""
    from scripts.automod import backlog as B, state as S
    S.append_event({"event": "backlog_implement", "item_id": candidate.id,
                    "phase": "started", "name": candidate.name[:200],
                    "budget": budget, "slot": slot, **arm_fields,
                    **({"continues_session": warm["session_id"], "chain": warm["chain"],
                        "history_tokens": warm["history_tokens"]} if warm else {})})
    B.set_status(candidate.id, "in_progress", "automod round starting")


def _turn_end_passes(item_id: int, started: float, exclude_key: str | None) -> None:
    """Settle sweep, reconcile and land-train trigger after a turn. Never raises.

    Whole-board walks plus git: run in a thread, under `_BOARD_PASS_LOCK` so two
    turn ends (or a turn end and housekeeping) never move the same items at once."""
    from scripts.automod import backlog as B, state as S
    with _BOARD_PASS_LOCK:
        try:
            if _vault_landed_since(item_id, started):
                cfg = _source_cfg(NAME)
                for r in B.close_settled_items(
                        S.LEDGER_PATH,
                        close_members=bool(cfg.get("close_members_on_settle", True))):
                    logger.info("backlog #%s landed: %s (acceptance=%s)", r["item_id"],
                                "closed" if r["closed"] else "noted, left open", r["acceptance"])
        except Exception as exc:
            logger.warning("close_settled_items after #%s failed: %s", item_id, exc)
        try:
            B.reconcile_statuses(S.LEDGER_PATH, retriage_enabled=bool(
                _source_cfg(NAME).get("retriage_spent", True)))
        except Exception as exc:
            logger.warning("reconcile_statuses after #%s failed: %s", item_id, exc)
        # Beside the reaper, at turn end: this turn was the last thing a
        # natural gap waits for. Its own slot row is still `running`.
        _maybe_flush(exclude_key=exclude_key)


async def execute(item: QueueItem) -> dict[str, Any]:
    from scripts.automod import backlog as B, state as S

    # A resume continues a round that is already open, so the free-loop check
    # (which counts that round's own worktree) is not its gate; its own
    # preflight is (`_resume_preflight`).
    if str(getattr(item, "kind", "") or "") == "resume":
        return await _execute_resume(item)
    free, why = await asyncio.to_thread(_loop_is_free)
    if not free:
        return {"status": "skipped", "summary": why}
    # The queue key is BOTH the warm-session key and the implement claim's key,
    # so it is read once, here, above the selection it has to guard. One key for
    # both is what makes a decline provable: the holder named in the skip row is
    # the same string a reader can find in the item's later `started` row.
    slot = getattr(item, "dedup_key", None)
    # The hold is taken with the selection, in one step (`_select_and_claim`) —
    # before the red-tree probe below, before the session warm, and long before
    # the `started` row — and the placement IS the fix. The collision this
    # closes is not a tight race: between the selection and the first row that
    # mentions the item on the ledger sit a probe bounded by
    # `gate.PICKUP_PROBE_TIMEOUT` (300 s) and a session load, so two slots in
    # one tick overlap for as long as that probe takes. The two observed
    # collisions were 1 s and 2 s apart (item 3367 on 2026-10-26, item 3153 on
    # 2026-10-22, which opened two rounds two minutes apart); the second of each
    # is exactly what a refused claim turns into a skip.
    #
    # It goes above the warm path for the same reason: `_warm_session` asks
    # whether the SESSION is busy and nothing else, and 3367's second row was a
    # warm continuation of the session that already held the item.
    pair, held_by, held = await asyncio.to_thread(_select_and_claim, slot)
    if pair is None:
        # "Nothing ready" is two different sentences and the ledger has to say
        # which one this is. The pool is empty either because the board is empty
        # or because the one ready item is in the OTHER slot's hands at this
        # second — and the second is the state #3370 is about, which a reader
        # would otherwise read as an idle loop.
        if held:
            held_item, holder = held[0]
            # `.id`, not the Item: `implement_held_confirmed` answers
            # `(Item, holding slot)` pairs, and `append_event` serialises the row
            # with `json.dumps(..., ensure_ascii=False)` and no `default=`, so an
            # Item here raises TypeError inside this call — outside the `try`
            # below, so it escapes `execute` — and the ledger keeps no skip row at
            # all, which is the very collapse #3370 exists to prevent (#3487).
            return _decline_in_flight(held_item.id, name=held_item.name, slot=slot,
                                      held_by=holder,
                                      also_held=[i.id for i, _ in held[1:]])
        return {"status": "skipped", "slot": slot,
                "summary": "no confirmed item with an acceptance check"}
    candidate, triage = pair
    if held_by is not None:
        return _decline_in_flight(candidate.id, name=candidate.name, slot=slot,
                                  held_by=held_by)
    try:
        # A red-tree item whose red has already healed was picked up and worked
        # anyway, because the only closer — `close_healed_red_tree` — is reachable
        # solely from a FULL green `tests` rung. A heal that arrived on the vault
        # surface has no closer on its own route at all (#2384's was vault commit
        # `1f5900e1`, which runs no pytest), and a delta-only round never reaches the
        # closer either; the item stayed `high` on the board and the loop spent a
        # whole attempt learning what the item's own nodes answer in seconds (#2384:
        # 22 turns, `round_id: null`, nothing to change; #1846: 14 turns, closed
        # `unnecessary`). Ask before the `started` row below — that row is what spends
        # the attempt, so a probe after it is a probe that already cost one.
        settled = await asyncio.to_thread(_red_tree_settled_at_pickup, candidate)
        if settled.get("action") == "closed":
            # `declined`: no `started` of its own, so a `skipped` row here would
            # erase the item's previous attempt (`B.implement_history`).
            S.append_event({"event": "backlog_implement", "item_id": candidate.id,
                            "phase": "declined", "name": candidate.name[:200],
                            "slot": getattr(item, "dedup_key", None),
                            "reason": f"red tree healed before the attempt: "
                                      f"{settled.get('reason', '')}"[:400]})
            return {"status": "skipped", "item_id": candidate.id,
                    "summary": (f"#{candidate.id}: its own nodes pass at "
                                f"{str(settled.get('head') or '')[:12]} — closed already_done, "
                                f"no attempt spent")[:500]}

        budget = int((item.payload or {}).get("max_turns") or DEFAULT_MAX_TURNS)

        # The warm read happens BEFORE the `started` row below, and this ordering
        # is the whole fix for what it reads. `implement_outcomes` judges an item
        # by its LATEST implement row, and a `started` row with no round reads as
        # `spent` — so a banner computed after it was always empty. 0 of the 92
        # autocode sessions on record to 2026-09-13 had ever been told they were a
        # re-offer: no `from_branch`, no findings, no clause verdicts, every one a
        # fresh start.
        # Before the `started` row too: `_warm_session` reads this slot's latest
        # turn, and this attempt's own row would otherwise be it. And before the
        # strategy block: under the #1489 A/B a warm continuation inherits the
        # arm of the session it continues.
        warm = await _warm_session(slot)
        reoffer, arm_fields = await asyncio.to_thread(_offer_blocks, candidate, triage, warm)

        # Recorded BEFORE the turn. `implemented_ids` counts any event for the
        # item, so this is what makes it one attempt per item: a turn that crashes
        # or times out must not put the item back on the pile to be retried
        # unattended.
        started = time.time()
        start = asyncio.ensure_future(asyncio.to_thread(
            _record_start, candidate, budget, slot, arm_fields, warm))
        try:
            await asyncio.shield(start)
            return await _run_and_record(item, candidate, triage, budget, started, reoffer,
                                         warm=warm, slot=slot)
        except asyncio.CancelledError as cancel:
            # The pool cancelled `execute` (its own timeout, a pool stop).
            # `run_prompt_in_session` has asked the backend to stop the turn;
            # the terminal row is still owed, or `items_with_unfinished_rounds`
            # holds the item until the next boot. Shielded so a second cancel
            # cannot cut the write, and after the `started` row it closes; the
            # reaper's next pass closes any round the turn left open.
            stopping = _cancel_is_a_stop(item, started)
            # Put there by `run_prompt_in_session` when the turn was running.
            sid = getattr(cancel, "session_id", None)
            accepted = getattr(cancel, "backend_cancelled", None)
            logger.warning("backlog #%s: implement turn cancelled from outside (%s)",
                           candidate.id, "pool stop" if stopping else "pool timeout")

            async def _close() -> None:
                try:
                    await start
                    # A terminal row still being written (the cancel came during
                    # the post-turn record) is that row: wait for it, bounded,
                    # before asking whether one is owed.
                    pending = _TERMINAL_WRITES.get(candidate.id)
                    if pending is not None:
                        try:
                            await asyncio.wait_for(asyncio.shield(pending),
                                                   TERMINAL_WRITE_WAIT_SECONDS)
                        except Exception as exc:  # noqa: BLE001 — it failed or hung: write ours
                            logger.warning("backlog #%s: terminal write did not finish: %r",
                                           candidate.id, exc)
                    await asyncio.to_thread(
                        _record_cancelled, candidate, triage, started, stopping=stopping,
                        session_id=sid, cancel_accepted=accepted)
                except Exception as exc:  # noqa: BLE001 — the cancel is the error to raise
                    logger.warning("backlog #%s: no terminal row after a cancel: %s",
                                   candidate.id, exc)
            await asyncio.shield(_close())
            raise
        finally:
            _TERMINAL_WRITES.pop(candidate.id, None)
            # Every exit — landed, aborted, timed out, never ran, skipped for a
            # drain — hands the item back to the ledger's verdict. Without this the
            # early returns left an item `in_progress` that nothing would ever
            # pick up again, which is the old failure wearing a new status.
            #
            # The settle sweep first. It otherwise runs only in housekeeping, once
            # per `interval_seconds`, while `REPOLL_ON_COMPLETE` asks for the next
            # round at once — so a vault landing this turn made (which needs no
            # window) was reconciled back into `up_next` and re-picked before
            # anything closed it. #575: round one ended 22:06:27Z, its item was
            # `up_next` at :38 and in a second round at 22:08:44.
            #
            # Only after a turn that made a vault landing: the sweep walks the
            # whole board (~2.3 s measured), and a code landing has the
            # guardian's window to wait out, which housekeeping covers. All three
            # in one thread under `_BOARD_PASS_LOCK`, so a cancelled `execute`
            # cannot run two of them concurrently over the same item files.
            await asyncio.to_thread(_turn_end_passes, candidate.id, started,
                                    getattr(item, "dedup_key", None))
    finally:
        # Every exit, including the ones above that never reached a turn. A hold
        # that outlived its turn would park the item out of every pool until the
        # process restarted, which is a worse version of the bug this fixes; the
        # re-offer path — an item whose attempt closed and whose round settled —
        # has to find the pool empty of this slot's claim.
        B.release_implement_claim(slot)


def _vault_commits_since(events: list[dict], item_id: int, since_ts: float,
                         session_id: str | None = None) -> list[str]:
    """Shas of this item's successful `vault_land`s at or after `since_ts`.

    A row vouches for an item only through the `item_id` the ROW itself carries;
    the turn's `session_id` is consulted only for a row that carries none. That
    fallback is there because `item_id` is OPTIONAL at the tool boundary
    (`automod_vault_land` takes it as an optional integer: 189 of the 870
    `vault_land` rows in `promotions.jsonl` and its two monthly archives on
    2026-10-17 carry no `item_id`, 133 of those a session), and a vault-only turn
    that passed no item, or that opened no round, would otherwise have its real
    landing read as no landing — #982's turn committed to the vault, was graded 4
    of 4 met, and read as "nothing landed". The session id on the row is written
    by the tool handler from the harness's `_meta`, never by the caller's
    arguments (`agent_mcp/automod.py`, `scripts/automod/vault_round.py:land`).

    A row that DOES name an item is that item's landing and no other's, which is
    what the old unconditional `or session_id` arm got wrong: the session says
    which turn wrote the row, not which items landed. Reused sessions are the
    ordinary case, not the exception — 681 of those 870 rows carry an `item_id`
    across 344 distinct sessions, about two items to a session — and the arm
    already cost one wrong close. Item #2039's finished row carried `vault_commits`
    naming only #2027, because both turns ran on session `20261001_154803_*`, and
    `scripts.automod.backlog.settled_landings` turned those shas into an
    `item_landed` row for #2039 (backlog.py:4357-4361). This is the same rule
    `round_landing_rows` (backlog.py:823) has applied since #2903 narrowed it for
    the `landed` field: before this change the same turn was checked narrowly for
    that field and loosely for the close.
    """
    sid = str(session_id or "")
    commits = []
    for e in events:
        if e.get("event") != "vault_land" or not e.get("ok"):
            continue
        if float(e.get("ts") or 0) < since_ts:
            continue
        row_item = e.get("item_id")
        if row_item is None:
            # The row names no item, so the harness-stamped session is the only
            # attribution it can carry, and it keeps the claim. Demoting it would
            # read a vault-surface turn that really landed as one that landed
            # nothing — the direction this must never get wrong (#982).
            if sid and str(e.get("session_id") or "") == sid:
                commits.append(e.get("commit"))
        elif row_item == item_id:
            # The row names an item, so it vouches for that item alone: neither
            # this turn's session nor its round resurrects it for a third item.
            commits.append(e.get("commit"))
    return commits


def _vault_landed_since(item_id: int, since_ts: float,
                        session_id: str | None = None) -> bool:
    """Whether this turn put its work on `main` at or after `since_ts`, by either
    of the two shapes that means.

    The first is the obvious one: a `vault_land` that succeeded, returning its
    shas. The second is #2691's — the land was refused with `held_by` because
    HEAD already held every path it named (a concurrent job's pre-flight
    snapshot committed the round's bytes), with the vault review's all-`met`
    grading beside it. That turn ended with `vault_commits: []` and no round, so
    without this the close below never ran and the reconciler moved the item to
    `draft` for a content that had been durable for minutes.

    Both routes call the same predicate: `scripts.automod.backlog.
    held_by_head_landing` is what the fleet sweep's `settled_landings` reads, and
    the turn-end sweep feeds it its own window of rows. Two readers of one
    property is how #575's two-minute re-offer happened.
    """
    from scripts.automod import backlog as B, state as S
    events = S.read_events(limit=500)
    if _vault_commits_since(events, item_id, since_ts, session_id=session_id):
        return True
    recent = [e for e in events if float(e.get("ts") or 0) >= since_ts]
    return B.held_by_head_landing(recent, item_id, session_id=session_id) is not None


# Continuation defaults; each is `workers.sources.autocode.<key>`.
CONTINUE_MAX_ITEMS = 3            # items one session may carry, the first included
CONTINUE_MAX_HISTORY_TOKENS = 60_000
CONTINUE_WITHIN_S = 1800


async def _warm_session(slot: str | None) -> dict | None:
    """The session the next item on this slot should continue in, or None.

    Every round started cold: a fresh session, the ~55k-token prompt, and
    64 tool calls (median, week to 2026-09-25) before its first gate —
    much of it re-learning the same tree, test commands and gate protocol the
    previous round on the slot had just used. The hand sweeps of 2026-09-24
    cleared 60 items in one session because item 40 knew what item 1 had
    learned. A finished round's session rebuilds to 20–55k tokens (tool
    results are stored as 2 KB pointers; measured on the live store), so the
    next item can start there instead: one round per item and one turn per
    pool job, as before — only the session is shared.

    Continue only when every one of these holds, else start cold:
      * `continue_session` is on and the slot has a latest turn row, which is
        a `finished` row marked `continuable` (ended on `stop` with its item
        decided) — a `started` with no end, an `infra_failed`, a timeout or a
        stall all start cold;
      * it finished within `continue_within_s`, the session has carried fewer
        than `continue_max_items` items, nothing is running in it, and its
        rebuilt history is under `continue_max_history_tokens`.
    """
    cfg = _source_cfg(NAME)
    if not slot or not bool(cfg.get("continue_session", True)):
        return None
    try:
        max_items = int(cfg.get("continue_max_items", CONTINUE_MAX_ITEMS))
        max_hist = int(cfg.get("continue_max_history_tokens", CONTINUE_MAX_HISTORY_TOKENS))
        within = float(cfg.get("continue_within_s", CONTINUE_WITHIN_S))
    except (TypeError, ValueError):
        return None
    from scripts.automod import state as S
    rows = [e for e in await asyncio.to_thread(S.read_events, limit=400)
            if e.get("event") == "backlog_implement" and e.get("slot") == slot
            and e.get("phase") in ("started", "finished", "infra_failed")]
    if not rows:
        return None
    last = rows[-1]
    sid = str(last.get("session_id") or "")
    if last.get("phase") != "finished" or not last.get("continuable") or not sid:
        return None
    chain = int(last.get("chain") or 1)
    if chain >= max_items or time.time() - float(last.get("ts") or 0) > within:
        return None
    try:
        from app.paths import SESSIONS_DIR
        from app.sessions_io import active_sessions_snapshot
        if sid in {s.get("session_id") for s in active_sessions_snapshot()}:
            return None
        path = SESSIONS_DIR / f"{sid}.json"
        if not path.exists():
            return None
        from app.compaction import load_and_compact_session
        rebuilt = await load_and_compact_session(path, model="primary")
    except Exception as exc:  # noqa: BLE001 — a cold start is always safe
        logger.warning("autocode continuation: could not read %s: %s", sid, exc)
        return None
    tokens = int(rebuilt.get("tokens_after") or 0)
    if not rebuilt.get("history") or tokens > max_hist:
        return None
    return {"session_id": sid, "chain": chain + 1, "history_tokens": tokens,
            "prev_item": last.get("item_id"), "prev_round": last.get("round_id")}


def _continuation_block(warm: dict, item_id: int) -> str:
    """What a continued session is told before the next item's prompt."""
    prev_round = warm.get("prev_round")
    prev = (f"round {prev_round} for #{warm.get('prev_item')}" if prev_round
            else f"#{warm.get('prev_item')}")
    return (
        f"<next_item continuing_session=\"true\" item=\"{item_id}\">\n"
        f"Your previous item in this session, {prev}, is finished: whatever it "
        f"started landing is the loop's now. Do not touch that round, its worktree "
        f"or its branch, and call no automod tool on it again. This is a NEW item "
        f"with its own round. What you learned above about this codebase, its "
        f"tests and the gate still holds and saves you the rediscovery; nothing "
        f"you concluded about #{warm.get('prev_item')} is evidence about "
        f"#{item_id}. Read the item below as if fresh, open its round with "
        f"automod_start, and follow every rule below exactly as a first round would.\n"
        f"</next_item>\n\n")


async def _reap_at_turn_end(session_id: str | None) -> None:
    """The reaper, the moment an implement turn ends, off the event loop.

    With no observer the round a turn left open cannot be rescued, and every
    minute it stays open is a minute `_loop_is_free` refuses the next item.
    With one, the grace inside `reap_abandoned_rounds` still holds it and
    this call finds nothing. A failure costs the early close, never the run:
    housekeeping's pass is the backstop.
    """
    try:
        for r in await asyncio.to_thread(reap_abandoned_rounds, finished_session=session_id):
            logger.info("%s round %s at turn end: %s", r.get("verb", "reaped"),
                        r["round_id"], r["reason"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("reap at turn end failed: %s", exc)


def _reoffer_for(item_id: int) -> str:
    """The re-offer banner for an item, from the ledger as it stands NOW.

    Call it before this attempt's `started` row is written (see `execute`).
    """
    from scripts.automod import backlog as B, state as S
    return _reoffer_block(
        B.reoffer_reason(S.LEDGER_PATH, item_id),
        prior=B.prior_spawned(S.LEDGER_PATH, item_id),
        findings_appended=sum(r["findings_appended"]
                              for r in B.prior_rounds(S.LEDGER_PATH, item_id)),
        clause_verdicts=_last_review_clauses(item_id))


def _strategy_block(candidate, triage) -> str:
    """Lessons from the review rung's refusals on similar items (#1489), or "".

    `workers.sources.autocode.reasoning_bank: on` (code default `off`; `ab` is
    the live A/B, `_strategy_for`). The offline replay
    (eval/measurements/reasoningbank-2026-09-25.md) could only ask whether the
    injected lessons would have named a later refusal's cause; whether a round
    told them lands more often is what the A/B measures.
    `reasoning_bank_mode`: `prior` (default — the most frequent refusal causes,
    which named a refusal's cause more often offline) or `similar` (item
    similarity, which did no better than random). Never the item's own rounds —
    the re-offer banner above already carries those.
    A failure costs the block, never the round.
    """
    cfg = _source_cfg(NAME)
    from scripts.automod import reasoning_bank as RB
    if RB.setting(cfg.get("reasoning_bank", False)) != "on":
        return ""
    return _bank_block(candidate, triage, cfg,
                       mode=str(cfg.get("reasoning_bank_mode", "prior")))


def _bank_block(candidate, triage, cfg: dict, *, mode: str,
                max_chars: int | None = None) -> str:
    """The rendered block for one mode; "" on any failure."""
    try:
        from scripts.automod import backlog as B, reasoning_bank as RB, state as S
        bank = RB.refresh_if_stale(
            S.LEDGER_PATH,
            max_age_days=float(cfg.get("reasoning_bank_max_age_days",
                                       RB.DEFAULT_MAX_AGE_DAYS)))
        k = int(cfg.get("reasoning_bank_k", RB.DEFAULT_K))
        if mode == "similar":
            query = RB.item_query(candidate.name, B.acceptance_clauses_of(triage),
                                  getattr(candidate, "body", "") or "")
            items = RB.retrieve(bank, query, k=k, exclude_item=int(candidate.id))
        else:
            items = RB.prior_items(bank, k=k, exclude_item=int(candidate.id))
        if max_chars is not None:
            return RB.fit_block(items, max_chars)
        return RB.render_block(items)
    except Exception as exc:  # noqa: BLE001 — advice is not the round
        logger.warning("#%s: reasoning bank unavailable: %s", candidate.id, exc)
        return ""


def _strategy_for(candidate, triage, warm: dict | None = None) -> tuple[str, dict]:
    """(block, fields for the `started` row) under `reasoning_bank`: off | on | ab.

    `off` and `on` are exactly `_strategy_block`, with no fields. `ab` is the
    live A/B (#1489): `RB.assign_arm` picks `control` (no block) or
    `common_causes` (the `prior` block, capped at `RB.AB_MAX_BLOCK_CHARS`,
    ~530 tokens) per item-round — a warm continuation inherits its session's
    arm — and the arm rides on the `started` row, from which `round.start`
    copies it onto `round_start`. The block goes into the `{reoffer}` slot of
    the turn's USER message, never the system prompt or a tool description,
    so the cached prefix is the same in both arms. An assignment that fails
    records no arm (the report never sees the round) and injects nothing.
    """
    cfg = _source_cfg(NAME)
    from scripts.automod import reasoning_bank as RB
    if RB.setting(cfg.get("reasoning_bank", False)) != "ab":
        return _strategy_block(candidate, triage), {}
    try:
        from scripts.automod import state as S
        a = RB.assign_arm(RB.implement_rows(
                              RB._read_ledger(S.LEDGER_PATH, contains='"backlog_implement"')),
                          int(candidate.id),
                          continues_session=(warm or {}).get("session_id"))
    except Exception as exc:  # noqa: BLE001 — the round runs unarmed
        logger.warning("#%s: reasoning-bank arm not assigned: %s", candidate.id, exc)
        return "", {}
    fields = {"reasoning_bank_arm": a["arm"], "reasoning_bank_arm_key": a["key"],
              "reasoning_bank_cluster": a["cluster"], "reasoning_bank_arm_how": a["how"]}
    if a["arm"] != "common_causes":
        return "", fields
    block = _bank_block(candidate, triage, cfg, mode="prior",
                        max_chars=RB.AB_MAX_BLOCK_CHARS)
    fields["reasoning_bank_block_chars"] = len(block)
    return block, fields


def _build_prompt(candidate, triage, budget: int, reoffer: str,
                  warm: dict | None) -> tuple[str, int]:
    """(prompt, id_floor). Reads the ledger and the board: run in a thread."""
    from scripts.automod import backlog as B
    prompt = PROMPT.format(
        item_id=candidate.id, status=candidate.status, priority=candidate.priority,
        # 12k, not 30k. The template is ~10k chars and the item body is the
        # other half of what a round reads before it starts — and an umbrella
        # brought 30k of body plus 24k of members, ~13k tokens of a 262k
        # window spent before the first tool call. Three rounds died at the
        # wall on 2026-09-11. A body longer than this is a sign the item
        # needs splitting, which the triage pass does.
        name=candidate.name, body=B.body_view(candidate.body, 12_000),
        # The budget the model actually has, so the pacing block is about
        # this turn rather than about a number nobody passed in.
        max_turns=budget,
        # And the gate it is actually going to wait for, off the ledger.
        **_pacing_marks(),
        late_refusal=_late_refusal_rule(),
        triaged_ago=_age_phrase(triage.get("ts")),
        surface=triage.get("surface") or "code",
        check=triage.get("check") or "(none recorded)",
        evidence=(triage.get("evidence") or "(none recorded)")[:2000],
        acceptance=triage.get("acceptance") or "",
        clauses=("\n".join(f"    {i}. {c}" for i, c in enumerate(
            B.acceptance_clauses_of(triage), 1)) or "    (the contract above is one clause)") + B._IC.contract_note(candidate),
        human_clauses=_human_clauses_block(
            B.human_clauses_for_item(getattr(candidate, "path", None), triage)),
        surface_rules=_surface_rules(triage.get("surface") or "code", candidate.id),
        spawn_cap=SPAWN_CAP,
        members=_members_block(candidate),
        # A re-offer is not a fresh start. The previous round's branch may
        # still hold the work, or a landing may have been reverted, and a
        # round told nothing re-derives it — or redoes it. Nor re-files it:
        # the ids earlier rounds filed ride along. Built by `execute` before
        # this attempt's `started` row, which would otherwise erase it.
        reoffer=reoffer,
    )
    if warm:
        prompt = _continuation_block(warm, candidate.id) + prompt
    # Taken BEFORE the turn: an id the turn claims that is at or below this
    # already existed, so it is a merge (or a citation), not a spawn.
    id_floor = B.max_item_id()
    return prompt, id_floor


#: `{item_id: the thread writing that turn's terminal row}`. A cancel that lands
#: while one runs waits for it (`execute`) before deciding a row is owed.
_TERMINAL_WRITES: dict[int, asyncio.Future] = {}
#: How long that wait may take before the cancel path writes its own row.
TERMINAL_WRITE_WAIT_SECONDS = 60.0


async def _terminal_write(item_id: int, fn, *args, **kwargs):
    """Run a turn's terminal-row writer in a thread, registered and shielded: a
    cancel cannot orphan it, and the cancel path can wait for it."""
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    _TERMINAL_WRITES[item_id] = fut
    return await asyncio.shield(fut)


def _claim_ts(item, started: float) -> float:
    """When the pool's clock on this run began: the queue claim, else `started`."""
    began = started
    claimed = getattr(item, "claimed_at", None)
    if claimed:
        try:
            from datetime import datetime
            began = min(began, datetime.fromisoformat(str(claimed)).timestamp())
        except (TypeError, ValueError):
            pass
    return began


def _turn_seconds_left(item, started: float) -> float:
    """The turn's own clock: the pool's cap less the margin (`turn_timeout_for`),
    less what this run has spent since its claim — the red-tree probe, the
    warm-up and the board walks all run on the pool's clock, before the turn's."""
    from workers.sources import _common as C
    return max(60.0, C.turn_timeout_for(NAME) - max(0.0, time.time() - _claim_ts(item, started)))


def _pool_cap_seconds() -> float:
    """The pool's `max_duration_seconds` for this source, as `turn_timeout_for` reads it."""
    from workers.sources import _common as C
    return C.turn_timeout_for(NAME) + C.POOL_TIMEOUT_MARGIN_SECONDS


#: How close to the pool's cap a cancel must come to be read as its timeout.
POOL_CAP_SLACK_SECONDS = 30.0


def _cancel_is_a_stop(item, started: float) -> bool:
    """Whether a cancel of `execute` is the pool stopping (a UI stop, a backend
    shutdown) rather than its `max_duration_seconds` running out: the pool says
    it is no longer running, or the cancel came well before the cap."""
    try:
        from workers.pool import get_pool
        pool = get_pool()
        if pool is not None and not getattr(pool, "_running", True):
            return True
    except Exception:  # noqa: BLE001 — fall back to the clock
        pass
    return time.time() - _claim_ts(item, started) < _pool_cap_seconds() - POOL_CAP_SLACK_SECONDS


def _record_cancelled(candidate, triage, started: float, *, stopping: bool,
                      session_id: str | None = None,
                      cancel_accepted: bool | None = None) -> None:
    """The terminal row for an `execute` the pool cancelled, unless the turn
    already wrote one (a cancel that arrives during the post-turn bookkeeping).

    The pool's timeout is the turn running out of clock: `finished`, as a
    `TurnTimeout`. A stop or a shutdown is not the item's doing: `infra_failed`,
    stamped with this backend's boot, the row `settle_orphaned_turns` would have
    written after the restart — one charge to the outage budget, not an attempt.
    Reads the ledger: run in a thread."""
    from scripts.automod import state as S
    events = S.read_events(limit=200)
    for e in events:
        if (e.get("event") == "backlog_implement" and e.get("item_id") == candidate.id
                and e.get("phase") in ("finished", "infra_failed", "skipped")
                and float(e.get("ts") or 0) >= started):
            return
    if stopping:
        S.append_event({**infra_failed_row(
            candidate.id, session_id=session_id,
            round_id=_round_opened_since(events, started, item_id=candidate.id,
                                         session_id=session_id),
            num_turns=None, stop_reason="pool_stopped",
            errors=["the worker pool stopped (a pool stop or a backend shutdown) "
                    "under the turn; no terminal row was written"],
            boot=_backend_boot_ts()), "cancel_accepted": cancel_accepted})
        return
    _record_timeout(candidate, triage, started,
                    "execute cancelled by the pool's timeout", cancelled=True,
                    session_id=session_id, cancel_accepted=cancel_accepted)


def _record_timeout(candidate, triage, started: float, reason: str, *,
                    cancelled: bool = False, session_id: str | None = None,
                    cancel_accepted: bool | None = None) -> None:
    """The `finished` row for a turn that ran out of clock — its own, or the
    pool's (`cancelled`: `execute` itself was cancelled). Reads the ledger: run
    in a thread."""
    from scripts.automod import state as S
    timeout_events = S.read_events(limit=200)
    S.append_event({"event": "backlog_implement", "item_id": candidate.id,
                    "phase": "finished", "reason": reason,
                    **({"cancelled": True} if cancelled else {}),
                    # The session rides on the row (from `TurnTimeout`, or the
                    # pool's `CancelledError`), so the reaper reads it as busy
                    # while the backend still runs the turn, and a refused
                    # cancel holds the round a while longer (`_reap_abandoned_rounds`).
                    **({"session_id": session_id} if session_id else {}),
                    **({"cancel_accepted": cancel_accepted}
                       if cancel_accepted is not None else {}),
                    "round_id": _round_opened_since(timeout_events, started,
                                                    item_id=candidate.id,
                                                    session_id=session_id),
                    "vault_commits": _vault_commits_since(
                        timeout_events, candidate.id, started, session_id=session_id),
                    "surface": triage.get("surface") or "code",
                    "stop_reason": "turn_timeout"})


def _record_run(candidate, triage, run: dict, started: float, *, warm: dict | None,
                slot: str | None, want_outcome: bool, id_floor: int,
                body_before: str) -> tuple[dict | None, str | None, str | None]:
    """Everything a finished turn writes: the ledger rows, the item verdict, the
    notes. Whole-ledger reads and board walks — run in a thread.

    `(early result, round_id, outcome)`: an early result is the whole answer
    (the turn never completed); otherwise `outcome` is the log phrase."""
    from scripts.automod import backlog as B, state as S
    events = S.read_events(limit=200)
    round_id = _round_opened_since(events, started, item_id=candidate.id,
                                   session_id=run.get("session_id"))

    # A turn that never reported completion is not an attempt. The stream
    # closes without a `done` frame when the backend is down or the connection
    # drops, leaving `stop_reason=None` — and #392 was recorded as its item's
    # one attempt ONE SECOND after starting, on a session holding a single user
    # message, while the guardian was alerting that supervisord was
    # unreachable. Recorded under its own phase so `implement_outcomes` can
    # tell it from a round that ran and failed, and so `reap_abandoned_rounds`
    # (which looks for `finished`) is not handed a round that was never opened.
    if run.get("stop_reason") is None:
        # Names the outage this row is a product of, so N claims against an
        # engine that never came up are ONE charge on the item rather than N
        # attempts. This is the row the 2026-09-23 19:35 restart wrote three of
        # in 65 seconds, and the reason `implement_outcomes` can now collapse
        # them: the backend never restarted between the claims, so all three
        # carry the same stamp. Built through `infra_failed_row`, the same
        # producer `settle_orphaned_turns` uses, so the two spellings of a boot
        # cannot drift apart by editing one of them.
        S.append_event(infra_failed_row(
            candidate.id, session_id=run["session_id"], round_id=round_id,
            num_turns=run.get("num_turns"), errors=run.get("errors") or [],
            boot=_backend_boot_ts()))
        logger.warning("backlog #%s: turn never completed (session %s); not an attempt",
                       candidate.id, run["session_id"])
        return ({"status": "failed", "item_id": candidate.id,
                 "summary": f"#{candidate.id}: turn never completed — not counted as an attempt"},
                None, None)
    turn_session = str(run.get("session_id") or "")
    vault_commits = _vault_commits_since(events, candidate.id, started,
                                         session_id=turn_session)
    outcome = (B.parse_outcome(run.get("structured"), self_id=candidate.id)
               if want_outcome else None)
    outcome_error = str(run.get("structured_error") or "")
    # `unnecessary` / `rejected` close the item below, now, with no landing to
    # wait for — so they are checked against the one thing this process can
    # see for itself: whether the round went to land. Both `rejected` outcomes
    # the loop had recorded by 2026-09-18 came from turns whose last tool call
    # was `automod_land`.
    # A vault landing is a landing: #982's turn committed to the vault, the
    # vault review graded it 4 of 4 met, and with no round to look at this
    # read as "nothing landed".
    # `round_seen` is the round's own landing evidence — marker, `current.json`,
    # or a `promoted` / `item_landed` / `land_failed` / `land_rescued` row.
    # `seen` adds this turn's vault commits, which is the right evidence for
    # "did this turn land anything at all" (#982's vault-only turn graded 4 of 4
    # with no round to look at) and the wrong evidence for "did the round reach
    # `automod_land`": #415's mixed round committed to the vault, never to `main`,
    # and reported `landed: true` from exactly that half.
    round_seen = _landing_seen(round_id, events)
    # #4583: a vault land still running (its review passed, its probe queued behind a
    # gate's tests lock) has written no `vault_land` row yet. Its live marker is this
    # turn's landing evidence the way a code round's `land.running` is — #4599 was moved
    # to `draft` eleven minutes before its row arrived. Vault surface only: on code or
    # mixed a vault commit is the half #415 reported as a whole landing.
    vault_in_flight = _vault_land_in_flight(candidate.id, turn_session)
    seen = round_seen or bool(vault_commits) or vault_in_flight
    # A landing is OWED when the round walked its gate ladder and never reached
    # the land step: the gate means a diff it meant to ship, and the only exit
    # from a gate without a landing is a turn whose budget cut before
    # `automod_land`. `unnecessary` is the only verdict that can spend that fact
    # — a `rejected` change is meant to have no landing, and refusing it would
    # cost Alan's negative-result rule (2026-09-16) (#3756).
    landing_owed = ""
    if (round_id and not round_seen and outcome
            and outcome.get("acceptance") == "unnecessary"
            and _gate_reached(round_id, events)):
        landing_owed = round_id
    outcome, verdict_refused = B.settle_item_verdict(outcome, landing_seen=seen,
                                                     landing_owed=landing_owed)
    if verdict_refused:
        logger.warning("backlog #%s: item verdict not taken — %s (round %s)",
                       candidate.id, verdict_refused, round_id)
    if landing_owed and verdict_refused and outcome:
        # Onto the item, where whoever reads it next will: the refusal reason
        # lands on the `finished` ledger row, which nothing but an investigation
        # opens. #3729's missing landing was already in its close reason and
        # still took a nightly knowledge pass to find.
        try:
            B.note_item(candidate.id,
                        f"round {landing_owed} reached its gate and never called the land step: "
                        f"no landing row and no landing in flight, so a landing is still owed. "
                        f"The turn's `{outcome.get('item_verdict_refused')}` verdict was not "
                        f"taken and the item stays open for a re-offer.")
        except Exception as exc:  # noqa: BLE001 — a note is not the round
            logger.warning("#%s: could not record the owed landing: %s", candidate.id, exc)
    # The other half of the same cross-check, on the field `settle_item_verdict`
    # does not read: `landed` itself. A round that never reached `automod_land`
    # reports `landed: true` and the row used to store it verbatim — #415's spent
    # its item's one attempt that way, half-landed through the vault route with
    # the code commit never on `main`. Hence the surface: on `code`/`mixed` only a
    # `promoted` / `item_landed` row counts, because that is the half the round's
    # own diff still needs a landing for.
    landing_surface = str(triage.get("surface") or "code")
    landing_events = events
    if outcome and outcome.get("landed") and not round_seen:
        # An item's own landing row can be hundreds of rows older than the turn
        # reconciling it — #4085, re-attempted after an earlier attempt of itself
        # had already landed the deliverable. Only this call widens its reach; the
        # five other readers of `events` above short-circuit on `round_id` or
        # filter on `ts >= started`, so `round_id` / `vault_commits` stay this
        # turn's own.
        landing_events = _item_scoped_landing_events(
            events, round_id=round_id, item_id=candidate.id, surface=landing_surface,
            session_id=turn_session)
    outcome, landing_mismatch = B.reconcile_outcome_landing(
        outcome, round_id=round_id, item_id=candidate.id, events=landing_events,
        landing_seen=round_seen or (vault_in_flight and landing_surface.strip().lower()
                                    == "vault"),
        surface=landing_surface, session_id=turn_session)
    if landing_mismatch:
        logger.warning("backlog #%s: %s", candidate.id, landing_mismatch)
    # A path the round needed and the loop may never write. Recorded on the
    # item as a `path` entry on its `owed` list, which the owed-check job
    # settles — `record_human_paths` neither tags the item nor holds it open.
    # Reported rather than hidden, which is what `git add -f` was.
    if outcome and outcome.get("human_paths"):
        try:
            recorded = B.record_human_paths(candidate.id, outcome["human_paths"],
                                            round_id=round_id)
            if recorded:
                S.append_event({"event": "human_paths", "item_id": candidate.id,
                                "round_id": round_id, "paths": recorded})
        except Exception as exc:  # noqa: BLE001 — a note is not the round
            logger.warning("#%s: could not record human_paths: %s",
                           candidate.id, exc)
    if outcome and outcome["acceptance"] in B.ITEM_VERDICT_OUTCOMES:
        # A verdict on the item with no landing to wait for. `unnecessary`:
        # the premise no longer holds, or the acceptance is already true.
        # `rejected`: the round built or measured it and the evidence says it
        # does not improve things — Alan's rule (2026-09-16) that every item
        # is a proposal and a negative result is a clean close, not a spent
        # attempt. Closed here rather than by the settle sweep, which only
        # sees landings.
        verdict = outcome["acceptance"]
        if getattr(candidate, "members", None):
            # A wrong verdict on six findings is the one claim the loop
            # should not make alone: the umbrella closes, the members stay
            # folded and a human decides (unfold_umbrella releases them).
            B.note_item(candidate.id,
                        f"closed as {verdict} with members {candidate.members} still folded; "
                        f"a human decides whether to release them (unfold_umbrella)")
            B.tag_item(candidate.id, add=(B.NEEDS_HUMAN_TAG,))
        why = ("the round found the work unnecessary" if verdict == "unnecessary"
               else "the round tried it and rejected it on the evidence")
        if verdict == "rejected":
            # Findable on the board: a rejected proposal is a result worth
            # reading, and the tag is how a later triage of the same idea
            # sees that it was already tried. Tagged BEFORE the close:
            # `tag_item` reaches items through `open_items`, and a done item
            # is not open.
            B.tag_item(candidate.id, add=(B.REJECTED_TAG,))
        B.set_status(candidate.id, "done",
                     why + (f": {outcome['summary']}" if outcome.get("summary") else ""))
        S.append_event({"event": "item_closed", "item_id": candidate.id, "by": "autocode",
                        "acceptance": verdict, "reason": outcome.get("summary", "")[:300]})
    # The review rung's word, onto the item. A refusal is on the gate event,
    # which outlives the round dir; what goes on the item is the part a
    # human reads — the grader's findings, the branch, and when the grader
    # judged the premise itself unsound, a tag that makes it findable in a
    # 380-deep draft pile.
    review = _review_note(events, round_id)
    if review is not None:
        if review.get("review_premise_unsound"):
            B.note_item(candidate.id,
                        f"automod review judged the premise unsound (round {round_id}): "
                        f"{str(review.get('review_summary') or review.get('detail') or '')[:600]}")
            B.tag_item(candidate.id, add=("review-premise",))
        else:
            B.note_item(candidate.id,
                        f"automod review sent round {round_id} back: "
                        f"{str(review.get('review_findings') or review.get('detail') or '')[:800]} "
                        f"— work is on branch `automod/{round_id}`")
    claimed = B.parse_spawned_line(run.get("text") or "")
    spawned, merged = B.split_claimed(claimed, id_floor=id_floor, self_id=candidate.id)
    # Findings are counted off the item file, not the report.
    after = B.load_item(candidate.path)
    findings_appended = B.count_findings(body_before, after.body if after else body_before)
    # Recorded, not enforced — the items are on disk before this line runs.
    # Worth a warning of its own when the round landed nothing: that is the
    # shape that converts one problem into six and solves none.
    over_cap = max(0, len(spawned) - SPAWN_CAP)
    if over_cap:
        logger.warning("backlog #%s filed %d item(s) over the cap of %d%s",
                       candidate.id, over_cap, SPAWN_CAP,
                       " while landing nothing" if not (round_id or vault_commits) else "")
    # Whether the next item on this slot may continue in this session
    # (`_warm_session`): only a turn that ended on its own and left its item
    # decided — a landing in hand, a vault commit, or an item verdict. A turn
    # that died, stalled with a round open, or aborted starts the next one cold.
    continuable = bool(run.get("stop_reason") == "stop" and (
        seen or (outcome and outcome.get("acceptance") in B.ITEM_VERDICT_OUTCOMES)))
    S.append_event({"event": "backlog_implement", "item_id": candidate.id,
                    "phase": "finished", "session_id": run["session_id"],
                    "slot": slot, "chain": (warm or {}).get("chain", 1),
                    "continuable": continuable,
                    "spawn_cap": SPAWN_CAP, "spawned_over_cap": over_cap,
                    "round_id": round_id, "vault_commits": vault_commits,
                    "surface": triage.get("surface") or "code",
                    "stop_reason": run.get("stop_reason"),
                    "num_turns": run.get("num_turns"),
                    "spawned": spawned, "merged": merged, "id_floor": id_floor,
                    "findings_appended": findings_appended,
                    "spawned_unverified": [i for i in claimed if i not in spawned
                                           and i not in merged and i != candidate.id],
                    # The finalizer's verdict on the acceptance check, and why
                    # there is none when there is none — a finalizer that
                    # quietly stopped working must not look like one working.
                    "outcome": outcome, "outcome_error": outcome_error,
                    # Why an `unnecessary`/`rejected` was not taken, when one
                    # was not (`backlog.settle_item_verdict`). Empty otherwise.
                    "outcome_refused": verdict_refused,
                    # Why a self-reported `landed: true` was demoted to not
                    # landed (`backlog.reconcile_outcome_landing`): the row's
                    # `outcome.landed` is False and this names the round that has
                    # no landing row. Empty when the claim stood.
                    "outcome_landing_mismatch": landing_mismatch,
                    "finalizer_tokens": run.get("finalizer_tokens"),
                    "response_tail": (run.get("text") or "")[-1500:]})
    outcome = (f"round {round_id}" if round_id else
               f"vault commit {vault_commits[-1][:8]}" if vault_commits else "no round opened")
    logger.info("backlog #%s: %s (session %s, %s)", candidate.id, outcome,
                run["session_id"], run.get("stop_reason"))
    return None, round_id, outcome


async def _run_and_record(item, candidate, triage, budget, started,
                          reoffer: str = "", *, warm: dict | None = None,
                          slot: str | None = None) -> dict[str, Any]:
    from scripts.automod import backlog as B, state as S
    from workers.sources._common import DrainActive, TurnTimeout, run_prompt_in_session
    logger.info("implementing backlog #%s (budget %d): %s",
                candidate.id, budget, candidate.name[:70])

    # Off the event loop: the pacing marks and the members block read the
    # ledger and the board.
    prompt, id_floor = await asyncio.to_thread(_build_prompt, candidate, triage,
                                               budget, reoffer, warm)
    want_outcome = bool((item.payload or {}).get("structured_outcome", True))
    body_before = candidate.body
    try:
        run = await run_prompt_in_session(
            prompt, title=f"autocode #{candidate.id}: {candidate.name[:48]}",
            source=NAME, max_turns=budget, priority=1,
            session_id=(warm or {}).get("session_id"),
            timeout_seconds=_turn_seconds_left(item, started),
            final_schema=B.IMPLEMENT_OUTCOME_SCHEMA if want_outcome else None,
            final_schema_prompt=(
                "Restate the result of this round as a single JSON object matching "
                "the schema: whether the change landed, and for EACH acceptance clause "
                "in order whether it is now met, not_met, or deferred (with the ids it "
                "waits on) and the test node id or file:line that shows it. Same filed "
                "ids as your SPAWNED line. This is a transcription of what you already "
                "reported, not a re-decision — `met` on every clause closes the item "
                "once the promotion settles, and a deferral that names no id is "
                "recorded as not_met, so say what is true. `landed` is true if you "
                "called automod_land on a passed gate: the ledger records the promotion, "
                "you were told to end the turn rather than watch it, and that is no "
                "reason for `landed: false`, `not_met` or `rejected`. Judge each clause "
                "on the change itself. `unnecessary` and `rejected` close the item with "
                "no landing, so neither fits a round you landed with every clause met. "
                "One thing can still be owed at this moment and cannot be settled by the "
                "verdict: if the item you closed was filed by a knowledge note, and a "
                "dated measurement artifact exists for it, that note may owe a "
                "`Measured in Lloyd` section. The trigger for one, and every rule about "
                "writing it, live in the vault's `knowledge/KNOWLEDGE_SCHEMA.md` — the "
                "only place they are written."
            ))
    except DrainActive as exc:
        S.append_event({"event": "backlog_implement", "item_id": candidate.id,
                        "phase": "skipped", "reason": f"landing in progress: {exc}"})
        return {"status": "skipped", "summary": f"landing in progress: {exc}"}
    except TurnTimeout as exc:
        # `finished` rather than a bare failure, so `reap_abandoned_rounds`
        # can still find and close a round this turn opened. In-band, so the
        # queue does not retry: the `started` event above already means one
        # attempt per item, and a retry would only re-discover that.
        # `vault_commits` and `surface` as on the normal path: a vault item
        # that landed a passing fix and then hit the wall clock is otherwise
        # invisible to `settled_landings` — #575's churn by another exit.
        sid = getattr(exc, "session_id", None)
        await _terminal_write(candidate.id, _record_timeout, candidate, triage, started,
                              str(exc), session_id=sid,
                              cancel_accepted=getattr(exc, "cancelled", None))
        logger.warning("backlog #%s: %s", candidate.id, exc)
        # As on the `infra_failed` branch: a cancel the backend did not accept
        # says the turn may still be running — a Bash child still writing in
        # the worktree — so the round waits for a later pass, which reads the
        # row's session as busy until the turn really ends.
        if getattr(exc, "cancelled", None) is not False:
            await _reap_at_turn_end(sid)
        return {"status": "failed", "item_id": candidate.id,
                "summary": f"#{candidate.id}: {exc}"}

    early, round_id, outcome = await _terminal_write(
        candidate.id, _record_run, candidate, triage, run, started, warm=warm, slot=slot,
        want_outcome=want_outcome, id_floor=id_floor, body_before=body_before)
    if early is not None:
        return early
    # After `finished` too: `implement_outcomes` judges an item by its latest
    # row, and before that row is written the latest is `started`, whose
    # detail is empty — so this escalation, placed above it, never fired
    # (zero `review_escalated` rows on the ledger ever).
    try:
        await asyncio.to_thread(_escalate_review_disagreement, candidate, round_id)
    except Exception as exc:  # noqa: BLE001 — bookkeeping never fails a round
        logger.warning("#%s: review escalation failed: %s", candidate.id, exc)
    # After `finished`, which is the row the reaper reads. Not on the
    # `infra_failed` branch above: a stream that dropped says nothing about
    # whether the backend is still running the turn, so that round waits for
    # housekeeping's pass.
    await _reap_at_turn_end(run["session_id"])
    # #3992 clause 5: a round is the product of a round, so that is the reference when
    # one was opened — the same token `meta.round_id` carries. A turn that opened no
    # round still settled an item (its `outcome` verdict is what closes the item and
    # what `implement_outcomes` judges it by), so the reference is the item. The
    # `outcome` string above is prose for a log line; this is the queryable one.
    return {"status": "success", "item_id": candidate.id, "round_id": round_id,
            "artifact_path": (round_artifact(round_id) if round_id
                              else backlog_artifact(candidate.id)),
            "session_id": run["session_id"], "stop_reason": run.get("stop_reason"),
            "summary": f"#{candidate.id}: {outcome}"}


def _vault_land_in_flight(item_id: int | None, session_id: str | None) -> bool:
    """Whether a vault land for this item — or, for an item-less land, this turn's
    session — is still running in lloyd-mcp (#4583). Fail-closed to False: an
    unreadable marker is not evidence of a landing."""
    try:
        from scripts.automod import state as S
        if item_id is not None and S.vault_land_in_progress(item_id=item_id):
            return True
        return bool(session_id) and S.vault_land_in_progress(session_id=session_id) is not None
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# The resume arm: a gate refused after its author's turn ended goes back to the
# author's session, not to a new round (2026-12-24).
# ---------------------------------------------------------------------------

#: How many times the reaper resumes one round's author session with a refusal
#: the author never saw. `workers.sources.autocode.resume_max_per_round`.
RESUME_CAP = 2
#: A resume continues a round that already holds a depth slot, so it is claimed
#: ahead of a new round's row (the queue runs `priority ASC`).
RESUME_PRIORITY_LEAD = 5
#: How long a `round_resumed` row with no terminal row protects its round when
#: the queue cannot be read: the pool's cap plus this.
RESUME_STALE_MARGIN_S = 600.0

RESUME_PROMPT = """\
<round_resumed round="{round_id}" item="{item_id}">
Your previous turn on backlog item #{item_id} ended while the gate for round \
`{round_id}` was still running. That gate has now finished and REFUSED the \
change at the `{rung}` rung, at commit {head8}. The round is still open — its \
worktree is `{worktree}` and nothing was discarded. This turn continues that \
round: do NOT call `automod_start`, and the contract and rules above still hold.

What the gate said:

{report}

Fix what it names in the worktree, commit, call `automod_gate("{round_id}")`, \
and on a pass `automod_land("{round_id}")` at once. If it cannot be fixed with \
one small, well-tested change, `automod_abort` with the reason (branch kept). \
{review_note}You have a {turn_minutes}-minute wall clock; a full gate takes \
about {gate_minutes} minutes now. If your clock runs short with a gate running, \
end the turn: the loop lands a pass{again}.
</round_resumed>
"""


def _resume_key(rid: str) -> str:
    return f"{DEDUP_KEY}:resume:{rid}"


def _resume_queue():
    """The work queue, from the backend's singleton or the configured path."""
    from workers.queue import configured_db_path, get_queue
    try:
        return get_queue()
    except Exception:  # noqa: BLE001 — not the backend: no singleton yet
        return get_queue(configured_db_path())


def _resume_cap(cfg: dict | None = None) -> int:
    cfg = _source_cfg(NAME) if cfg is None else cfg
    try:
        return max(0, int(cfg.get("resume_max_per_round", RESUME_CAP)))
    except (TypeError, ValueError):
        return RESUME_CAP


def _resumes_run(rid: str, events: list[dict]) -> int:
    """Resume turns that actually ran for this round: a resume that never
    reached its turn (a drain refused it, the round had moved on) spends none."""
    return sum(1 for ev in events if ev.get("event") == "round_resume_finished"
               and ev.get("round_id") == rid and ev.get("ran"))


def _resume_in_flight(rid: str, events: list[dict], now: float | None = None) -> bool:
    """Whether a resume of this round is queued or running: the reaper parks the
    round meanwhile, as it does for a running gate or landing.

    The queue row is the authority (`_resume_key`); a row that is gone with no
    terminal row means the resume died and the round is the reaper's again. An
    unreadable queue protects the round for the pool's cap plus a margin."""
    starts = [ev for ev in events if ev.get("event") == "round_resumed"
              and ev.get("round_id") == rid]
    if not starts:
        return False
    since = float(starts[-1].get("ts") or 0)
    if any(ev.get("event") == "round_resume_finished" and ev.get("round_id") == rid
           and float(ev.get("ts") or 0) >= since for ev in events):
        return False
    try:
        return bool(_resume_queue().has_live(_resume_key(rid)))
    except Exception:  # noqa: BLE001 — unsure is in flight, for a bounded while
        at = time.time() if now is None else float(now)
        return at - since < _pool_cap_seconds() + RESUME_STALE_MARGIN_S


def _round_turn_end(rid: str, finished: dict, events: list[dict]) -> float:
    """When the round's author last had a turn: its `finished` row, or the end of
    the latest resume of it, whichever is later."""
    ends = [float(ev.get("ts") or 0) for ev in events
            if ev.get("event") == "round_resume_finished" and ev.get("round_id") == rid]
    return max([float(finished.get("ts") or 0)] + ends)


def _failed_rung(report: dict) -> dict:
    return next((r for r in (report.get("rungs") or [])
                 if isinstance(r, dict) and not r.get("ok")), None) or {}


def _actionable_refusal(rung: dict) -> str | None:
    """Why a failed rung is NOT something its author can act on, or None when it is.

    An external blocker is the re-gate arm's (`_regate_if_unreviewed`); a review
    that judged the premise unsound, or a refusal on the round's last review
    attempt, is a verdict no edit in this round can answer."""
    from scripts.automod import review as RV
    data = rung.get("data") if isinstance(rung.get("data"), dict) else {}
    if not rung:
        return "no failed rung in the report"
    if data.get("external_blocker"):
        return "an external blocker, not a verdict on the diff"
    if rung.get("name") == "review":
        if data.get("review_premise_unsound"):
            return "the review judged the premise unsound"
        attempt = int(data.get("review_attempt") or 0)
        if not data.get("review_retry") or attempt >= RV.REVIEW_MAX_PER_ROUND:
            return "the round's review attempts are spent"
    return None


def _gate_report_summary(report: dict, rung: dict) -> str:
    """The part of a refused gate report the author needs, bounded."""
    data = rung.get("data") if isinstance(rung.get("data"), dict) else {}
    lines = [f"- FAILED at `{rung.get('name')}`: {str(rung.get('detail') or '')[:1500]}"]
    failures = [str(n) for n in (data.get("new_failures") or data.get("failed_node_ids") or [])
                if n][:20]
    if failures:
        lines.append("- failing nodes: " + ", ".join(failures))
    findings = str(data.get("review_findings") or "")
    if findings:
        lines.append(f"- review findings: {findings[:3000]}")
    verdicts = _clause_verdicts_line([c for c in (data.get("clauses") or []) if isinstance(c, dict)])
    if verdicts:
        lines.append(f"- per-clause verdicts: {verdicts}")
    lines.append(f"- the full report: `{report.get('round_id') or ''}`'s gate.json, or "
                 f"`automod_gate_wait(\"{report.get('round_id') or ''}\")` (it is finished)")
    return "\n".join(lines)


def _resume_if_refused(rid: str, finished: dict, events: list[dict],
                       now: float | None = None) -> dict | None:
    """Resume the author's session with a gate refusal the author never saw.
    The record of it, or None when the reaper should go on as it always has.

    The structural half of the turn-clock finding (2026-12-23 review): a gate
    takes a median 33 min and a p90 56, and all of it ran on the turn's clock.
    44 of the week's 51 reaper-abandoned rounds had a gate in flight when the
    turn ended, and in 50 of 51 the deciding gate event landed after the
    `finished` row — so the refusal reached a reaper that could only abandon the
    round, and the item a whole new round told "ran out of clock". 35 of those
    were refusals the author could have acted on (22 own tests failures, 11
    graded review refusals with an attempt left, 2 static).

    So, when the turn is over and:

      * the switch `workers.sources.autocode.resume_refused_gates` is on, the
        turn did not end on an item verdict, and nothing has tried to land it;
      * the round's `gate.json` refuses the commit its clean worktree still
        holds, and was written AFTER the author's last turn ended — a refusal
        the author saw and stopped on is a judgment, closed as before;
      * the failed rung is the diff's own (`_actionable_refusal`): not an
        external blocker, not an unsound premise, not the last review attempt;
      * fewer than `resume_max_per_round` resumes of this round have run, and
        the item would not be `spent` if the round were abandoned now — a
        resume never buys an item more than the re-offer it replaces;
      * the session still exists, and the loop is on, not halted, not BROKEN;

    a `resume` row is queued for this source, carrying the round, the item and
    the session. `execute` runs it as one more turn in that session through
    `run_prompt_in_session(session_id=...)` — the continuation mechanism
    `_warm_session` already uses — with the gate's findings in front of the
    author. While it is queued or running the round is parked
    (`_resume_in_flight`); when it ends, its `round_resume_finished` row is the
    round's latest turn end and the reaper decides again.
    """
    from app import sessions_io
    from scripts.automod import backlog as B, state as S, worktree as W
    cfg = _source_cfg(NAME)
    if not bool(cfg.get("resume_refused_gates", True)):
        return None
    outcome = finished.get("outcome")
    if isinstance(outcome, dict) and outcome.get("acceptance") in B.ITEM_VERDICT_OUTCOMES:
        return None
    mine = [ev for ev in events if ev.get("round_id") == rid]
    if any(ev.get("event") in ("promoted", "land_failed", "land_rescued") for ev in mine):
        return None
    if _resumes_run(rid, mine) >= _resume_cap(cfg):
        return None
    # Resumes that never wrote a terminal row (a backend restart under one)
    # spend no attempt, so they are bounded on their own.
    if sum(1 for ev in mine if ev.get("event") == "round_resumed") > 2 * _resume_cap(cfg):
        return None
    sid = str(finished.get("session_id") or "")
    item_id = finished.get("item_id")
    if not sid or item_id is None or not (sessions_io.SESSIONS_DIR / f"{sid}.json").exists():
        return None
    gate_path = S.ROUNDS_DIR / rid / "gate.json"
    try:
        report = json.loads(gate_path.read_text(encoding="utf-8"))
        written = gate_path.stat().st_mtime
    except (OSError, ValueError):
        return None
    wt = W.worktree_path(rid)
    head = W.head(wt) or ""
    if report.get("ok") is not False or not head or str(report.get("head") or "") != head:
        return None
    if written <= _round_turn_end(rid, finished, events):
        return None
    rung = _failed_rung(report)
    if _actionable_refusal(rung) is not None:
        return None
    if W.git(wt, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return None          # edits after the gate: the ungated arm gates them
    if S.is_halted() or S.is_broken() or not S.is_enabled(LIVE_ROOT):
        return None
    try:
        verdict, _ = B.implement_outcomes(S.LEDGER_PATH).get(int(item_id), ("", ""))
    except Exception:  # noqa: BLE001 — an unreadable budget resumes nothing
        return None
    if verdict == "spent":
        return None
    queue = _resume_queue()
    n = _resumes_run(rid, mine) + 1
    qid = queue.enqueue(
        source=NAME, kind="resume",
        payload={"round_id": rid, "item_id": int(item_id), "session_id": sid, "head": head,
                 "resume_n": n,
                 "max_turns": int(cfg.get("max_turns", DEFAULT_MAX_TURNS))},
        priority=int(cfg.get("priority", DEFAULT_PRIORITY)) - RESUME_PRIORITY_LEAD,
        dedup_key=_resume_key(rid))
    if qid is None:
        return None          # coalesced: one is already queued or running
    why = (f"its turn ended ({finished.get('stop_reason')}) with the gate running, and the gate "
           f"then refused at `{rung.get('name')}` ({str(rung.get('detail') or '')[:160]}); the "
           f"loop resumed session {sid} with the report (resume {n} of {_resume_cap(cfg)}, "
           f"queue row {qid})")
    rec = {"event": "round_resumed", "round_id": rid, "item_id": int(item_id),
           "session_id": sid, "head": head, "rung": rung.get("name"), "queue_id": qid,
           "resume_n": n, "reason": why, "verb": "resuming"}
    S.append_event(rec)
    B.note_item(int(item_id), f"automod round {rid}: {why}.")
    logger.info("round %s: %s", rid, why)
    return rec


def _resume_preflight(rid: str, item_id: int, sid: str) -> tuple[str | None, str]:
    """`(prompt, "")` when the resume should run now, `(None, why)` when it should
    not. Re-checked at run time: a queued row can sit while the round moves on."""
    from scripts.automod import review as RV, state as S, worktree as W
    events = S.read_events(limit=500)
    mine = [ev for ev in events if ev.get("round_id") == rid]
    if any(ev.get("event") in ("promoted", "round_aborted", "round_abandoned", "land_failed",
                               "land_rescued") for ev in mine):
        return None, "the round was closed or landed meanwhile"
    if S.is_halted() or S.is_broken() or not S.is_enabled(LIVE_ROOT):
        return None, "the loop is halted, BROKEN or off"
    wt = W.worktree_path(rid)
    if not wt.exists():
        return None, "the round's worktree is gone"
    if S.gate_in_progress(rid) or S.land_in_progress(rid):
        return None, "a gate or landing is running in the round"
    try:
        from app.sessions_io import active_sessions_snapshot
        if sid in {s.get("session_id") for s in active_sessions_snapshot()}:
            return None, "the session is busy"
    except Exception as exc:  # noqa: BLE001 — unsure is busy
        return None, f"session snapshot unavailable: {exc}"
    try:
        report = json.loads((S.ROUNDS_DIR / rid / "gate.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "the round's gate report is unreadable"
    head = W.head(wt) or ""
    rung = _failed_rung(report)
    if report.get("ok") is not False or str(report.get("head") or "") != head:
        return None, "the gate report no longer refuses the worktree's head"
    marks = _pacing_marks()
    data = rung.get("data") if isinstance(rung.get("data"), dict) else {}
    review_note = ""
    if rung.get("name") == "review":
        attempt = int(data.get("review_attempt") or 0)
        review_note = (f"This was review attempt {attempt} of {RV.REVIEW_MAX_PER_ROUND}: address "
                       f"each finding by name; the next refused commit spends the last one. ")
    resumes_left = _resume_cap() - _resumes_run(rid, mine) - 1
    prompt = RESUME_PROMPT.format(
        round_id=rid, item_id=item_id, rung=rung.get("name") or "?", head8=head[:8],
        worktree=str(wt), report=_gate_report_summary(report, rung), review_note=review_note,
        turn_minutes=marks["turn_minutes"], gate_minutes=marks["gate_minutes"],
        again=(", and brings a refusal back to this session" if resumes_left > 0 else
               "; a refusal after that goes back to the pool as a re-offer"))
    return prompt, ""


def _record_resume_end(rid: str, item_id: int | None, sid: str, *, ran: bool,
                       status: str, stop_reason: str | None = None,
                       num_turns: int | None = None, reason: str = "") -> dict:
    from scripts.automod import state as S
    rec = {"event": "round_resume_finished", "round_id": rid, "item_id": item_id,
           "session_id": sid, "ran": bool(ran), "status": status,
           "stop_reason": stop_reason, "num_turns": num_turns, "reason": reason[:400]}
    S.append_event(rec)
    return rec


async def _execute_resume(item: QueueItem) -> dict[str, Any]:
    """Run one `resume` row: one more turn in the author's session, on the round
    it left open, with the refused gate's findings. Always writes a
    `round_resume_finished` row, which hands the round back to the reaper."""
    from workers.sources._common import DrainActive, TurnTimeout, run_prompt_in_session
    p = item.payload or {}
    rid, sid = str(p.get("round_id") or ""), str(p.get("session_id") or "")
    try:
        item_id: int | None = int(p.get("item_id"))
    except (TypeError, ValueError):
        item_id = None
    if not rid or not sid or item_id is None:
        await asyncio.to_thread(_record_resume_end, rid, item_id, sid, ran=False,
                                status="skipped", reason="malformed resume row")
        return {"status": "skipped", "summary": "malformed resume row"}
    started = time.time()
    prompt, why = await asyncio.to_thread(_resume_preflight, rid, item_id, sid)
    if prompt is None:
        await asyncio.to_thread(_record_resume_end, rid, item_id, sid, ran=False,
                                status="skipped", reason=why)
        await _reap_at_turn_end(None)
        return {"status": "skipped", "round_id": rid, "summary": f"resume of {rid}: {why}"}
    budget = int(p.get("max_turns") or DEFAULT_MAX_TURNS)
    logger.info("resuming round %s in session %s for #%s", rid, sid, item_id)
    try:
        run = await run_prompt_in_session(
            prompt, title=f"autocode #{item_id}: resume {rid}", source=NAME,
            max_turns=budget, priority=1, session_id=sid,
            timeout_seconds=_turn_seconds_left(item, started))
    except DrainActive as exc:
        await asyncio.to_thread(_record_resume_end, rid, item_id, sid, ran=False,
                                status="skipped", reason=f"landing in progress: {exc}")
        return {"status": "skipped", "round_id": rid, "summary": f"landing in progress: {exc}"}
    except TurnTimeout as exc:
        await asyncio.shield(asyncio.to_thread(
            _record_resume_end, rid, item_id, sid, ran=True, status="failed",
            stop_reason="turn_timeout", reason=str(exc)))
        if getattr(exc, "cancelled", None) is not False:
            await _reap_at_turn_end(sid)
        return {"status": "failed", "round_id": rid, "summary": f"resume of {rid}: {exc}"}
    except asyncio.CancelledError:
        await asyncio.shield(asyncio.to_thread(
            _record_resume_end, rid, item_id, sid, ran=True, status="failed",
            stop_reason="cancelled", reason="the pool cancelled the resume turn"))
        raise
    await asyncio.to_thread(
        _record_resume_end, rid, item_id, sid, ran=run.get("stop_reason") is not None,
        status="success", stop_reason=run.get("stop_reason"), num_turns=run.get("num_turns"),
        reason="; ".join(run.get("errors") or [])[:400])
    await _reap_at_turn_end(sid)
    await asyncio.to_thread(_turn_end_passes, item_id, started, None)
    return {"status": "success", "item_id": item_id, "round_id": rid,
            "artifact_path": round_artifact(rid), "session_id": sid,
            "stop_reason": run.get("stop_reason"),
            "summary": f"#{item_id}: resumed round {rid} ({run.get('stop_reason')})"}


def _live_resume_rows(queue: WorkQueue) -> int:
    """This source's queued, claimed or running `resume` rows."""
    return sum(1 for state in ("queued", "claimed", "running")
               for qi in queue.list_items(state=state, source=NAME, limit=50)
               if str(getattr(qi, "kind", "") or "") == "resume")


# ---------------------------------------------------------------------------
# Landing retries (2026-12-24, the COMMON landing contract)
# ---------------------------------------------------------------------------

#: Landing attempts one round may have, the first included.
LAND_ATTEMPT_CAP = 3
#: How long after an external `land_failed` the retry waits: a fast-forward race
#: or a busy drain is over in minutes, and the next pass is a minute away anyway.
LAND_RETRY_AFTER_S = 120.0


def _landing_retry_due(rid: str, events: list[dict], now: float | None, *,
                       enabled: bool = True):
    """Which landing attempt `_land_if_passed` may start now: `1` for a round
    nothing has tried to land, `n` for a retry, `LANDING_HELD` for a retry not
    yet due, None for no landing at all.

    Finding 8 (2026-12-23 review): a passed gate was lost at landing by a
    `main` that moved again during the under-lock re-gate (`SM_20261222_013910`,
    `land_failed` with `external_blocker: true`) and the reaper never tried
    again — any prior `land_failed` blocked a second landing. The landing stream
    marks fast-forward races, lock and drain timeouts, signals and a dirty
    worktree external and leaves the branch at the gated head, so: retry while
    the NEWEST `land_failed` is external, at most `LAND_ATTEMPT_CAP` attempts per
    round, `LAND_RETRY_AFTER_S` after the failure. A round's own landing failure
    closes as before, and a `land_rescued` newer than the last failure is a
    landing already started. Switch: `workers.sources.autocode.land_retry_external`.
    """
    mine = [ev for ev in events if ev.get("round_id") == rid]
    if any(ev.get("event") == "promoted" for ev in mine):
        return None
    failed = [ev for ev in mine if ev.get("event") == "land_failed"]
    rescued = [ev for ev in mine if ev.get("event") == "land_rescued"]
    if not failed:
        return None if rescued else 1
    newest = failed[-1]
    if not enabled or not newest.get("external_blocker") or len(failed) >= LAND_ATTEMPT_CAP:
        return None
    since = float(newest.get("ts") or 0)
    if any(float(ev.get("ts") or 0) > since for ev in rescued):
        return None
    at = time.time() if now is None else float(now)
    if at - since < LAND_RETRY_AFTER_S:
        return LANDING_HELD
    return len(failed) + 1


# ---------------------------------------------------------------------------
# Why a round was abandoned, from the event that last judged it (2026-12-24)
# ---------------------------------------------------------------------------

def _last_judged(rid: str, events: list[dict]) -> dict | None:
    """The event that last judged this round: a failed rung, a passing ladder's
    last rung, or a landing that failed after it — `backlog._last_gate_per_round`'s
    rule, over the reaper's own window."""
    last = None
    for ev in sorted((ev for ev in events if ev.get("round_id") == rid
                      and ev.get("event") in ("gate", "land_failed")),
                     key=lambda ev: float(ev.get("ts") or 0)):
        if ev.get("event") == "land_failed" or not ev.get("ok") or ev.get("rung") == "drill":
            last = ev
    return last


def _abandon_cause(rid: str, events: list[dict]) -> str:
    """The abandon reason's second half, built from what last judged the round.

    Finding 9 (2026-12-23 review): the reason was a fixed sentence — "no passed
    gate, no unreviewed gate, no ungated work" — beside rows that said otherwise
    (`SM_20261222_013910` read "no passed gate" next to `gate_ok: true`), and the
    review clause was added for any failed review rung, so 9 of 20 "the review
    rung sent the round back" rows were a review that never ran."""
    ev = _last_judged(rid, events)
    if ev is None:
        return "no gate ever judged it"
    detail = str(ev.get("detail") or "")[:200]
    if ev.get("event") == "land_failed":
        whose = "outside the round" if ev.get("external_blocker") else "the round's own"
        return f"its gate passed and its landing failed ({whose}): {detail}"
    rung = str(ev.get("rung") or "?")
    if ev.get("ok"):
        return ("its last gate passed, but the worktree no longer holds the gated commit or a "
                "landing could not be started")
    if ev.get("external_blocker"):
        return (f"its last gate's `{rung}` rung could not run ({detail}) and no re-gate was "
                f"left or possible")
    if rung == "review" and ev.get("review_premise_unsound"):
        return "the review rung judged the premise unsound"
    if rung == "review":
        findings = str(ev.get("review_findings") or detail)[:200]
        return (f"the review rung sent the round back (attempt {ev.get('review_attempt') or '?'}) "
                f"and the turn ended without abort or re-gate: {findings}")
    return f"its last gate refused at `{rung}`: {detail}"


# ---------------------------------------------------------------------------
# The late-refusal rule, in minutes (2026-12-24)
# ---------------------------------------------------------------------------

#: A re-gate after a review refusal re-runs the changed test files and the
#: review: about half a full gate (`_pacing_marks`'s own assumption).
REGATE_GATE_FRACTION = 0.5


def late_refusal_minutes(slow_minutes: float) -> int:
    """Minutes a fix-and-re-gate needs after a review refusal: half the slow
    gate plus the plan margin. Under this, the round cannot see a re-gate through."""
    return max(GATE_PLAN_MARGIN_MINUTES,
               round(REGATE_GATE_FRACTION * float(slow_minutes) + GATE_PLAN_MARGIN_MINUTES))


def _late_refusal_rule() -> str:
    """The prompt's late-refusal sentence, keyed on minutes.

    Finding 10 (2026-12-23 review): it said "under 25 iterations left", and
    iterations never bind — rounds use a median 51 of 250; the wall clock ends
    them. The threshold is now minutes off the measured slow gate. With the
    resume arm on (`resume_refused_gates`), a late refusal is committed, gated
    and the turn ended, since a refusal after the turn now comes back to this
    session; with it off, it is the abort it always was."""
    from scripts.automod import backlog as B, state as S
    try:
        stats = B.gate_duration_stats(S.LEDGER_PATH)
    except Exception:  # noqa: BLE001 — a number for a prompt is never the round
        stats = {"n": 0}
    slow = stats["p90_s"] / 60.0 if stats.get("n") else float(DEFAULT_GATE_MINUTES)
    minutes = late_refusal_minutes(slow)
    if bool(_source_cfg(NAME).get("resume_refused_gates", True)):
        return (f"A review refusal with under {minutes} minutes of your clock left: commit "
                f"what answers it, call `automod_gate`, and end the turn — the loop lands a "
                f"pass and brings a refusal back to this session. Never `land` a refusal.")
    return (f"A review refusal with under {minutes} minutes of your clock left is an abort: "
            f"`automod_abort` (branch kept; the re-offer resumes with the findings), never an "
            f"edit, a re-gate or a `land`.")

