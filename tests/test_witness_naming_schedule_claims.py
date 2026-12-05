"""#4874: the schedule that runs the witness-naming report weekly, and the journal it appends.

`scripts/maintenance/witness_naming_report.py` shipped with no caller at all: scoped
`git grep witness_naming` on 2026-12-04 answered two prose mentions in
`scripts/automod/witness.py`, the module's own usage line, and nothing else — no state-dir
journal, no autonomy task file (`~/obsidian/autonomy/` topped out at id 114), no systemd
unit, no queue row. The report therefore reported to whoever remembered to type it. #4262's
owed-check run of 2026-12-01 ruled the fix is a WEEKLY schedule writing to the state dir
(weekly, not daily, because the count moves at single digits a month), and #4874 files it:
autonomy task 115 plus `skills/witness-naming-weekly-record/SKILL.md` on the vault, and
`scripts/maintenance/witness_naming_journal.py` here as the pipe's other end.

Where each clause of #4874 is pinned:

| clause | node |
|---|---|
| 1 the task file loads with the fields the scheduler dispatches on, and the command it carries | `test_task_115_loads_with_every_dispatch_field_and_pins_the_command_byte_for_byte` (live_vault) |
| 1 `validate_tasks.py` accepts the new file | `test_validate_tasks_accepts_the_new_task_file` (live_vault) |
| 2 one run appends exactly one row; a second run appends a second | `test_one_run_of_the_pinned_pipeline_appends_exactly_one_row` |
| 2 the row's figures are counts, and a run with nothing to append fails loudly | `test_the_journal_refuses_to_append_a_row_it_cannot_compose` |
| 3 the append is the job's, never the module's | `test_the_report_owns_no_write_so_the_job_pipes_into_a_second_module` |
| 3 the module's own no-writes guard stays green | `tests/test_witness_naming_report.py::test_the_report_writes_nothing_and_no_commit_door_imports_it`, plus `test_the_module_gains_no_write_path_and_no_record_flag` in that file |
| 1 the companion skill carries the same command and the same boundaries | `test_the_companion_skill_carries_the_command_and_the_writers_boundaries` (live_vault) |

The premise under clause 3 is stated by the one node here that needs no vault and no
subprocess: the report module is structurally report-only, so the append cannot live in it,
and the writer must not re-run the report either — the figures arrive on stdin. That is
what makes the pipe the single seam: `gate_to_land_lag.py` shipped a `--record` flag INSIDE
its module (and #2858 then filed the caller), and copying that shape into this one would
break the node that snapshots the whole vault tree around both `main()` calls.

Three nodes read the two vault files and carry `live_vault` (pytest.ini): the gate runs
`-m "not live_vault"` under an isolated HOME with no vault at all, so an unmarked node here
would be reading the developer's private files or failing for their absence. Each of them
FAILS rather than skips when the vault dir exists but the file does not: a schedule whose
task file vanished from the scheduler's glob is exactly the failure this series exists to
make visible, and it must not report green.
"""
from __future__ import annotations

import ast
import json
import shlex
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.paths import VAULT_ROOT

live_vault = pytest.mark.live_vault

REPO = Path(__file__).resolve().parents[1]
TASK_PATH = VAULT_ROOT / "autonomy" / "115-witness-naming-weekly-record.md"
SKILL_PATH = VAULT_ROOT / "skills" / "witness-naming-weekly-record" / "SKILL.md"
SKILL_SLUG = "witness-naming-weekly-record"

#: The journal's live path, named the way the task file and the skill must name it.
JOURNAL = "~/.local/state/lloyd-automod/witness-naming.jsonl"

REPORT_MODULE = "scripts.maintenance.witness_naming_report"
JOURNAL_MODULE = "scripts.maintenance.witness_naming_journal"
INTERPRETER = ".venvs/lloyd/bin/python"

#: The vault the live command must name. Absolute and spelled out, never derived from
#: `app.paths.VAULT_ROOT`, for the reason #4765 records for its sibling job: a worker tree
#: anchors the vault root inside the checkout, so a command that relies on the default reads
#: a COPY while the destination below stays the live series — a row of the wrong vault would
#: take this instant's slot and nothing downstream would notice.
LIVE_VAULT = "/home/alansrobotlab/obsidian"

#: The command clause 1 requires, byte for byte: the report at `--json`, piped to the
#: job-owned appender. One `cd`, two program invocations, no third.
PINNED_COMMAND = (f"cd ~/lloyd && {INTERPRETER} -m {REPORT_MODULE} --json "
                  f"--vault {LIVE_VAULT} | {INTERPRETER} -m {JOURNAL_MODULE}")

#: The four figures clause 2 names. `sidecars_indexed` is deliberately absent: it is the
#: intersection of `sidecars` with the index, recomputable from a live run, and a weekly
#: series gains nothing from a fifth column nobody asked for.
FIGURES = ("dated", "unstamped_stores", "unstamped_text", "sidecars")


# ──────────────────────────────────────────────────────────────────────────────
# The pipeline, run for real. No vault needed: the report is pointed at a throwaway
# git repo and the journal at a throwaway state dir, both substituted into the pinned
# command's own bytes (see `_sandboxed`).
# ──────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def artifact_vault(tmp_path):
    """A committed `backlog/data` with one unstamped store, one text artifact and one sidecar.

    Figures are deliberately non-zero and all DIFFERENT (dated 2, stores 1, text 1,
    sidecars 1 is not enough to tell the columns apart, so `dated` is 2 while the others
    are 1): a row that mapped every list to the same int would still pass a
    same-figure test.
    """
    v = tmp_path / "vault"
    d = v / "backlog" / "data"
    d.mkdir(parents=True)

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(v), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", *args],
                       capture_output=True, text=True, check=True)

    git("init", "-q")
    (v / ".gitignore").write_text("backlog/data/*.db-wal\nbacklog/data/*.db-shm\n")
    con = sqlite3.connect(d / "2026-01-02.7-store.db")
    con.execute("CREATE TABLE queue (id INTEGER)")   # no witness_meta: an unstamped store
    con.commit()
    con.close()
    (d / "2026-01-02.7-ledger.jsonl").write_text('{"a": 1}\n')
    git("add", "-A")
    git("commit", "-qm", "seed")
    (d / "2026-01-02.7-store.db-wal").write_bytes(b"")   # gitignored: sidecar by listdir
    return v


def _sandboxed(tmp_path: Path, vault: Path) -> str:
    """The pinned command, with its environment bindings rebound to the sandbox.

    Each substitution is an environment binding and nothing else, which is why the string
    is edited rather than rewritten: the pipeline, the two modules it names and the order of
    the pipe stay the task file's own bytes.

    * `cd ~/lloyd` → this checkout, so the run exercises the code under test and not the
      live tree the round has not promoted yet;
    * `.venvs/lloyd/bin/python` → `sys.executable`, because `.venvs/` is gitignored and so
      does not exist inside a worktree — the relative form is dead there;
    * a tmp `--state-dir` for the appender, added as its own flag rather than by editing a
      path out of a string that never spells it, so the live journal gains no test row;
    * the live vault path → a throwaway git repo, because a test may not read the vault a
      round is landing into. The live command names the vault absolutely and this substitution
      keeps that shape: it swaps the value, not the flag.
    """
    cmd = PINNED_COMMAND.replace("cd ~/lloyd", f"cd {shlex.quote(str(REPO))}")
    cmd = cmd.replace(INTERPRETER, shlex.quote(sys.executable))
    cmd = cmd.replace(LIVE_VAULT, str(vault))
    return cmd + f" --state-dir {shlex.quote(str(tmp_path / 'state'))}"


def _run(cmd: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", cmd], input=stdin, capture_output=True,
                          text=True, timeout=120)


def test_one_run_of_the_pinned_pipeline_appends_exactly_one_row(tmp_path, artifact_vault):
    """Clause 2: one run → one row; a second run → a second row, not a rewritten file.

    The row is compared as a whole dict, so a fifth key, a missing figure or a path list
    where a count belongs all fail here. `ts` is checked apart because it moves: it must
    carry a UTC offset, never a naive local stamp — a naive stamp in a machine-facing
    payload is read as UTC by every later reader.
    """
    state = tmp_path / "state"
    journal = state / "witness-naming.jsonl"
    cmd = _sandboxed(tmp_path, artifact_vault)

    first = _run(cmd)
    assert first.returncode == 0, f"{first.returncode}\n{first.stdout}\n{first.stderr}"
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, f"one run must append exactly one row: {lines!r}"
    row = json.loads(lines[0])
    assert row["dated"] == 2 and row["unstamped_stores"] == 1 and \
        row["unstamped_text"] == 1 and row["sidecars"] == 1, row
    assert set(row) == set(FIGURES) | {"ts"}, f"row keys drifted from clause 2: {sorted(row)}"
    assert "backlog/data" not in lines[0], "the row carries paths where clause 2 wants counts"
    ts = datetime.fromisoformat(row["ts"])
    assert ts.tzinfo is not None and ts.utcoffset() == timedelta(0), (
        f"`ts` is {row['ts']!r}: not a UTC-offset-bearing instant")

    assert "recorded →" in first.stdout, first.stdout
    second = _run(cmd)
    assert second.returncode == 0, second.stderr
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2, f"a second run must APPEND, not replace: {lines!r}"
    assert json.loads(lines[1])["unstamped_text"] == 1
    assert state.is_dir()


def test_the_journal_refuses_to_append_a_row_it_cannot_compose(tmp_path, artifact_vault):
    """Clause 2's other half, and the reason a silent week cannot happen.

    A job that fires once a week is invisible for a week, so the appender must fail LOUDLY
    rather than write a zero row or nothing at all: empty stdin (the report died before it
    printed) and the human rendering (someone dropped `--json`) both exit non-zero and
    leave the journal untouched.
    """
    state = tmp_path / "state"
    journal = state / "witness-naming.jsonl"
    writer = (f"{shlex.quote(sys.executable)} -m {JOURNAL_MODULE} "
              f"--state-dir {shlex.quote(str(state))}")

    for bad in ("", "{ not json", "2 dated non-.md artifacts committed under backlog/data."):
        r = _run(writer, stdin=bad)
        assert r.returncode != 0, f"stdin {bad!r} exited 0 — a week could pass unnoticed"
        assert not journal.exists(), f"stdin {bad!r} left a row behind"

    good = _run(_sandboxed(tmp_path, artifact_vault))
    assert good.returncode == 0, good.stderr
    assert journal.exists() and len(journal.read_text().splitlines()) == 1


def test_the_report_owns_no_write_so_the_job_pipes_into_a_second_module():
    """Clause 3's premise, pinned against this repo alone — no vault, no subprocess.

    Three facts make the pipe the only seam, and each has a failure mode the others do not:
    the report module gains neither a write nor a `--record` flag (so the vault-tree
    snapshot node stays meaningful); the report never imports the appender (so no caller
    can reach the write by importing the report); and the appender never imports the report
    (so the figures in the row are the ones the report PRINTED, not a second reading the
    writer recomputed at a different moment).
    """
    report_src = (REPO / "scripts" / "maintenance" / "witness_naming_report.py").read_text(
        encoding="utf-8")
    assert "--record" not in report_src, (
        "the report grew the flag #4262's no-writes ruling keeps out of it; the append "
        "belongs to the job — see scripts/maintenance/witness_naming_journal.py")
    assert JOURNAL_MODULE not in report_src, "the report now reaches for the writer itself"

    journal_path = REPO / "scripts" / "maintenance" / "witness_naming_journal.py"
    assert journal_path.exists(), (
        f"{JOURNAL_MODULE} is gone, so the pinned pipeline has no second end and the "
        f"weekly job appends nothing")
    journal_src = journal_path.read_text(encoding="utf-8")
    imports = [a.name for node in ast.walk(ast.parse(journal_src))
               if isinstance(node, ast.Import) for a in node.names]
    imports += [node.module or "" for node in ast.walk(ast.parse(journal_src))
                if isinstance(node, ast.ImportFrom)]
    assert not [m for m in imports if "witness_naming_report" in m], (
        f"the appender imports the report ({imports}), so the row's figures are a second "
        f"reading instead of the stdin bytes the report printed")
    assert "--vault" not in journal_src, (
        "the appender takes a vault path, which is the report's job, not the writer's")


# ──────────────────────────────────────────────────────────────────────────────
# The two vault bytes the schedule is actually made of. Read through the scheduler's
# own parser and the linter that guards it, never through a local regex.
# ──────────────────────────────────────────────────────────────────────────────
def _task() -> dict:
    """Task 115 through `app.autonomy._parse_task_file` — the reader that dispatches."""
    from app.autonomy import _parse_task_file

    if not TASK_PATH.parent.is_dir():
        pytest.skip(f"no vault autonomy dir at {TASK_PATH.parent}")
    assert TASK_PATH.exists(), (
        f"{TASK_PATH.name} is gone from {TASK_PATH.parent}: the job has left the "
        f"scheduler's glob again, and `witness_naming_report` has no caller — the exact "
        f"absence #4874 was filed for")
    task = _parse_task_file(TASK_PATH)
    assert task is not None, f"{TASK_PATH.name} did not parse at all"
    assert not task.get("_yaml_broken"), (
        f"{TASK_PATH.name} came back degraded (`_yaml_broken`): the regex fallback "
        f"recovers scalars but not a nested block, so the run would be dispatched with "
        f"no objective_checks and nothing downstream would notice")
    return task


@live_vault
def test_task_115_loads_with_every_dispatch_field_and_pins_the_command_byte_for_byte():
    """Clause 1: the fields the scheduler dispatches on, and the command clause 2 runs.

    `command` is asserted equal, not contained: a run that appends a flag, a second pipe
    stage or a redirect to the pinned string composes a different row, and the exit code
    still says 0. `frequency: weekly` is asserted with `runs_per_day` ABSENT because
    `_frequency_interval_seconds` (`app/autonomy.py`) divides 86400 by `runs_per_day`
    FIRST and ignores the word beside it — which is how #30 ran three times a day for 47
    days while declaring `daily` (#2445).
    """
    task = _task()
    assert task.get("id") == 115, f"id is {task.get('id')!r}, not 115"
    assert task.get("frequency") == "weekly", f"frequency is {task.get('frequency')!r}"
    assert not task.get("runs_per_day"), (
        f"runs_per_day is {task.get('runs_per_day')!r}: it overrides `frequency: weekly` "
        f"in _frequency_interval_seconds, so this job would not run weekly")
    assert task.get("agent_id") == "worker", f"agent_id is {task.get('agent_id')!r}"
    assert task.get("model") == "primary", f"model is {task.get('model')!r}"
    assert task.get("skill_name") == SKILL_SLUG, (
        f"skill_name is {task.get('skill_name')!r}: the run's prompt is built from the "
        f"SKILL.md it names, and with no skill_name at all the scheduler skips the task "
        f"and says it will NEVER run (app/autonomy.py)")
    assert (task.get("next_run") or "").strip(), "next_run is unset — nothing schedules it"
    assert task.get("status") in ("draft", "up_next"), (
        f"status is {task.get('status')!r}: `draft` is the file as an unattended round "
        f"lands it (the #724 rail refuses a create that is dispatchable on landing) and "
        f"`up_next` is the first arm `policy.first_arm_allowed` lets the same round "
        f"commit; anything else — `paused`, or no status — means the job is dark, since "
        f"DISPATCH_STOPPING_STATUSES holds both `draft` and `paused`")
    assert task.get("command") == PINNED_COMMAND, (
        "the front-matter command is not the pipeline this file executes:\n"
        f"  task:  {task.get('command')!r}\n  pinned: {PINNED_COMMAND!r}")
    # The vault is named absolutely for the reason #4765 records about its sibling job: a
    # worker tree anchors `app.paths.VAULT_ROOT` INSIDE the checkout it was copied into, so a
    # command leaning on the report's default would read a copy while the journal's default
    # destination stays the live series. The row would then carry a copy's counts under a real
    # timestamp, and nothing downstream could tell. `LIVE_VAULT` is a literal, so a default
    # that resolves elsewhere can never make this assertion pass by accident.
    assert f"--vault {LIVE_VAULT}" in task.get("command", ""), (
        "the command lost its absolute `--vault`: in a worker tree the report's default "
        "vault is the checkout's own copy, and the appended row would still land in the "
        "live series")
    low = str(task.get("description", "")).lower()
    assert JOURNAL.split("/")[-1] in low, (
        "the description must name the journal by filename — it is the only artefact the "
        "run can verify it produced")
    assert "append" in low, "the description must say the row is appended"


@live_vault
def test_validate_tasks_accepts_the_new_task_file():
    """Clause 1: the linter that catches a task file the scheduler would silently drop.

    Run over the REAL autonomy dir, because that is the corpus the scheduler globs and the
    checks worth passing are the cross-file ones — one id naming two jobs (#3730), a
    `frequency:` outside the interval map (#815), a `skill_name` resolving to no SKILL.md.
    Exit 0 is the whole assertion; the output is quoted on failure so a red here says which
    file the linter is complaining about, and this file's own name in that output is the
    only acceptable answer.
    """
    r = subprocess.run([sys.executable, "scripts/autonomy/validate_tasks.py"],
                       cwd=REPO, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, (
        f"validate_tasks exited {r.returncode}:\n{r.stdout}\n{r.stderr}")
    assert TASK_PATH.name not in r.stdout, (
        f"the linter names {TASK_PATH.name} even at exit 0:\n{r.stdout}")


@live_vault
def test_the_companion_skill_carries_the_command_and_the_writers_boundaries():
    """Clause 1's second vault byte: the protocol the run is actually handed.

    `_build_task_prompt` renders the SKILL.md the task names, so this file — not the task
    body, which the same function never delivers — is where the run reads its limits. The
    command and journal path are compared against the constants this file executes, which
    is what keeps the three copies (task front matter, SKILL.md, these tests) from drifting
    apart by one flag.
    """
    if not SKILL_PATH.parent.parent.is_dir():
        pytest.skip(f"no vault skills dir at {SKILL_PATH.parent.parent}")
    assert SKILL_PATH.exists(), (
        f"{SKILL_PATH} is gone: task 115 names skill {SKILL_SLUG!r} and dispatch fails "
        f"the run outright with 'Skill not found'")
    assert SKILL_PATH.parent.name == SKILL_SLUG
    skill = SKILL_PATH.read_text(encoding="utf-8")
    front = skill.split("---")[1]
    assert f"name: {SKILL_SLUG}" in front, "the SKILL.md front matter lost its `name:`"
    assert PINNED_COMMAND in skill, (
        f"the skill no longer carries the pipeline byte for byte:\n  {PINNED_COMMAND}")
    assert JOURNAL in skill, f"the skill must name the artefact {JOURNAL}"
    assert "recorded →" in skill, (
        "the skill must name the append's own receipt line, or a run cannot tell an "
        "appended row from a report that printed and wrote nothing")
    for banned in ("never edit", "--record"):
        assert banned in skill, f"the skill stopped naming {banned!r}, so a run can try it"
    assert "secondary tally" in skill or "store arm" in skill, (
        "the skill must say which figure IS the report, or a weekly run reports the text "
        "tally as if it were the debt #4262 ruled it is not")
