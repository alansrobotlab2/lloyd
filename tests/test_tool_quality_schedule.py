"""#4828: the autonomy note that gives the eval index's `tool_quality` arm a writer.

The arm was declared with `cadence_days=7` and `weight=0.13` while nothing on the
machine wrote its store: `ls -d ~/lloyd-data/eval/tool-quality` returned
"No such file or directory" when #4828's triage measured it on 2026-12-03, so the
daily published row carried `totals.excluded[0] = {key: tool_quality, status:
missing, weight: 0.13}`, named it first in `dead_or_stale`, and renormalised that
0.13 away — every day, with no open item owning the disposition. The writer itself
was never the problem: `python -m app.tool_quality --out-dir /tmp/...` exited 0 in
6.5 s over 2,532 transcripts and 63,301 non-error tool calls, so the item's step-6
retirement fallback ("scans 0 gradable transcripts") is false and the fix is the
cadence, not the code.

These nodes read the PRODUCTION vault, unmarked, for the reason
`tests/test_paths_vault_root.py` and `tests/test_bench_durable_write_proof.py` read
it unmarked: the fields asserted here are authored, not machine-rewritten. The
`live_vault` marker exists for assertions on content nightly jobs rewrite —
`last_run`, `next_run`, an artefact's newest row — and none of those is in scope.
`status` is the one field that has moved: the note was armed a day after #4828 shipped
it (vault `d7d1746ed`), and the node that pins it now carries the states autonomy writes
for a live armed note rather than the one string it shipped under (#4844).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from app import paths as _paths

#: The vault the autonomy runner and the worker's skill loader both read, anchored to
#: the module's own name for it and not to a re-typed literal (finding: an untied
#: literal drifts the day the root moves, and this file's claims are all about the tree
#: the scheduler loads). `PRODUCTION_VAULT` and not `VAULT_ROOT`, for the reason
#: `tests/test_paths_vault_root.py::test_a_home_whose_vault_is_a_symlink_into_the_house_is_not_isolated`
#: measures: in a gate round's worktree `$HOME/obsidian` is a SYMLINK into the live vault
#: (`scripts/automod/worktree.py::ensure_round_home`, whose `HOME_LINK_SKIP` covers
#: `lloyd` and `lloyd-data` and not `obsidian`), so `VAULT_ROOT` answers the round home
#: there while `PRODUCTION_VAULT` keeps answering the one tree under test.
VAULT = Path(_paths.PRODUCTION_VAULT)
#: The store the arm reads: `app.paths.TOOL_QUALITY_DIR`, spelled absolutely because
#: the note's whole purpose is to defeat a checkout-anchored `DATA_ROOT`. Asserted
#: equal to it below, so the literal cannot rot into a different store.
STORE = Path("/home/alansrobotlab/lloyd-data/eval/tool-quality")


def _git(*args: str) -> subprocess.CompletedProcess:
    """Run git against the PRODUCTION vault, which is the tree the autonomy runner
    and the worker's skill loader both read.

    Deliberately not `check=True`: the callers assert on the exit status, because for
    `ls-files --error-unmatch` a non-zero status IS the finding, and a raised
    `CalledProcessError` would report it as a broken test.
    """
    return subprocess.run(("git", "-C", str(VAULT), *args),
                          capture_output=True, text=True, check=False)


# Discovered, never typed: the filename prefix is the task id the scheduler indexes
# on, and a pinned path would have to be edited to match any future re-filing, which
# is the direction a guard must never move.
NOTE_CANDIDATES = sorted((VAULT / "autonomy").glob("*-tool-quality-weekly.md"))


def _note() -> Path:
    assert len(NOTE_CANDIDATES) == 1, (
        f"expected exactly one autonomy/*-tool-quality-weekly.md, found "
        f"{[str(p) for p in NOTE_CANDIDATES]} — #4828 files exactly one note")
    return NOTE_CANDIDATES[0]


def _front_matter() -> dict:
    import yaml

    text = _note().read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{_note()} has no front matter"
    return yaml.safe_load(text.split("\n---\n", 1)[0][len("---\n"):])


def _checks() -> list[dict]:
    return _front_matter()["acceptance"]["objective_checks"]


def _check_values(kind: str) -> list[str]:
    return [str(c["value"]) for c in _checks() if c.get("type") == kind]


def test_the_tool_quality_note_is_weekly_draft_and_ends_its_command_at_the_store():
    """#4828 clause 1: the note exists, is weekly, is shipped-draft-or-armed, and its
    `command:` ends at the absolute store path.

    (The name still says `weekly_draft` because that is the id #4844's acceptance clause
    and the gate's base probe cite this failure by, and a node a ledger line points at
    keeps its name. The state the note actually ships is pinned below, with its
    evidence.)

    The `--out-dir` is load-bearing, not cosmetic. `app.paths.TOOL_QUALITY_DIR` is
    derived from `DATA_ROOT`, and a worker whose `DATA_ROOT` resolves inside its own
    checkout would otherwise write the dated row into the tree — whereupon the index
    goes on publishing the arm `missing` forever, silently, because the sweep still
    exits 0. `app/tool_quality.py` has no `CensusWriteRefused`-style guard against
    that (unlike `scripts/funnel_census.py`), so the absolute path in the note is the
    only thing standing between a dispatched run and a row nobody will read; #113's
    note calls the same argument "mandatory, not cosmetic".

    `status` is the field #4828 left owed, and this node is the one it named as the
    commit to update when the arming landed. It landed: vault `d7d1746ed` (2026-12-04)
    writes `status: up_next` on the note with `next_run` seven days after `last_run`, and
    the run those two stamps record is a real dispatch — `workers.db`'s `runs` row
    `run_scheduled-task_20261204_100334_7e6e5b`, `source` `scheduled-task`, `task_id`
    `114`, `status` `success`, started `2026-12-04T10:03:34Z` — whose artefact is the
    store's dated row for that day. So `status: draft` was a shipped state with an expiry
    date, and pinning one status string is what made this NODE red: `app/autonomy.py`
    writes `in_progress` through `_update_task_field` while a task is in flight and
    `failed` when one ends badly, and those two beside `up_next` are exactly its
    `RUNNABLE_STATUSES`, which an armed weekly note occupies for the rest of its life.
    What is pinned now is the SET autonomy writes for this note, plus the `next_run` stamp
    the two stall alarms key on — see the assertions for what each half can and cannot see.
    """
    fm = _front_matter()
    note = _note()

    assert str(fm["id"]) == note.stem.split("-", 1)[0], (
        "the front-matter id must match the filename prefix the scheduler indexes on")
    assert fm["frequency"] == "weekly", fm["frequency"]
    # The states autonomy itself writes for this note, and nothing else. `draft` is the
    # state #4828 shipped because `create_arms_a_task` (`app/harness/policy.py`) refuses a
    # created file that would be dispatchable on landing; the other three are
    # `app/autonomy.py::RUNNABLE_STATUSES`, which an armed note cycles through for the rest
    # of its life — so a pin to one of them reddens the file while its own arm is running.
    # A status outside the set is a state no code path in this repo writes for a weekly
    # note: `paused` and `done` are dispositions somebody chooses and documents, and the
    # failure text below says which to update if one of them is legitimate.
    assert fm["status"] in ("draft", "up_next", "in_progress", "failed"), (
        f"status is {fm['status']!r}; #4828 ships draft, and the arming flip that landed "
        "in vault d7d1746ed moves it among autonomy's RUNNABLE_STATUSES (up_next, "
        "in_progress, failed) — anything else is a disposition this file has no "
        "prediction about, so update this set and say who chose it")
    # The stamp that keeps an armed note observable, for the one state that claims to be
    # waiting. `draft`'s half of this pairing belongs to
    # `test_the_note_is_undispatchable_on_landing_and_its_writer_field_is_front_matter`,
    # which reddens a draft carrying a due date; the two halves do not overlap, so one fault
    # reddens one node. Deliberately NOT a claim about dispatch: `app/autonomy.py` decides
    # readiness from `last_run` plus the frequency interval (`_elapsed_due_at`), so a note
    # without `next_run` can still run. What a missing `next_run` costs is the alarm —
    # `app/autonomy.py` records twice that a null `next_run` makes "both stall alarms skip by
    # construction" — and an arm that stops writing rows while no alarm can fire is exactly
    # how the eval index's `tool_quality` arm got to be `missing` for a week with nobody
    # owning the disposition, which is the failure #4828 was filed for.
    if fm["status"] == "up_next":
        assert fm.get("next_run"), (
            f"status is up_next but front matter carries no usable next_run "
            f"(got {fm.get('next_run')!r}): both stall alarms skip a task whose next_run "
            "is null, so an arm that stops running here stops being reported as well")
    # The display name is prose, so it is checked for the subject rather than for a
    # mechanical spelling of the slug: #113's note reads "Funnel census weekly record".
    assert "quality" in str(fm["name"]).lower(), fm["name"]

    command = " ".join(str(fm["command"]).split())
    assert command.startswith("cd ~/lloyd && "), command
    assert ".venvs/lloyd/bin/python -m app.tool_quality" in command, command
    assert command.endswith(f"--out-dir {STORE}"), (
        f"the command must END at the absolute store path, got: {command}")
    # The absolute above is not a re-typed guess at where the store lives: it is
    # `app.paths.TOOL_QUALITY_DIR`'s production address, pinned two ways. The suffix is
    # compared against the constant itself, so the note cannot drift from the directory
    # the arm reads; the anchor is compared against `PRODUCTION_DATA_ROOT` rather than
    # `TOOL_QUALITY_DIR` alone because that constant resolves against whichever tree
    # imported `app.paths` — inside a round's worktree that is the worktree's own
    # `.lloyd-data`, which is exactly the failure the absolute exists to prevent.
    from app import paths as p

    assert p.TOOL_QUALITY_DIR.relative_to(p.DATA_ROOT) == Path("eval") / STORE.name, (
        f"the arm reads {p.TOOL_QUALITY_DIR} off its data root, which is not "
        f"eval/{STORE.name} as the note's command claims")
    assert STORE == p.PRODUCTION_DATA_ROOT / "eval" / STORE.name, (
        f"{STORE} is not the production address of the arm's store "
        f"({p.PRODUCTION_DATA_ROOT / 'eval' / STORE.name})")

    # The bug `app/tool_quality.py:main()` still carries: a negative `--days` is
    # mapped to None and the window block then subtracts from it (TypeError), so the
    # note must ride the default 7-day window and say so wherever it says a window.
    assert "--days" not in command, f"the note passes --days: {command}"
    # The arm's half of the same span — `cadence_days` against the scheduler's
    # `FREQUENCY_INTERVALS` — is asserted in
    # `tests/test_eval_instrument_index.py::test_the_writer_named_for_a_cadenced_arm_is_the_note_that_honours_it`,
    # where the arm table is already in scope. Not here: importing the publisher into
    # this file is itself an offence, because
    # `tests/test_eval_instrument_index.py::test_no_gate_promotion_or_rollback_path_reads_the_index`
    # scans every module in the tree for a read of the index and a test file that
    # imports it lands on that list.
    # Every `--days N` the note states anywhere — command, checks or body prose — has to
    # be 7, so the window cannot be quietly retuned against a weekly job while the arm
    # still declares cadence_days=7. An empty capture is allowed only because the
    # command above is already required to carry no `--days` at all: it takes the default.
    stated = set(re.findall(r"--days(?:\s+(\d+))?", note.read_text(encoding="utf-8")))
    assert stated <= {"7", ""}, (
        f"the note states a window other than the default 7 days: {sorted(stated)}")


def test_the_note_skill_name_resolves_to_a_readable_skill_file():
    """#4828 clause 2: the slug the note names is a skill a worker can actually read.

    bench_017's gold answer is "Every task's skill_name resolves."
    (`tests/test_bench_audit_tasks.py:50`, graded by
    `tests/test_bench_audit_tasks.py::test_the_zero_item_control_is_still_zero`, which
    asserts that bench's `gold_items` is empty), and the per-note precedent is
    `tests/test_gate_to_land_lag_schedule_claims.py::test_the_companion_skill_names_what_each_recorder_flag_breaks`,
    which opens the SKILL.md that note's slug names and reads its flags. A note whose
    slug names nothing gets an empty skill section in
    `_build_task_prompt` and runs on the description alone, so the note would be
    dispatchable and wrong.

    Resolving is checked two ways: the path the scheduler itself would open, and the
    content — a `name:` matching the directory and the three facts a run must not
    improvise (the one-call limit, the store path, and that a non-zero exit is the
    report).
    """
    fm = _front_matter()
    slug = str(fm["skill_name"])
    # The clause names the slug literally, so the literal is what is asserted: a check
    # that only proves "the slug resolves to some skill" would still pass after the
    # skill and its directory were renamed together, which silently swaps the
    # procedure the weekly run is handed.
    assert slug == "tool-quality-weekly", (
        f"{_note().name} declares skill_name {slug!r}, not 'tool-quality-weekly'")
    skill_path = VAULT / "skills" / slug / "SKILL.md"
    assert skill_path.is_file(), (
        f"{_note().name} names skill_name {slug!r}, which is not a readable skill "
        f"at {skill_path} — the worker prompt would carry no procedure")

    # Parsed through the scheduler's own task loader so the slug compared is the one a
    # dispatch would read, and the text read from the production vault path directly.
    # NOT through `app.autonomy._load_skill_content`: that resolves the skills root off
    # `app.paths`, and `app.paths` is anchored to whichever git worktree imported it —
    # inside a round's worktree that is `.lloyd-data/`, so the same node would ask a
    # different vault the question and report the answer about the wrong tree.
    from app.autonomy import _parse_task_file

    task = _parse_task_file(_note())
    # Against the literal, not against `slug`: comparing the loader's parse to the same
    # file's hand-parsed value twice would only trip on a loader rewrite, and would
    # still pass if the clause's slug stopped being the one on the board.
    assert str(task["skill_name"]) == "tool-quality-weekly", task["skill_name"]
    content = skill_path.read_text(encoding="utf-8")
    assert content.strip(), f"{skill_path} is empty"
    assert f"name: {slug}" in content.split("---", 2)[1], (
        f"{skill_path} does not declare skill {slug!r} in its front matter")

    # The arm's own path must appear in the procedure, or the run cannot report what
    # the index will read.
    assert str(STORE) in content, f"{slug}/SKILL.md never names {STORE}"
    for fact in ("ONE call", "exit 0", "RETENTION_DAYS"):
        assert fact in content, f"{slug}/SKILL.md is missing the fact {fact!r}"


def test_the_note_and_its_skill_are_tracked_in_the_vault_and_not_merely_present():
    """#4828 clause 2's second half: both files are COMMITTED, so the slug resolves in
    HEAD and not merely in the checkout that wrote them.

    `git -C ~/obsidian ls-files --error-unmatch skills/tool-quality-weekly/SKILL.md`
    exiting 0 is the clause's own command, and it asks something `skill_path.is_file()`
    cannot answer. At #4828's triage the note was already in HEAD — carried in by the
    nightly bulk commit `9ac167048` — while the skill showed `??` in `git status` and
    the `vault_lands/item-4828.json` in-flight record from 2026-12-04T00:08:53Z had
    produced no `vault_land` row. A skill that exists only on disk resolves for the one
    tree that wrote it: a re-clone, a worker whose skills root is anchored elsewhere, or
    any plain `git checkout` hands `_build_task_prompt` an empty skill section, which is
    the failure bench_017's gold answer is about. The precedent for asking it this way
    is
    `tests/test_autonomy_task_prompt_claims.py::test_the_contract_lives_in_files_tracked_on_the_vault_main`.

    Unmarked, unlike that precedent, which also asserts the vault's branch and its
    clean porcelain: this node asks only `ls-files`, `status --porcelain` scoped to two
    named paths, and `show HEAD:<path>` — committed facts no nightly job rewrites, the
    same reasoning that leaves every other node in this file unmarked. Marking it
    `live_vault` would have the gate run `-m "not live_vault"` past it, and a clause
    with no node the gate actually runs is the gap that refused this round's first
    attempt.
    """
    import yaml

    note = _note()
    slug = str(_front_matter()["skill_name"])
    rel_note = f"autonomy/{note.name}"
    rel_skill = f"skills/{slug}/SKILL.md"

    for rel in (rel_note, rel_skill):
        listed = _git("ls-files", "--error-unmatch", rel)
        assert listed.returncode == 0, (
            f"`git -C {VAULT} ls-files --error-unmatch {rel}` exited "
            f"{listed.returncode} ({listed.stderr.strip()}): the path may exist on "
            "disk, but a tree that does not track it hands a dispatched run nothing")

    # The triage state, named as a state: present but untracked. A dirty-but-tracked
    # file is legitimate here — live jobs rewrite `last_run` and `next_run` on the
    # board nightly — so only a `??` entry is the bug being guarded.
    status = _git("status", "--porcelain", "--", rel_note, rel_skill)
    untracked = [ln for ln in status.stdout.splitlines() if ln.startswith("??")]
    assert not untracked, (
        f"{untracked} is present but untracked: the skill would resolve for this "
        "checkout only, and the arm's named writer unreadable from any other tree")

    # And it is HEAD's bytes, not the working copy's, that have to carry the fields —
    # a checkout of HEAD must still hand the run a command that ends at the store.
    head_note = _git("show", f"HEAD:{rel_note}")
    assert head_note.returncode == 0, (
        f"HEAD has no {rel_note}: {head_note.stderr.strip()}")
    head_fm = yaml.safe_load(
        head_note.stdout.split("\n---\n", 1)[0][len("---\n"):])
    head_command = " ".join(str(head_fm["command"]).split())
    assert head_command.endswith(f"--out-dir {STORE}"), (
        f"HEAD's copy of the note ends somewhere other than the store: {head_command}")
    assert str(head_fm["skill_name"]) == slug, (
        f"HEAD's note names {head_fm['skill_name']!r}, the working copy {slug!r}")

    head_skill = _git("show", f"HEAD:{rel_skill}")
    assert head_skill.returncode == 0, (
        f"HEAD has no {rel_skill}: {head_skill.stderr.strip()}")
    assert str(STORE) in head_skill.stdout, (
        f"HEAD's {rel_skill} never names the store {STORE} the run must write")


def test_the_note_acceptance_checks_pin_one_sweep_call_and_one_verification():
    """#4828: the note's objective checks admit exactly a sweep and a look.

    `tool_called: Bash` plus `max_tool_calls: 3` bounds the run to the sweep, one
    verification, and nothing else; `tool_not_called: Write` and
    `tool_not_called: Edit` are what make a hand-written dated row visible rather than
    merely forbidden in prose — the run's own acceptance gate is the only thing in the
    loop that sees its tool list, and #4828's premise is a store that stayed absent
    while a cadence claimed otherwise, so a fabricated row is the failure mode worth
    refusing.

    The `regex` is the verification, and it is graded here against the line
    `app/tool_quality.py::format_report` prints, not against a prettier copy of it.
    `wrote:` is emitted from `report["written_to"]`, so the only stable shape is
    `wrote: <path>/<YYYY-MM-DD>.json` — a check that merely contains the word
    `tool-quality` would also pass a model's paraphrase.
    """
    checks = _checks()
    kinds = [c.get("type") for c in checks]
    assert "tool_called" in kinds and "max_tool_calls" in kinds, kinds
    assert _check_values("tool_called") == ["Bash"], checks
    assert _check_values("tool_not_called") == ["Edit", "Write"], checks
    assert _check_values("max_tool_calls") == ["3"], checks

    patterns = _check_values("regex")
    assert len(patterns) == 1, patterns
    pattern = patterns[0]

    # The real line, in the shape the module prints (`wrote: ` + report["written_to"]).
    printed = f"wrote: {STORE}/2026-12-03.json"
    assert re.search(pattern, printed), pattern

    # And it refuses the shapes that must not pass.
    for weak in ("wrote something to the tool-quality store, all good",
                 f"wrote: {STORE}/tool-quality.json",
                 f"wrote: {STORE}/2026-12-03.jsonl",
                 f"skipped: no rows written to {STORE}"):
        assert not re.search(pattern, weak), f"the regex passes a non-artefact line: {weak!r}"


def test_the_sweep_still_prints_the_wrote_line_the_acceptance_check_matches(tmp_path):
    """The seam between the note's `regex` and the writer's stdout, across the process.

    The check above only proves the pattern matches a line this file wrote. What the
    dispatched run actually emits comes out of `format_report`, so this drives the real
    function over a real `sweep()` into a tmp store and greps the printed text with the
    note's own pattern. It is the node that fails if the writer's output wording ever
    moves out from under a note already dispatching — the reverse of #4830's finding,
    where the graded text and the graded pattern had quietly drifted apart.
    """
    import json as _json

    from app import tool_quality as tq

    # A synthetic one-call transcript, not the live session store: the claim is about
    # the shape of the line the writer prints, and opening 2.5k live transcripts to
    # learn it makes the node's runtime and its file handles somebody else's business.
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "20261203_000000_test_seam01.json").write_text(_json.dumps({
        "session_id": "20261203_000000_test_seam01",
        "last_active": "2026-12-03T00:00:00",
        "messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1",
                                               "name": "Bash",
                                               "input": {"command": "ls"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                          "content": "ok"}]},
        ],
    }), encoding="utf-8")

    store = tmp_path / "tool-quality"
    report = tq.sweep(sessions_dir=sessions, days=7, out_dir=store)
    assert report["self_check"]["ok"], report["self_check"]["errors"]
    assert report.get("written_to"), "the sweep wrote no artefact, so there is no line to match"

    text = tq.format_report(report, top=1)
    pattern = _check_values("regex")[0]
    assert re.search(pattern, text), (
        f"the note's regex {pattern!r} does not match the line the writer prints:\n"
        + "\n".join(l for l in text.splitlines() if l.startswith("wrote:")))


def test_the_note_is_undispatchable_on_landing_and_its_writer_field_is_front_matter():
    """The two halves of the claim that a round cannot make dispatchable.

    `create_arms_a_task` (`app/harness/policy.py`) "refuses a created file that would
    be dispatchable on landing", and #3980's arming round is the precedent that the
    flip is a separate commit: status and `next_run` only. So this node asserts the
    shipped state is inert — while it is a draft it carries no `next_run` — and that the
    load-bearing fields (`command`, `skill_name`, `acceptance`) are front matter, not
    body prose, because `_build_task_prompt` renders only the SKILL.md and the
    front-matter `description`/`command` and the body under the note's own "This body is
    documentation" notice reaches no run (#4830's clause-1 finding, measured the same
    day). The inertness half is deliberately conditional on `status`: the arming flip
    writes `next_run`, and one node owns the status field —
    `test_the_tool_quality_note_is_weekly_draft_and_ends_its_command_at_the_store`, whose
    #4844 update is that flip landing — and says so in its own failure text.
    """
    fm = _front_matter()
    # The pin guards a STATE, not the note's whole life: the clause-1 node above is the one
    # that owns `status`, and #4844 is the commit its failure text asked for when the
    # `first_arm_allowed` flip landed. An unconditional
    # `"next_run" not in fm` here would make that same flip read as a second, unrelated
    # regression in a node about inertness (finding), so the assertion is conditional on
    # the state it is about. What stays reddened is the fault: a note nobody has armed
    # yet carrying a due date — the backdated-record pattern autonomy.py refuses at
    # dispatch (#3630).
    assert fm["status"] in ("draft", "up_next"), (
        f"status is {fm['status']!r}: only draft (shipped) and up_next (armed by the "
        "owed flip) are states this file predicts")
    if fm["status"] == "draft":
        assert "next_run" not in fm, (
            f"next_run is {fm.get('next_run')!r} on a draft note: an unarmed note must "
            "carry no due date, and the arming flip is the only commit that may add one")

    # The fields that reach a run are front matter. `_build_task_prompt` renders only
    # the SKILL.md the slug names plus the front-matter `description`/`command`, so a
    # rule written below the body notice reaches no worker — #4830 measured the same
    # loader the day before this note was filed.
    for field in ("command", "skill_name", "acceptance", "description", "frequency"):
        assert field in fm, f"{field} is missing from front matter"

    text = _note().read_text(encoding="utf-8")
    body = text.split("\n---\n", 1)[1]
    marker = "**This body is documentation and the machine-written activity log"
    assert marker in body, (
        "the note carries no notice that its body is not an instruction channel — "
        "every other autonomy note does, for exactly this reason")
    assert "`--days`" in body and "TypeError" in body, (
        "the `--days` TypeError bug is not documented in the body")
