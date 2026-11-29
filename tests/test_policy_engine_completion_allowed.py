"""`policy.engine_completion_allowed` — the re-arm the ENGINE writes itself (#4692).

The premise this file exists because of: `app/autonomy.py` stamps `status: in_progress` when
a job starts and re-arms it to `up_next` when the job COMPLETES, so a task note that commits
the vault during its own run leaves `HEAD` holding a mid-run `in_progress` — and for the gap
until the next run the land route refuses every write to that note, including the one line a
round was sent there to add. Measured on 2026-11-28 against the live board: `autonomy/79-
retention-sweep.md` sits at HEAD with `status: in_progress` and `last_run`/`last_attempt`
`2026-11-28T06:01:38.416605+00:00` while the working tree holds `status: up_next` with all
three stamps at `2026-11-29T06:02:46.452634+00:00`, and `python -m scripts.automod.vault_round
validate autonomy/79-retention-sweep.md` exits 1 naming exactly that pair.

What makes the value pair decidable is not the pair: `in_progress -> up_next` looks identical
whether the scheduler wrote it or a round did. It is the stamps. A completion advances
`last_run`/`last_attempt`/`updated`; a round arming something does not, and cannot without
writing a future instant by hand. So every node below moves `status` and then asks only
whether the stamps moved with it, and the refusals carry as much weight as the allowance —
an equal stamp, an earlier one, a cadence move riding along, or a HEAD that was never
`in_progress` must all keep the #2190 refusal exactly as it is today.
"""

from __future__ import annotations

import inspect
import re

import pytest

from app.harness import policy as P

#: Vault-relative, the spelling the land lane hands the predicate. A real task id and slug,
#: because the predicate resolves the id out of the basename like `first_arm_allowed` does.
TASK = "autonomy/79-retention-sweep.md"

#: The measured HEAD/tree stamp pair above, verbatim. T0 is what HEAD holds for #79 today and
#: T1 is what its completion wrote 24 h later, so the positive shape here is the live drift
#: rather than an invented one.
T0 = "2026-11-28T06:01:38.416605+00:00"
T1 = "2026-11-29T06:02:46.452634+00:00"

#: A running task's front matter, in the shape `app/autonomy.py` writes it: the dispatch
#: fields it was configured with plus the three stamps of the run that started.
RUNNING = {"status": "in_progress", "frequency": "daily", "preferred_hours": "06:00-07:00",
           "model": "primary", "last_run": T0, "last_attempt": T0, "updated": T0}

#: The same note after the engine re-armed it: one status move, three stamps forward, and
#: nothing else touched.
REARMED = {**RUNNING, "status": "up_next", "last_run": T1, "last_attempt": T1, "updated": T1}


# ── clause 1: the field set and the status the predicate stands on ──────────────────────

def test_the_stamp_set_and_running_status_are_policy_s_own_not_the_lane_s():
    """Clause 1: `ENGINE_COMPLETION_STAMPS`/`RUNNING_STATUS` exist here, with `next_run` left out.

    `scripts/automod/vault_round.py:RUN_STAMP_FIELDS` is a 4-tuple that INCLUDES `next_run`,
    and it exists for the revert-preserve path, not for this question: `_next_run_after`
    derives that field from `last_run`, so it moves whenever a completion happens and is no
    evidence on its own. The predicate must therefore carry its own three-field set, and the
    three-lane rule that it holds no copy of a condition cuts the other way too — a predicate
    that imported the lane's tuple would be reading `scripts` from `app`, which nothing under
    `app/` does (`app` never imports `scripts`; see `app/harness/protected_paths.py`'s note on
    `WITNESS_ARTIFACT_DIR`, which is copied for exactly that reason and pinned).
    """
    assert P.ENGINE_COMPLETION_STAMPS == ("last_run", "last_attempt", "updated")
    assert P.RUNNING_STATUS == "in_progress"
    assert "next_run" not in P.ENGINE_COMPLETION_STAMPS, (
        "a derived field joined the evidence set, so a stamp that always moves would let a "
        "round arm a task with no completion behind it")
    src = inspect.getsource(P.engine_completion_allowed)
    # Whole identifiers, not substrings: this module's own helper is
    # `_completion_stamp_advanced`, which CONTAINS the lane's `_stamp_advanced` as a
    # substring, and a bare `in` test would read that shared spelling as the copy it bans.
    for stolen in (r"\bRUN_STAMP_FIELDS\b", r"\b_stamp_advanced\b",
                   r"\b_keepable_run_stamps\b", r"\bnext_run\b"):
        assert not re.search(stolen, src), (
            f"the predicate names `{stolen}`, which is the lane's vocabulary for the "
            "revert-preserve path — the two reads answer different questions")
    with open(inspect.getsourcefile(P), encoding="utf-8") as fh:
        policy_src = fh.read()
    layer = [ln for ln in policy_src.splitlines()
             if ln.startswith("from scripts") or ln.startswith("import scripts")]
    assert layer == [], f"`app` imports `scripts` on the way to a shared set: {layer}"


# ── clause 1: the True side ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("field", list(P.ENGINE_COMPLETION_STAMPS))
def test_one_stamp_moving_forward_is_enough_evidence(field):
    """Clause 1: the rule is AT LEAST ONE of the three, and it holds for each of them alone.

    Each arm advances exactly one stamp and leaves the other two at HEAD's value, so a
    predicate that demanded all three, or that read only `last_run`, fails the other arms.
    The status move is the live one: `in_progress -> up_next`.
    """
    new = {**RUNNING, "status": "up_next", field: T1}
    assert P.engine_completion_allowed(TASK, RUNNING, new) is True


def test_the_field_the_round_actually_wanted_to_add_does_not_bar_the_exemption():
    """#4689's own shape: `output_artifact:` arrives in the run that completed the task.

    The item this predicate exists for is one line of front matter plus a body section on
    `autonomy/24-data-pipeline.md`. An added field that is neither a dispatch field nor a
    stamp is not a dispatch decision, so it must not read as one — otherwise the exemption
    would clear the drift and still refuse the write that caused the item.
    """
    new = {**REARMED, "output_artifact":
           "/home/alansrobotlab/lloyd-data/_pipeline/reflection/data-pipeline-{date}.md"}
    assert P.engine_completion_allowed(TASK, RUNNING, new) is True


def test_the_predicate_reads_the_yaml_spellings_a_task_file_actually_carries():
    """Both shipped stamp spellings parse: a quoted ISO string and a real `datetime`.

    `_update_task_field` re-emits the front matter with `yaml.dump`, so a stamped value
    arrives as a quoted string, while an unquoted `2026-11-29T06:02:46.452634+00:00` parses
    to a `datetime` object. The `Z` suffix is the other spelling the fleet writes (`updated`
    on some tasks ends in `Z`), and a value that is neither — an int, a list — is no instant.
    """
    import datetime as dt

    t1_obj = dt.datetime.fromisoformat(T1)
    assert P.engine_completion_allowed(
        TASK, RUNNING, {**RUNNING, "status": "up_next", "updated": t1_obj}) is True
    assert P.engine_completion_allowed(
        TASK, RUNNING,
        {**RUNNING, "status": "up_next", "updated": "2026-11-29T06:02:46.452634Z"}) is True
    assert P.engine_completion_allowed(
        TASK, RUNNING, {**RUNNING, "status": "up_next", "updated": 1738116164}) is False


# ── clause 2: the False side, in every shape that must stay refused ─────────────────────

def test_stamps_that_are_equal_or_earlier_are_no_evidence():
    """Clause 2: the same status move with the three stamps UNCHANGED still refuses.

    This is the whole of what separates an engine re-arm from a round editing a status line:
    the bytes differ in exactly one key, and only the stamps say who wrote them. The earlier
    arm matters as much — a round that rewinds a stamp and re-arms is not reporting a
    completion, and a predicate that accepted "different" rather than "later" would let it.
    """
    same = {**RUNNING, "status": "up_next"}
    assert P.engine_completion_allowed(TASK, RUNNING, same) is False
    earlier = {**RUNNING, "status": "up_next", "last_run": "2026-11-27T06:01:38+00:00",
               "last_attempt": "2026-11-27T06:01:38+00:00",
               "updated": "2026-11-27T06:01:38+00:00"}
    assert P.engine_completion_allowed(TASK, RUNNING, earlier) is False


@pytest.mark.parametrize("field,bad", [
    ("last_run", "not-a-date"),
    ("last_run", ""),
    ("last_attempt", "2026-11-29"),          # a bare date parses to a NAIVE midnight value
], ids=["unparseable", "empty-string", "naive-beside-aware"])
def test_a_stamp_that_cannot_be_ordered_is_no_evidence(field, bad):
    """Clause 1/2: missing, unparseable or naive-beside-aware stamps give no proof, so no pass.

    `updated: 2026-11-29` is the case that would otherwise be silent: `fromisoformat` accepts
    it and yields a naive `datetime`, and ordering a naive value against HEAD's `+00:00` one
    raises — which is precisely the mix this refuses rather than guesses a timezone for.
    """
    new = {**RUNNING, "status": "up_next", field: bad}
    assert P.engine_completion_allowed(TASK, RUNNING, new) is False


@pytest.mark.parametrize("head_status", [
    "draft", "up_next", "failed", "paused", "", None,
], ids=["draft", "up_next", "failed", "paused", "empty", "absent"])
def test_a_head_that_was_never_running_is_not_an_engine_completion(head_status):
    """Clause 2: only `in_progress` at HEAD reads as "a run was in flight".

    `draft -> up_next` is #3464's first arm and is decided by `first_arm_allowed`, never
    here; `up_next -> up_next` is no move at all; `failed` and `paused` are states a human or
    a granted call moves, and `recover_stuck_tasks` resets a stuck `in_progress` on its own.
    An absent `status:` key is not this shape either — nothing was running.
    """
    head = dict(RUNNING) if head_status is None else {**RUNNING, "status": head_status}
    if head_status is None:
        head.pop("status")
    new = {**REARMED}
    assert P.engine_completion_allowed(TASK, head, new) is False


@pytest.mark.parametrize("tree_status", [
    "draft", "in_progress", "failed", "",
], ids=["to_draft", "unchanged", "to_failed", "to_empty"])
def test_a_tree_status_that_is_not_the_dispatching_one_is_refused(tree_status):
    """Clause 2: the exemption is one direction only — into `DISPATCHING_STATUS`, never out.

    `up_next -> draft` (parking a task by deleting its arm) and a status that merely stays
    `in_progress` are the two ways a round could otherwise reshuffle the queue and have the
    route call it bookkeeping.
    """
    new = {**REARMED, "status": tree_status}
    assert P.engine_completion_allowed(TASK, RUNNING, new) is False


@pytest.mark.parametrize("field,value", [
    ("frequency", "6x-daily"),
    ("preferred_hours", "02:00-03:00"),
    ("model", "secondary"),
    ("scheduled_at", "2026-12-01T06:00:00+00:00"),
    ("depends_on", 24),
    ("auto_advance", True),
    ("skill_name", "some-other-skill"),
])
def test_a_dispatch_or_model_move_beside_the_re_arm_refuses_the_whole_write(field, value):
    """Clause 2: a cadence, window, dependency or model change is refused alone AND alongside.

    Alongside is the half a value-pair rule cannot see: with only `status` moving inside
    `SCHEDULE_STATE_FIELDS`, a re-arm that also re-times the series or swaps its model would
    sail through a check on the moves alone, so `COMPLETION_BARRED_FIELDS` carries `model` in
    addition to the dispatch set — `model` is deliberately NOT a dispatch field (a parked
    task stays parked with a new model) and an engine completion never writes it, which is
    exactly why a moved one means a round was editing the task and not the scheduler.
    """
    head = {**RUNNING}
    if field not in head:                      # depends_on/scheduled_at/auto_advance/skill_name
        head = {**head, field: None}
    alone = {**head, field: value}
    assert P.engine_completion_allowed(TASK, head, alone) is False, "moved alone"
    alongside = {**REARMED, field: value}
    assert P.engine_completion_allowed(TASK, head, alongside) is False, "moved with the re-arm"


@pytest.mark.parametrize("path", [
    "backlog/9-item.md", "autonomy/not-a-number.md", "notes/79-retention-sweep.md", "",
], ids=["backlog_item", "unnumbered", "wrong_directory", "empty"])
def test_only_an_autonomy_task_note_is_ever_exempted(path):
    """The exemption cannot be borrowed by any other file, whatever its front matter says.

    The same `_AUTONOMY_TASK_PATH` that gates the first arm gates this one, so a backlog item
    carrying `status: in_progress -> up_next` — a real shape, since `status` is a backlog
    item's field too — is refused by the lane exactly as it was before.
    """
    assert P.engine_completion_allowed(path, RUNNING, REARMED) is False


def test_a_lane_that_cannot_read_either_side_refuses():
    """A `None` front-matter map on either side is a refusal, never a pass.

    `schedule_state_errors` hands the predicate the map it parsed out of `git show HEAD:`; a
    file whose YAML it cannot recover arrives as None, and a rail that cannot see the values
    it protects does not get to call the movement benign. Same treatment as `first_arm_allowed`.
    """
    assert P.engine_completion_allowed(TASK, None, REARMED) is False
    assert P.engine_completion_allowed(TASK, RUNNING, None) is False
    assert P.engine_completion_allowed(TASK, None, None) is False
