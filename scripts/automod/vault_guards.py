"""#2036: does a vault land's prose still agree with the code tree it describes?

A `mixed`-surface item can land its VAULT half alone. When that prose states a
count over the code — #1975 moved `skills/retention-sweep/SKILL.md` and
`autonomy/79-retention-sweep.md` from twelve stores to thirteen while
`scripts/groundskeeper/retention-sweep.py` still printed twelve store lines —
every live-tree guard that reads the vault starts demanding code that has not
landed, and `main` is red for every later round's base probe. Nothing on the
landing route can see it: the code gate's diff never contains the vault, and
`review.grade_vault` abstains for any surface that is not `vault`
(`scripts/automod/review.py:1483` returns `("skipped", "surface is mixed, not
vault: the clauses are graded at the code gate", [])`). Each rung is blind to
exactly the half it does not own.

The check that closes this cannot be a registry of prose claims to verify. Stated
claims are an open set — any skill sentence can state a count, a flag list, a
section count — and #1734 and #1835 are both on record with a *guard's own* count
going stale, so a hand-copied list of claims rots exactly like the prose it was
supposed to police. What IS enumerable from the other side is the set of things a
vault land can break by stating something: **the guards in the default test
selection that can read the vault**. If a stated count disagrees with the tree,
one of those nodes fails — that is what a guard is. So this module asks the tree
directly: run that selection against the vault as proposed, run it again against
the same vault with only this land's paths put back to their pre-land bytes, and
refuse on any node that fails only against the proposal.

**The delta is the whole design, not an optimisation.** `main` is red as often as
not, and the gate's own `tests` rung passes a round whose failures all predate it
(`pre_existing_failures`, the same delta principle as pyflakes and tsc). Refusing
on *any* red guard would hold every vault landing hostage to a red tree that this
land did not cause, and `tests/test_retention_sweep.py` is red right now for
exactly that reason (#1975's unlanded code half). A land is refused only for a
node that passes against the
vault before it and fails against the vault after it: the land that turned a green
tree red, which is the land this item is about. The cost of the narrower rule is
that a prose land onto an already-red count is waved through; the cost of the
wider one is that the vault route stops working.

The proposed run goes out on pytest-xdist, on the gate's own worker count
(#2044), because the selection it runs is 370 files — measured 2026-12-08 by
`guard_selection()` on this checkout, against the 196 the budget calibration below
still quotes — that cost several times this budget serially. Parallelism is a second
thing to get right, not a free speedup:
eight workers make load, so a node that fails there is re-asked serially against
the SAME vault — the proposed one — before it is allowed to refuse anything. Since
#5009 that serial re-ask is drawn over the failing NODE ids themselves, not over the
files that contain them (the first draw node by node, the draw after it over their
WHOLE FILES as #2283's witness), and
only a node that loses EVERY one of those `PROPOSED_DRAWS` draws goes on to the
pre-land baseline, which is itself drawn `BASELINE_DRAWS` times. #2283 is why one
draw of one side is not evidence: four lands were refused on a single lost draw of
two nodes whose whole world is `tmp_path`, over a file no test in the tree reads.
Each of those serial draws gets an equal share of what is left of the probe budget
(`_draw_allowance`) rather than all of it, so a draw that cannot finish cannot spend
the room the draw still owed needs (#2521); the side's total stays capped by the
budget, because the shares sum to what was left.
A node that loses the pre-land draws too is the box rather than the land, and is
ledgered as `pre_existing`. Where xdist cannot be had the answer is a `skipped`
that says so, never the serial run that would spend the budget to report nothing.

Failure to judge is never reported as agreement, and never as a refusal either:
an unbuildable probe, a timed-out run, or a selection that collected nothing
returns `state="skipped"` with the reason in `reason`, and `land()` writes that
into the `vault_land` row beside the pass and the refusal alike. A probe outage
must not be worse than the grader outage two lines above it in `land()`, which
also proceeds — but unlike the reviewer's abstention this one carries its
denominator (`candidate.ran`), so "the check ran nothing" is distinguishable from
"the check found nothing" in the ledger, which is the failure #1691 and the
zero-denominator rule are both about. And a probe that never launched a run does
not carry a zeroed-out `candidate` pretending to be a result: the block is absent,
which is its own statement that nothing ran.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from scripts.automod import state as S
from scripts.automod import worktree as W

#: The checkout whose guards run. `~/lloyd` in the running system — this module
#: is imported from the live tree by the landing route — and a test points it at
#: a throwaway checkout of its own.
DEFAULT_LIVE_ROOT = Path(__file__).resolve().parent.parent.parent

#: A test file can only be moved by a vault land if it can name the vault. These
#: are the spellings that resolve one: `vault_root()` (`app/data_root.py:183`,
#: which is what the two #1975 guards call, and which honours `LLOYD_VAULT_ROOT`
#: — the same knob `app/data_root.py:191-194` documents for "a round exercising
#: it against a copy"), the `VAULT_ROOT`/`LLOYD_VAULT*` environment names, and a
#: literal `obsidian` path. Deliberately an over-approximation: a file that names
#: a root and then monkeypatches its own copy costs a second of probe time, while
#: a file an under-approximation missed is a guard this check silently does not
#: have. A guard that reaches the vault by a spelling not in here is invisible to
#: the selection — the honest scope of this check, and the reason the tokens are
#: here rather than in a config file a caller can empty.
VAULT_ROOT_TOKENS: tuple[str, ...] = (
    "vault_root(", "VAULT_ROOT", "LLOYD_VAULT", "obsidian",
)

#: Set on every probe child, and honoured by `agreement` itself: a landing
#: inside a probe run must not start a second one. `tests/conftest.py` sets it
#: for the whole suite, which is what keeps the ~70 s subprocess off every
#: `land()` the suite calls — and it is the nesting rule, not an off switch: the
#: production backend never sets it, so every real landing is probed.
NESTING_ENV = "LLOYD_VAULT_GUARD_PROBE"

#: What `_run_selection` strips from the environment it hands its child, on top of
#: the identity it sets. The three `PYTEST_XDIST_*` names are the whole set pytest-xdist
#: writes into a worker (`xdist/remote.py:416-418` at 3.8.0), plus pytest core's
#: `PYTEST_CURRENT_TEST`, which names the test the OUTER run is executing.
#:
#: #2044 found this by being unable to test itself: the probe is armed and re-asked
#: from inside a pytest run, and the suite runs on 8 xdist workers, so the worker that
#: happened to be running the probe leaked `PYTEST_XDIST_WORKER=gw3` into a child the
#: probe had asked to run SERIALLY — which made the serial re-ask of a parallel failure
#: inherit the parallel flake it exists to clear. Strip the outer run's identity, and
#: the only parallelism a probe child can see is the `-n` this module put on its own
#: command line.
PYTEST_CHILD_ENV_DROP = ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT",
                         "PYTEST_XDIST_TESTRUNUID", "PYTEST_CURRENT_TEST")

#: The fallback WORKING budget: both pytest runs together, not either run on its
#: own (`_deadline` below). It was the whole probe — queue for the gate's tests lock
#: included — until #2743 moved the queue onto its own ceiling
#: (`probe_queue_ceiling()`, ON TOP of this figure; #4408 made that ceiling a FLOOR),
#: because charging the wait to the runs is what turned 25 real probes into
#: non-answers. Restated on
#: 2026-10-02 because the figure it was calibrated on was wrong: the comment
#: cited "453 nodes in 65 s", but the selection measured from a detached
#: worktree at `405efe57` with the gate's own mark expr is **196 files, 7,065
#: nodes collected (141 deselected), 32.81 s to COLLECT alone**
#: (`guard_selection` + `pytest --collect-only`, exit 0). Whether that fits a
#: land budget at all — raise it, or run the probe on the installed
#: `pytest-xdist` the way `gate.py` runs its own rung — is the ruling #2042's
#: owed-check job owns, not this constant; what this constant owns is that a
#: probe which exceeds it is a non-answer, never a verdict.
#:
#: The xdist half of that ruling is what #2044 landed below: the proposed-vault
#: run now goes out on `pytest-xdist` with the gate's own worker count, so this
#: budget is no longer charged against a serial run it cannot hold. The number
#: is untouched, and so is the other half of the ruling — whether ~300 s is the
#: right ceiling once the run is parallel is still the owed-check job's, read off
#: `candidate.seconds` beside `lock_wait_s` on the next real `vault_land` row.
PROBE_TIMEOUT_SECONDS = 300.0

#: What the selection costs when nothing runs it in parallel: ~735 s for the 196
#: files / ~7,000 nodes it is in production. The figure is #2044's, read off a
#: serial run's own progress line (`[34%]` of the selection at 250 s), and the
#: triage that re-confirmed this item on 2026-10-02 did NOT re-run that 735 s
#: probe, so treat it as a claim and not a fresh measurement. What was measured
#: on this box is the corroborating one: `gate.py:1792-1796` records the gate's
#: own ~5,900-node suite at ~600 s serially (and ~76 s on 8 xdist workers) on
#: this 32-core machine, and this selection is larger than that suite, so the
#: two agree on the order of magnitude without one being the other's number.
#: A named constant rather than a figure inside a sentence, because it is the
#: whole reason for the skip rule in `_parallel_workers`: a serial probe of this
#: selection is not a slow answer, it is a guaranteed non-answer at more than
#: twice this budget — which is exactly what the five `state="skipped" ran=0
#: "timed out after 300s"` rows in the promotion ledger were (all five re-read
#: out of `~/.local/state/lloyd-automod/promotions.jsonl` on 2026-10-02), and
#: why running it serially anyway is worse than saying so up front.
SERIAL_SELECTION_COST_S = 735.0

#: A run started with less than this much of the budget left cannot report
#: anything, and a subprocess killed while importing pytest is a worse
#: non-answer than one that says so up front.
MIN_RUN_SECONDS = 5.0


def _draw_allowance(left_s: float, draws_owed: int) -> float:
    """What ONE serial draw may take while `draws_owed` draws of its side are owed.

    #2521. Every serial draw used to be handed the whole unspent probe budget, and a
    draw that needed more than what is left therefore spent all of it, reported
    `ran: 0`, and left nothing for the draw still owed — the 2026-10-07T03:54:53Z and
    17:15:16Z rows each drove one re-ask across 135 and 121 nodes to `-0.0s left` and
    answered "could not be attributed" without ever starting the second draw. Splitting
    what is left evenly across the draws still owed is what makes the second one
    launchable: the first can no longer eat its room. The side's total cost is
    unchanged, because the shares sum to `left_s` exactly — this moves *when* the
    budget may be spent, and never *how much* of it a probe may spend.

    An equal share, not a multiple of the measured per-draw cost `probe_budget`
    derives: the serial draws recorded in the window #2521's triage read cost 1.3-32.3 s,
    so any cap fitted to them (~48 s at x1.5 headroom) sits below what the wide re-asks
    that actually ran out of budget were doing (135 and 121 nodes), and would guarantee
    `ran: 0` on exactly the case it was meant to rescue. A share of the real remainder
    costs nothing to measure and never asks a draw to fit a figure it was not sized for.
    """
    return max(float(left_s), 0.0) / max(int(draws_owed), 1)


def guard_selection(tree: Path) -> list[str]:
    """Repo-relative `tests/**/test_*.py` files that can read the vault.

    Reads the tree it is handed and nothing else, so a round's own checkout and
    the live one give different answers only if their tests differ.
    """
    tests = Path(tree) / "tests"
    if not tests.is_dir():
        return []
    out: list[str] = []
    for f in sorted(tests.rglob("test_*.py")):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(tok in text for tok in VAULT_ROOT_TOKENS):
            out.append(f.relative_to(tree).as_posix())
    return out


def _gate_tools():
    """The gate's own mark expression and summary parsers.

    Imported lazily and shared, not restated. `TESTS_MARK_EXPR` is the selection
    that has to stay red — re-typing it here would be a second source of truth
    for the one string the item names, and the two retention guards are in every
    base probe precisely *because* it is byte-identical to it. The parsers are
    shared for the same reason: a second reader of pytest's summary line is a
    second way to count the denominator wrong.
    """
    from scripts.automod.gate import (TESTS_MARK_EXPR, _failed_node_ids,
                                      _parse_pytest_summary)
    return TESTS_MARK_EXPR, _failed_node_ids, _parse_pytest_summary


def _tests_lock():
    """The lock the gate's `tests` rung holds, and how long the gate queues for it.

    Read from the two modules that own them — `state.GATE_TESTS_LOCK_PATH`, the
    path `gate.py:1251` acquires for its `tests` rung, and `gate.Gate.SERIAL_MAX_WAIT`,
    the same ceiling that rung waits — rather than restated here, for the reason
    `_gate_tools` gives for the mark expr: a second copy of the string or the
    number is a second source of truth, and the two drift. The `Gate` import is
    lazy for the reason `_gate_tools` gives for its own: `gate.py` pulls in the
    canary, spec and vet modules, and this module is imported by the landing route
    inside the running backend.
    """
    from scripts.automod.gate import Gate
    return S.GATE_TESTS_LOCK_PATH, Gate.SERIAL_MAX_WAIT


def _parallel_retry_max_files() -> int:
    """How many failing files a parallel failure may name and still be re-asked.

    `Gate.PARALLEL_RETRY_MAX_FILES` read from the class that owns it, for the
    reason `_tests_lock` gives for `SERIAL_MAX_WAIT`. What to do once the set is
    bigger than that is NOT shared: `gate.py:1851` answers it by re-running the
    whole suite serially, and for this probe the whole selection run serially is
    the ~`SERIAL_SELECTION_COST_S` s run that cannot fit this budget — so the
    bigger-than-that answer here is the non-answer it already is (`agreement`'s
    "could not attribute"), never the serial re-run.
    """
    from scripts.automod.gate import Gate
    return Gate.PARALLEL_RETRY_MAX_FILES


def _parallel_workers(python: Path) -> tuple[int, str]:
    """`(workers, why_serial)` for the probe's proposed-vault run.

    #2044: the selection is 196 files / ~7,074 nodes and costs
    ~`SERIAL_SELECTION_COST_S` s run serially against a `PROBE_TIMEOUT_SECONDS`
    budget that is also charged for the lock queue, so a serial probe of it has
    never once reached a verdict — all five real `vault_land` rows with a
    `candidate` block are `ran=0` and `"timed out after 300s"`. The gate stopped
    paying that cost on its own rung by running the suite on xdist (~600 s
    serial → ~76 s on 8 workers, `gate.py:1792-1796`); this reads the same two
    facts the gate reads, through the gate's own accessors, so the probe and the
    rung that holds the same lock agree on the worker count rather than each
    keeping a copy of a config key.

    `why_serial` is non-empty exactly when the answer is serial: `test_workers`
    ≤ 1, or the interpreter that will launch the child failing `import xdist` the
    way `gate.py:1781` probes it for its own venv — a candidate venv, a fresh
    clone and a box that never installed pytest-xdist all differ, and here a
    serial run is not a degraded answer but a guaranteed timeout, which is why
    the caller reports instead of running.
    """
    from scripts.automod.gate import _gate_cfg
    try:
        n = int(_gate_cfg("test_workers", 1) or 1)
    except (TypeError, ValueError):
        n = 1
    if n <= 1:
        return 1, (f"automod.gate.test_workers is {n}, so even the gate runs its "
                   f"own suite on one worker")
    try:
        probe = subprocess.run([str(python), "-c", "import xdist"],
                               capture_output=True, text=True, timeout=60,
                               check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"pytest-xdist could not be probed in the probe's interpreter: {exc}"
    if probe.returncode != 0:
        err = str(probe.stderr or "").strip().splitlines()
        return 1, ("pytest-xdist is not importable in the interpreter the probe "
                   f"would launch its child with (rc={probe.returncode}"
                   f"{': ' + err[-1][:120] if err else ''})")
    return n, ""


def _failing_files(node_ids: list[str]) -> list[str]:
    """The distinct files the failing node ids live in, in first-seen order.

    One helper for both re-asks below (the serial re-ask over the proposed vault
    and the pre-land run) because both hand pytest back a command line, and a
    second way to split a node id is a second way to name a file that is not the
    one that failed.

    An id whose file part is empty contributes nothing: a re-ask cannot name such
    a file on a command line, and `agreement` has to be able to tell "this failure
    set names no file" from one that does — the gate's `gate.py:1851` reads that
    same emptiness as "not load, something broke", and here it is the
    could-not-attribute non-answer.
    """
    out: list[str] = []
    for nid in node_ids:
        f = nid.split("::", 1)[0]
        if f and f not in out:
            out.append(f)
    return out


#: How wide a failure set the re-ask may still be drawn node by node (#5009).
#:
#: Measured off every `vault_land` row in `~/.local/state/lloyd-automod/promotions.jsonl`
#: that carries a `guards` dict and a completed candidate run (163 rows read 2026-12-08):
#: the 90th percentile of `candidate.failed` is **84** and the modal value 74-78 — the
#: store-37 row #5009 cites is 84 — while the maximum is **12,503**, which is not a
#: disagreement at all but a run that broke. 400 sits ~5x over the p90, so every failure
#: set this box has ever produced on a real land stays node-scoped, and a set past it is
#: the broken-tree family the node path was never meant to adjudicate.
#:
#: This cap does NOT replace `Gate.PARALLEL_RETRY_MAX_FILES`. That ceiling is still
#: checked on the failure set's file count whatever scope the re-ask takes, because what it
#: bounds is the file-scope witness that follows the node draw — #2283's, un-narrowed — and
#: a set naming 41 files cannot fit that draw however cheaply the first one is asked (the
#: 12,503-node broken-tree family is the same case at scale). What the cap adds is a bound
#: on the command line itself: pytest takes one argument per failing node, and a
#: 12,503-argument invocation is not an adjudication of anything. Past it the re-ask falls
#: back to file scope, and the direction is the safe one: a file-scoped draw re-runs MORE
#: than the node ids do, so a node the cap pushed back can only be dismissed more easily,
#: never refused more easily.
RE_ASK_MAX_NODES = 400


def _node_targets(node_ids: list[str]) -> list[str]:
    """The re-ask's command line: the failing ids themselves, in first-seen order (#5009).

    #5009's clause 1. The re-ask used to be launched over `_failing_files(cand["failed"])`
    — the 84 failing nodes of the store-37 row collapsed into 22 WHOLE files and re-run
    serially, twice, on the scraps of budget the candidate draw left (~135 s each). Whole
    files is why those draws never finished and why all 185 landed rows say `skipped`:
    the probe's most expensive step was re-running thousands of nodes to ask about
    dozens. The ids the parallel run already reported are the question, so they go on the
    command line as they came back: `tests/test_x.py::test_y`.

    An id with no `::` part survives as itself, and that IS the file-scoped fallback: the
    gate's `_failed_node_ids` also returns bare `ERROR tests/test_x.py` lines for a file
    that could not be collected, and pytest takes a bare path as "run that file". Nothing
    is dropped by this function except an id whose file part is empty, which names
    nothing a command line can run — and `agreement` reads an EMPTY return as "this
    failure set names nothing re-askable" and answers with the could-not-attribute
    non-answer, exactly as `_failing_files`'s emptiness does today.
    """
    out: list[str] = []
    for nid in node_ids:
        nid = str(nid or "").strip()
        if nid.split("::", 1)[0] and nid not in out:
            out.append(nid)
    return out


def _wait_for_tests_slot(max_wait_s: float | None = None,
                         ledger: Path | None = None) -> tuple:
    """Take the gate's tests-rung lock; `(lock, seconds waited)`.

    The queue is capped by `probe_queue_ceiling()` — `min(max(PROBE_QUEUE_MAX_WAIT_S,
    H), Gate.SERIAL_MAX_WAIT)`, H the longest hold a probe measured on its own rows
    (`measured_tests_lock_hold`) — and by nothing else. It used to be capped by the
    probe's unspent run budget too — the parameter was named `remaining` — and that
    one cap is what #2743 removes: charging the wait to the runs made the wait the
    reason probes reached no verdict, until the child that finally started was launched
    "given 0s". A long wait now costs the LAND (`probe_wall_bound`) and nothing of the
    RUNS; the gate's own ceiling stays because a land that out-queues a gate is a
    request left hanging longer than any rung that gates the code half.

    `max_wait_s` exists for a caller that wants a shorter queue than the ceiling; it
    can narrow the bound and cannot widen it. `state.LockHeld` after the bound is the
    caller's signal that it could not judge — never a reason to run anyway, which is
    the contention #2042 names: three probes each spent their whole 300 s competing
    with a gate `tests` rung holding this same lock, the collision #4408 sized this
    queue against. A caller that loses still times its own wait (see `agreement`),
    so giving up on the queue is never recorded as a wait of zero.
    """
    path, _serial_max = _tests_lock()
    ceiling = probe_queue_ceiling(max_wait_s, ledger)
    lock = S.Lock(path, owner=f"vault-probe pid={os.getpid()}")
    started = time.time()
    lock.acquire_wait(max(0.0, ceiling), poll=PROBE_LOCK_POLL_S)
    return lock, _queued_seconds(time.time() - started)


def _copy_vault(dest: Path, live_vault: Path) -> str | None:
    """A whole-copy mirror of the live vault, or the reason there is none.

    Called twice per probe: once for the run against the vault as proposed, once
    for the run against it with this land's paths put back. Neither run is ever
    handed `~/obsidian` itself.

    `--reflink=auto` so the 173 MiB tree costs 0.4 s on btrfs and degrades to an
    ordinary copy anywhere else. A copy and not a link farm: hardlinks and
    symlinks both write *through* to `~/obsidian`, and a probe that mutates its
    vault — the retention sweep's `--apply` nodes do exactly that — would then be
    editing the live tree, which is the one thing this route may not do to a
    tree it is only judging.
    """
    dest.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["cp", "-a", "--reflink=auto", f"{live_vault}/.", str(dest)],
                       capture_output=True, text=True, check=False)
    if r.returncode != 0:
        return f"vault copy failed: {r.stderr.strip()[:200]}"
    return None


#: Identity stamped on a probe mirror's proposal commit. The mirror is a scratch tree
#: that dies with the probe's scratch directory, so this is a label and not an
#: attribution — and passing it on the command line is what lets the commit happen at
#: all under a HOME with no git identity configured.
PROBE_GIT_IDENTITY = ("lloyd-vault-probe", "vault-probe@localhost")


def commit_proposal(mirror: Path, paths: list[str], message: str) -> dict:
    """Put a proposal into a vault mirror as a real commit, or say why it could not.

    The probe's A/B has always compared *bytes*, and for most guards that is the whole
    question. It is not the whole question for a guard that reads the vault's HISTORY:
    `tests/test_measured_in_lloyd_pointer.py::_heading_write` asks which commit changed
    how many times `## Measured in Lloyd` appears in a note, and a mirror laid down by
    `cp -a` has a HEAD that predates the proposal by construction. The route was asking
    that child for evidence only the commit it had not yet made could produce, so the
    first-ever section in any note — the outcome the convention exists to produce —
    failed on the proposed side, passed on the pre-land side, and the land was refused
    (#3366, ledgered `2026-10-26T07:59:25Z`). That is the #1752/#1753 class: a probe
    whose only green path is an operation the route refuses to perform before judging.

    So the proposed mirror carries the proposal as the commit it is about to become,
    before any selection runs. Only the PROPOSED mirror: `baseline_vault` copies the
    live vault and puts these paths back, so the pre-land side never sees this commit
    and an edit that genuinely breaks a guard still reads fails-after/passes-before.

    Exactly `paths` are staged — the same pathspec `land()` hands its own `git add` —
    so the mirror's other dirt, which is every other writer's, stays out of the commit.
    `message` is the land's own message, and it is load-bearing rather than cosmetic:
    `_retro_fit` decides a section's origin by intersecting the item numbers in the
    commit message with the ones the section cites, so a message naming nothing leaves
    the intersection empty and the sweep is refused exactly as it was before.

    A failure is returned, never raised, and the caller turns it into a `skipped`:
    #2036's standing rule is that a probe which cannot judge does not refuse a land.
    What it must never do is answer `checked` on a mirror it could not build.
    """
    out = {"ok": True, "sha": "", "reason": ""}
    if not paths:
        out["reason"] = "no paths declared"
        return out
    # A copied `.git/index.lock` is some other writer's in-flight index operation on the
    # live tree, mirrored as a plain file. Git in the mirror would refuse to touch its
    # own index while it sits there, and in a scratch copy it means nothing.
    (mirror / ".git" / "index.lock").unlink(missing_ok=True)
    add = subprocess.run(["git", "-C", str(mirror), "add", "-A", "--", *paths],
                         capture_output=True, text=True, check=False)
    if add.returncode != 0:
        out.update(ok=False, reason=f"git add: {(add.stdout + add.stderr).strip()[:200]}")
        return out
    name, email = PROBE_GIT_IDENTITY
    # `--allow-empty`: a proposal whose bytes equal HEAD stages nothing, and the mirror
    # still has to carry a commit whose message names the item, or the commit the route
    # is about to make is not the commit the child was shown. `git log -S` fires on a
    # change of count, so an empty commit is never the one a provenance probe finds.
    commit = subprocess.run(
        ["git", "-C", str(mirror), "-c", f"user.name={name}",
         "-c", f"user.email={email}", "-c", "commit.gpgsign=false",
         "commit", "-q", "--no-verify", "--allow-empty",
         "-m", message.strip() or "vault land (probe mirror)"],
        capture_output=True, text=True, check=False)
    if commit.returncode != 0:
        out.update(ok=False,
                   reason=f"git commit: {(commit.stdout + commit.stderr).strip()[:200]}")
        return out
    sha = subprocess.run(["git", "-C", str(mirror), "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=False)
    out["sha"] = sha.stdout.strip() if sha.returncode == 0 else ""
    return out


#: The one name in a probe child's home that is NOT carried across from the real
#: one: `obsidian` IS that run's own vault mirror, laid down at `<home>/obsidian` as
#: a real directory. `Path.home() / "obsidian"` and `$LLOYD_VAULT_ROOT` are then one
#: and the same path string, which is the property #3033 needs and a symlink could
#: not give: a link resolves to the mirror, so a guard that compares the two routes
#: as text would still see two answers, and a guard that deleted its vault home would
#: have `rmtree` raise on the link instead of cleaning up its own scratch.
HOME_VAULT_NAME = "obsidian"

#: Names `probe_home` never symlinks across to the real home. `lloyd-data` is the
#: third of these and the reason it stays absent rather than linked: linking it would
#: point a guard that resolves its runtime store through `Path.home()` at the live
#: `~/lloyd-data`, which is exactly the write the probe's fresh `LLOYD_DATA` root
#: exists to keep off the box. `lloyd` is linked by the caller to the probe worktree
#: (`lloyd_target`) rather than to the real home, so a guard that resolves a code
#: root through `Path.home() / "lloyd"` gets the tree `PYTHONPATH` names and not the
#: running system. `obsidian` the module fills with this draw's mirror.
PROBE_HOME_SKIP = frozenset({"lloyd", "lloyd-data", HOME_VAULT_NAME})


def probe_home(home: Path, lloyd_target: Path | None = None,
               real_home: Path | None = None) -> str | None:
    """Make `home` usable as a probe child's `HOME`; return why it cannot be.

    A directory holding only a vault is not a home. `~/.gitconfig`, the caches and
    the config directories every tool reads all live in the real one, and a child
    that lost them would fail for a condition of its HOME and not of the vault it is
    being shown — which is the false-refusal class #2283 exists to stop (four
    refusals of a land whose failing nodes read no vault at all). So every entry of
    the real home is symlinked across and the three names in `PROBE_HOME_SKIP` are
    not: everything outside the vault that the child could read while the probe
    inherited `HOME` outright it still reads, and the one path that had to move is
    the one that moves.

    That one name is the whole of #3033. The probe has always built a reverted
    pre-land mirror and pointed `LLOYD_VAULT_ROOT` at it, but 125 of the 267 files
    its own selection runs carry the literal `Path.home() / "obsidian"` — a route
    that follows only `HOME`, against the 34 that honour
    `LLOYD_VAULT_ROOT`/`vault_root(` — so for those guards both draws read the live
    working tree with this land's uncommitted edit in it, every failure the land
    caused appeared on the "before" side too, and the row absolved them as
    "pre-existing, not this land" (#3029's land: `baseline: ran 18 / failed 4` on the
    four nodes it went on to excuse, where the pre-land vault measured 18 passed /
    0 failed).

    A farm and not a copy, for the reason `worktree.ensure_round_home:84-87` gives
    for the round's home: the goal is redirecting one name, not isolating the
    machine. Copying the home would also make every guard that reads a config file
    read a stale one. One unlinkable entry is a missing convenience and is skipped,
    as it is there; a home that cannot be created at all is reported, because the
    caller's safe answer to that is to not run the probe — never to run it on the
    real home, which is the outcome this function exists to make impossible.
    """
    real = Path(real_home) if real_home else Path.home()
    try:
        home.mkdir(parents=True, exist_ok=True)
        for entry in sorted(real.iterdir()):
            if entry.name in PROBE_HOME_SKIP:
                continue
            link = home / entry.name
            # `is_symlink()` as well as `exists()`: a link whose target has gone is
            # still an entry, and `symlink_to` on top of it raises FileExistsError.
            if link.is_symlink() or link.exists():
                continue
            try:
                link.symlink_to(entry)
            except OSError:
                continue
        if lloyd_target is not None:
            anchor = home / "lloyd"
            if not anchor.is_symlink() and not anchor.exists():
                anchor.symlink_to(lloyd_target)
    except OSError as exc:
        return f"the directory at {home} could not be laid out: {exc}"
    if not home.is_dir():
        return f"the probe child's home at {home} is not a directory"
    return None


#: A mirror that is not laid out as `<home>/obsidian` — which `agreement` never does,
#: but a caller that comes later or a test that calls `_run_selection` directly can —
#: still gets a home, so the steered `HOME` is never conditional on the layout. The
#: name is a sibling of the mirror inside the caller's own scratch, and its
#: `obsidian` is a symlink to the mirror: the two routes then differ as path STRINGS
#: (only `agreement`'s layout makes them identical), but the child reads and writes
#: the bytes of the mirror it was shown, and never `~/obsidian`. That is the safety
#: property; the string identity is the extra property the real probe has by shape.
CHILD_HOME_NAME = ".child-home"


def child_home(vault: Path) -> tuple[Path | None, str | None]:
    """The `HOME` a probe child shown `vault` must be given, and why it could not be.

    Derived from the mirror rather than passed, so the home and the vault cannot be
    two unrelated arguments: `agreement` builds each draw's mirror at
    `<home>/obsidian`, and this returns that home unchanged. Name-mangled rather than
    guessed at: a caller that renames its mirror gets the symlinked sibling, not a
    silently-wrong home. Returns `(None, why)` only when no home can be created at
    all, which the caller must answer with no verdict — the fallback is the account's
    real home, and the real home is the live vault.
    """
    vault = Path(vault)
    if vault.name == HOME_VAULT_NAME:
        return vault.parent, None
    home = vault.parent / CHILD_HOME_NAME
    link = home / HOME_VAULT_NAME
    try:
        home.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(vault.resolve())
    except OSError as exc:
        return None, f"{home}: {type(exc).__name__}: {exc}"[:200]
    return home, None


def baseline_vault(dest: Path, live_vault: Path, paths: list[str]) -> dict:
    """The live vault as it stood before this land, at `dest`.

    Only `paths` are put back. The rest of the vault stays as the working tree
    has it, because the vault is a shared, always-dirty tree and a guard made red
    by somebody else's uncommitted edit is not this land's to answer for. Reverting
    to the vault's HEAD instead would blame this land for every other writer's
    dirt; reverting only these paths asks exactly one question — what does the tree
    say about a land that had not happened yet?
    """
    why = _copy_vault(dest, live_vault)
    if why:
        return {"ok": False, "reason": why, "restored": [], "removed": []}
    restored: list[str] = []
    removed: list[str] = []
    for p in paths:
        target = dest / p
        head = subprocess.run(["git", "-C", str(live_vault), "show", f"HEAD:{p}"],
                              capture_output=True, check=False)
        if head.returncode == 0:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            elif target.is_symlink() or target.exists():
                target.unlink()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(head.stdout)
            restored.append(p)
        else:
            # Not in HEAD: the land is adding it, so "before" is its absence.
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
                removed.append(p)
            elif target.is_symlink() or target.exists():
                target.unlink()
                removed.append(p)
    return {"ok": True, "reason": "", "restored": restored, "removed": removed}


def _tail(output) -> str:
    """The last three lines of a child's output, as text, whatever it died with.

    Accepts `None`, `bytes` or `str` because a killed run really does arrive with
    any of the three and nothing here may depend on which. What `TimeoutExpired`
    holds is a function of the CPython build, of whether the pipes were opened in
    text mode, and of whether the child was still alive at the deadline or had
    died just before it — and the two measurements of it taken on this box
    disagreed: a run at `Python 3.12.14` against a guard still sleeping at its
    deadline came back `None` for both channels, while the gate's reviewer of this
    same diff reports a killed text-mode child returning bytes. So this helper
    normalises whatever it is handed instead of predicting, and `_run_selection`
    returns `seconds`, `files` and `workers` whatever the tail turned out to be —
    those three, not the tail, are what distinguish a hang from a selection that
    simply does not fit the budget.

    A child that dies by ITSELF — a crash, a collection error — has its output and
    it is not empty, so this is not dead code: a note that said "captured nothing"
    when the pipe held three lines would lose the difference #2042 was filed to
    answer. Which of the channels `_run_selection` consults first is pinned by
    `test_a_killed_run_ledges_the_seconds_the_selection_and_its_own_tail`, which
    exercises both an exception carrying nothing (the tail then comes from the
    post-reap drain) and one carrying all four sources at once.
    """
    if not output:
        return ""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    return " | ".join(str(output).strip().splitlines()[-3:])[:200]


#: How long a run the probe has given up on gets to come down on `SIGTERM` before
#: the whole group is `SIGKILL`ed, and how long the drain of its pipes may then
#: take. Both are seconds spent AFTER the run's own budget was already spent, so
#: both are small, and both are bounded so a probe cannot exceed the budget the
#: land was granted by more than a couple of seconds.
GROUP_TERM_GRACE_S = 1.0
REAP_DRAIN_S = 3.0


def _reap_group(proc: subprocess.Popen) -> str:
    """Kill everything a run the probe gave up on actually started; say what happened.

    A timeout is charged to one process while a parallel pytest is several: an
    xdist controller plus `workers` workers. Killing only the controller leaves the
    workers running, and that is measured, not assumed —
    `test_a_killed_parallel_run_leaves_no_worker_of_its_scratch_tree_alive` runs a
    real `-n 2` selection against a guard that hangs, lets the budget give up on it,
    and scans `/proc` for anything left with its cwd inside the tree: with
    `proc.kill()` alone the scan finds a survivor, with this function it finds none.
    That survivor is not merely untidy — it is a pytest worker still executing
    guards against a vault mirror `agreement`'s `finally` is about to delete and a
    tree it has already deleted underneath it, spending cores the next gate `tests`
    rung needs, which is the contention #2042 exists to stop.

    The house pattern (`agent_mcp/builtin_bash.py:62-88`, `scripts/automod/canary.py:134`):
    `start_new_session=True` at spawn so the child leads its own group, `SIGTERM`
    for the grace, `SIGKILL` for the certainty. Never `getpgid` on a pid we may
    have already reaped — the group id IS the child's pid once it leads its own
    session, and taking it from `proc.pid` is what keeps this from ever signalling
    the OUTER pytest run that happens to be executing the probe.

    Returns the words that go into the ledger's timeout note, so the row says
    what became of the child and not only that it was too slow. An empty string
    means the group went down as asked and there is nothing to report.
    """
    pgid = proc.pid          # own session ⇒ pgid == pid; never read it back
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return ""            # the whole group was already gone: nothing orphaned
    except OSError as exc:
        proc.kill()
        return (f"its process group {pgid} could not be signalled ({exc}); "
                f"only the run itself was killed, so a worker may still be alive")
    try:
        proc.wait(timeout=GROUP_TERM_GRACE_S)
    except subprocess.TimeoutExpired:
        pass                 # the grace bought nothing; the kill below is the answer
    try:
        os.killpg(pgid, signal.SIGKILL)
        return ""
    except ProcessLookupError:
        return ""
    except OSError as exc:
        proc.kill()
        return (f"its process group {pgid} survived `SIGKILL` ({exc}); a worker may "
                f"still be alive")


def _run_selection(python: Path, tree: Path, files: list[str], vault: Path,
                   data_root: Path, mark_expr: str, budget: float,
                   workers: int = 1) -> dict:
    """One pytest run of `files` against `vault`, with the gate's mark expression.

    **`files` is what goes on the pytest command line, and since #5009 that is not
    always files.** The proposed-vault draw and the pre-land draw pass whole test files;
    the serial re-ask of a parallel failure passes the failing NODE ids themselves
    (`_node_targets`), so the same run reports both denominators: `files` is the
    DISTINCT test files the command line names and `targets` is how many arguments it
    names, 84 failing nodes over 22 files being the store-37 row #5009 measured. The
    parameter keeps its name and its position because 30 tests replace this function
    with a fake of that shape, and the arity is the seam those fakes bind to.

    **This child gets a steered `HOME`, derived from `vault` rather than passed**
    (#3033). `agreement` lays every draw's mirror at `<home>/obsidian`, so the home
    this run must be pointed at IS `vault.parent`, and deriving it is what makes the
    two routes one directory by construction: 125 of the 267 files this function's own
    selection runs carry the literal `Path.home() / "obsidian"`, a route that follows
    only `HOME`, against the 34 that honour `LLOYD_VAULT_ROOT`/`vault_root(`. Passing
    a home as a second argument would let the two disagree, and 30 existing tests
    replace this function with a fake of the old shape, which a new required parameter
    would silently re-shape into a signature the probe no longer has. A `vault` NOT
    named `obsidian` therefore buys no verdict — the fallback would be the real home,
    which is the live vault, and the one answer this item exists to make unobtainable.

    Leaving `HOME` inherited is what the probe did before this fix: for those 125
    files both draws read the live working tree with this land's uncommitted edit in
    it, so every failure the land caused sat on the "before" side too and the row
    absolved them as "pre-existing, not this land" (#3029: `baseline: ran 18 /
    failed 4`, naming the four nodes that land broke).

    `workers` is per call, not a property of the function, and that is the whole
    of #2044 clause 3: `agreement` asks the two runs it makes for different
    things. The proposed-vault run is the whole 196-file selection and has to fit
    the budget, so it gets the worker count `_parallel_workers` read from the
    gate's config. The runs that follow it — the serial re-ask of a parallel
    failure and the pre-land run over the failing files — are both the answer to
    "is this failure real?", and a run that is itself parallel cannot answer
    that: a load flake at base would cancel a load flake at proposed and a real
    refusal would vanish with it. They stay at 1, and they are small enough to
    afford it.

    `--dist loadfile`, the scheduler `gate.py:1842` picks for the same reason:
    one file's tests stay on one worker in order, so a guard's module-scoped
    fixture (a temp repo, a booted server) is built once per file exactly as it
    was serially. `--dist load` would spread one file's nodes across workers and
    make the probe's own denominator depend on the scheduler.

    A fresh data root, for the reason `_failures_at_base` records at #1436: the
    probe must not see a store the candidate's own run created, or a defect the
    candidate wrote looks like a condition of the tree.

    `budget` is the seconds this run may spend, handed out by `agreement` out of
    what the probe's whole-probe deadline still allows — which is why it is spent
    only here, after the tests lock has been won. The three #2042 rows each spent
    their entire 300 s inside a run that was competing with a gate `tests` rung for
    the same cores and never reported how long it had actually been alive; every
    return below therefore carries `seconds` and `files` beside `ran`, so a
    non-answer names its own cost and its own denominator.

    **What happens to the run when the budget runs out is part of the contract.**
    The child is spawned in its own session and, on a timeout, killed by process
    group — see `_reap_group`, which is the measurement behind that. Not doing
    this is what `subprocess.run(timeout=…)` does: it kills the one process it
    started, and a run launched with the `-n` this function now adds for #2044 is
    a controller plus `workers` workers, so the cheap version abandons live
    guards running against a vault mirror this probe deletes one `finally` later.
    The fate goes into the returned note whenever it was not the clean one.
    """
    mark, failed_ids, summary = _gate_tools()
    started = time.time()
    data_root.mkdir(parents=True, exist_ok=True)
    # The two denominators of the command line (#5009): the arguments handed to pytest
    # and the distinct test files those arguments live in. Equal for a whole-file run,
    # 84 over 22 for the node-scoped re-ask, and the difference is the whole cost
    # question — the re-ask that collapsed 84 nodes into 22 whole files is the reason
    # every landed probe says `skipped`.
    named = _failing_files(list(files))
    # The child gets a steered `HOME`, derived from the mirror it is being shown
    # (#3033). Never `os.environ`'s, and never a fallback to it: a child left with the
    # account's home opens the LIVE `~/obsidian` for every guard that anchors on
    # `Path.home()`, so on the pre-land side it would measure this land's own edit and
    # report it as what was already there. `ran: 0` is the same "cannot tell" the
    # timeout and no-summary rails answer with (#1958): read as "answered nothing", it
    # stops the comparison instead of producing a verdict from the wrong tree.
    home, home_err = child_home(Path(vault))
    if home is not None:
        home_err = probe_home(home, lloyd_target=tree)
    if home is None or home_err:
        return {"ran": 0, "failed": [], "seconds": round(time.time() - started, 1),
                "files": len(named), "targets": len(files), "workers": workers,
                "note": f"the probe child's home could not be built: {home_err}",
                "excerpt": ""}
    env = {**os.environ,
           "PYTHONPATH": str(tree),
           # For `agreement`'s own mirrors `vault` IS `<home>/obsidian` (derived in
           # `child_home`), so the two routes are one directory by construction; `HOME`
           # is what moves the guards that read `Path.home()`, and it moves this draw's
           # mirror and nothing else. A guard that writes under its own vault home
           # writes into this scratch copy — the property `baseline_vault`'s docstring
           # states of the copy, true of the path and not only of `rmtree`.
           "LLOYD_VAULT_ROOT": _draw_knob(vault, home),
           "HOME": str(home),
           "LLOYD_DATA": str(data_root),
           NESTING_ENV: "1"}
    # The child is a fresh pytest run, and this module is one of the few places
    # where a pytest run legitimately launches another (`NESTING_ENV` exists to
    # stop the recursion, which also means "launched from inside a test run" is a
    # supported state, not an accident). So the outer run's own identity must not
    # ride along: `PYTEST_XDIST_WORKER` names whichever worker happened to be
    # executing the probe, and a guard that reads it — or any plugin that does —
    # would then see the OUTER run's parallelism instead of this run's. That is
    # not cosmetic at #2044: the whole serial re-ask exists to ask "is this
    # failure real when nothing ran it in parallel", and an inherited `gw0` makes
    # that question unanswerable, because the re-ask inherits the very flake it is
    # meant to clear.
    for _leaked in PYTEST_CHILD_ENV_DROP:
        env.pop(_leaked, None)
    cmd = [str(python), "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
           "--continue-on-collection-errors", "-m", mark_expr or mark]
    if workers > 1:
        # #2044: the flag is here and not baked into the list above because the
        # caller decides per run (`workers`), and the two runs that follow the
        # proposed-vault one must not have it. `-n 1` is not how you ask for a
        # serial run — passing `-n` at all makes xdist the scheduler — so a
        # serial run is one that never grew these two tokens.
        cmd += ["-n", str(workers), "--dist", "loadfile"]
    cmd += list(files)

    def spent() -> float:
        return round(time.time() - started, 1)

    try:
        # `capture_output`-equivalent pipes in text mode, and `start_new_session`
        # so the child leads a process group this function can kill wholesale.
        # `subprocess.run(timeout=…)` cannot do that: by the time its
        # `TimeoutExpired` is in hand the child's pid is reaped and every worker it
        # left behind is unsignalable by group. Hence `Popen` and the reaping
        # below.
        proc = subprocess.Popen(cmd, cwd=str(tree), env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
    except OSError as exc:
        return {"ran": 0, "failed": [], "seconds": spent(), "files": len(named),
                "targets": len(files), "workers": workers,
                "note": f"pytest would not start: {exc}", "excerpt": ""}
    try:
        out, err = proc.communicate(timeout=budget)
    except subprocess.TimeoutExpired as exc:
        reaped = _reap_group(proc)
        try:
            # The group is dead, so the pipes have no writer left and this ends
            # immediately — and it is also what reaps the controller. Bounded
            # anyway: a guard that daemonised something OUTSIDE this group could
            # hold a descriptor open forever, and a probe that hangs after it gave
            # up on a hang is the worse non-answer.
            late_out, late_err = proc.communicate(timeout=REAP_DRAIN_S)
        except subprocess.TimeoutExpired as drained:
            late_out, late_err = drained.output, drained.stderr
            reaped = (reaped or f"process group {proc.pid} was killed") + \
                     ", and something outside it still holds the run's pipes"
        tail = _tail(exc.output) or _tail(exc.stderr) or _tail(late_out) or _tail(late_err)
        return {"ran": 0, "failed": [], "seconds": spent(), "files": len(named),
                "targets": len(files), "workers": workers,
                "note": (f"timed out after {spent():.1f}s (the {budget:.0f}s it was "
                         f"given) over {len(named)} vault-reading file(s)"
                         + (f" named by {len(files)} target(s)"
                            if len(files) != len(named) else "")
                         + (f" on {workers} worker(s)" if workers > 1 else "")
                         + (f"; {reaped}" if reaped else "")
                         + (f": {tail}" if tail else ", with no output captured")),
                "excerpt": tail}
    text = (out or "") + (err or "")
    rc = proc.returncode
    counts = summary(text)
    tail = _tail(text)
    # The denominator is the nodes that RAN, not the nodes that were collected. A
    # selection whose one vault-reading guard is `skipif`-skipped collects fine,
    # exits 0, and asserts nothing — which is exactly the "a check whose
    # denominator can be zero is not a check" failure the tree already names seven
    # instances of. `collected` counts a skipped node; `ran` must not.
    ran = int(counts["collected"]) - int(counts["tests_skipped"])
    if not int(counts["collected"]):
        return {"ran": 0, **_known_env_split(failed_ids(text)), "seconds": spent(),
                "files": len(named), "targets": len(files), "workers": workers,
                "note": f"pytest produced no summary (rc={rc}): {tail}",
                "excerpt": text[-1500:]}
    return {"ran": ran, **_known_env_split(failed_ids(text)), "seconds": spent(),
            "files": len(named), "targets": len(files), "workers": workers,
            "note": (f"collected {counts['collected']} ({counts['tests_skipped']} "
                     f"skipped), failed {counts['failed']}, errors {counts['errors']} "
                     f"(rc={rc}) on {workers} worker(s)"),
            "excerpt": text[-2500:]}


#: A probe writes a throwaway worktree and a vault mirror under `~/lloyd-work`
#: (`W.WORK_ROOT`) and removes both in its `finally`. A round killed mid-probe
#: leaks one, and
#: nothing else bounds that directory: the retention sweep reclaims a
#: `~/lloyd-work` directory only when the promotion ledger names it as a round
#: (`kept: … no ledger row`), so a probe that leaked would stand there forever.
#: This is the other edge of that transition.
SCRATCH_PREFIX = "vault-guards-"
SCRATCH_LEAK_MAX_AGE_S = 3600.0


def _prune_leaked_scratch(parent: Path) -> int:
    """Remove this probe's own leaked directories older than an hour."""
    n = 0
    try:
        entries = list(parent.iterdir())
    except OSError:
        return 0
    now = time.time()
    for d in entries:
        if not d.name.startswith(SCRATCH_PREFIX) or not d.is_dir():
            continue
        try:
            if now - d.stat().st_mtime > SCRATCH_LEAK_MAX_AGE_S:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        except OSError:
            continue
    return n


def accepted_ack(ack: list[str] | None, paths: list[str]) -> tuple[list[str], list[str]]:
    """Split an acknowledgement into entries that name a path THIS land declares, and ones that do not.

    The whole safety of the excuse rests on this split: an ack only ever speaks for paths the
    landing itself is about to commit. An entry naming anything else — a path nobody is
    landing, or one the caller hopes will be landed later — is recorded and void, so a caller
    cannot pre-authorise a future disagreement, and cannot excuse a vault change that breaks a
    guard about some file this land never touched.
    """
    declared = list(paths)
    accepted = [p for p in (ack or []) if p in declared]
    unmatched = [p for p in (ack or []) if p not in declared]
    return accepted, unmatched


def excused_ids(new: list[str], ack_accepted: list[str], tree: Path) -> list[str]:
    """Which newly-failing nodes an accepted ack speaks for — and which it therefore cannot.

    A node is excused only when the test file it lives in NAMES the acknowledged file
    (`promotions.jsonl`, say, not the whole vault-relative path: the pinned witnesses read it
    as `vault_root() / "backlog" / "data" / _WITNESS`, so the basename is the token that
    actually appears in the source). That is the difference between the two shapes the probe
    sees: a guard that reads the file being refreshed and disagrees because its pinned figure
    is stale, and a guard broken by the land itself. Only the first is excusable, and the
    second is what the probe exists to catch — an ack on a ledger cannot speak for a node that
    never reads a ledger.

    A file that cannot be read excuses nothing. Silence is the failure, not the skip.
    """
    if not ack_accepted or not new:
        return []
    tokens = {Path(p).name for p in ack_accepted if Path(p).name}
    out: list[str] = []
    for node_id in new:
        rel = str(node_id).split("::", 1)[0]
        try:
            text = (tree / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(tok in text for tok in tokens):
            out.append(node_id)
    return out


def _nodes_naming_a_landed_path(nodes: list[str], tree: Path,
                                paths: list[str]) -> list[str]:
    """Which failing nodes live in a test file that NAMES one of the landed paths.

    The same closure `excused_ids` measures, asked for the opposite reason: there it
    decides which nodes an ack is allowed to speak for, here it decides which nodes a
    refusal may be written up as a prose/code disagreement at all. A node's own file
    naming a path this land commits is the only evidence this module can get that the
    node reads the thing that moved — and a name that never appears in the file is
    evidence the other way, which is the fact the four #2283 refusals needed stated:
    `grep -c "nightly-20261005\\|2271-baseline-witness" tests/test_guardian_alert_retraction.py`
    answers 0, and no ack could ever have spoken for those nodes either.

    Basenames, not vault-relative paths, for the same reason `excused_ids` uses them:
    a guard builds the path out of its `vault_root()` and literal segments, so the
    file name is the token that appears in source. A file that cannot be read names
    nothing — it is never counted as explained.
    """
    tokens = {Path(str(p)).name for p in paths if Path(str(p)).name}
    if not tokens or not nodes:
        return []
    out: list[str] = []
    for node_id in nodes:
        rel = str(node_id).split("::", 1)[0]
        try:
            text = (tree / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(tok in text for tok in tokens):
            out.append(node_id)
    return out


#: How many serial draws each side of the A/B gets before this probe may name a
#: disagreement. One draw is ONE observation, and the four refused `vault_land`
#: rows of 2026-10-06 each rested on exactly one: two nodes of
#: `tests/test_guardian_alert_retraction.py` lost a single proposed-side draw — a
#: pair that builds its whole world out of `tmp_path` and cannot read a vault path
#: at all — against a single pre-land draw that passed, and one reproduction of a
#: flake became a prose accusation. A node that loses one draw and wins the next
#: is a fact about the box (host `/tmp` inode pressure is the real instance); a
#: node that loses EVERY proposed draw and wins EVERY pre-land draw is the only
#: shape that is this land's.
PROPOSED_DRAWS = 2
BASELINE_DRAWS = 2

#: The ceiling on a derived probe budget (#2383 clause 4). The probe holds the gate's
#: tests lock from winning the slot to its `finally`, and the gate's own `tests` rung
#: queues behind it up to `Gate.SERIAL_MAX_WAIT` (`gate.py:1349`, 2400.0 s), so a
#: derivation with no ceiling would be an open-ended hold on every gate on the box,
#: decided by whatever the last slow run cost. 900.0 s was three of the slowest
#: parallel draws ever rowed (292.6 s); #5121 raises it to 1200.0 s because the worst
#: land measured post-#5009 needs 895.7 + 111 + 135 s, and 2400.0 s caps it at the rung.
PROBE_BUDGET_CEILING_S = 1200.0

#: The floor for a budget derived from the PARALLEL side alone (#3718), and the reason
#: the fallback below cannot simply be widened. A ledger that measured a parallel draw
#: and never a serial re-ask used to answer exactly `PROBE_TIMEOUT_SECONDS`, and that is
#: what made the fallback permanent rather than cold: the proposed-vault draw over the
#: live 301-file selection costs 385-475 s on this box (475.1 s completing 12,376 nodes
#: at 2026-11-01T19:22Z, commit `f49029208`), so a 300 s budget killed it at `ran: 0`, a
#: draw that reports nothing produces no failures to re-ask, and the serial cost whose
#: absence was holding the budget at 300 s therefore could never be recorded again. 85
#: `vault_land` rows had committed over that non-answer by 2026-11-02.
#:
#: The floor is the standing constant PLUS the two terms this module already commits to
#: for a killed run (`GROUP_TERM_GRACE_S` + `REAP_DRAIN_S`, the tail of
#: `probe_wall_bound`), which is what keeps a derived answer strictly ABOVE the fallback
#: figure: a row whose budget was measured can then never read as one that fell back,
#: and the two were indistinguishable on 85 rows of the ledger.
PARALLEL_ONLY_FLOOR_S = float(PROBE_TIMEOUT_SECONDS) + GROUP_TERM_GRACE_S + REAP_DRAIN_S

#: The ceiling on the QUEUE for the gate's tests lock, charged SEPARATELY from the
#: probe's working budget (#2743). Until this the two shared one deadline: `agreement`
#: fixed `started + budget` before it queued and handed every child run what was left
#: afterwards, so a queued second was literally a run's second. The witness extract
#: `backlog/data/2026-10-15.2743-lloyd-automod-promotions.jsonl` is 40 queued
#: `vault_land` rows, and all 25 that waited past half their budget ended
#: `candidate.ran: 0` — #2729 (2026-10-15T02:27Z) queued 352.0 s of a 503.9 s budget and
#: launched a child with 150 s to finish a ~311 s selection; the worst, 2026-10-13T18:49Z,
#: waited 476.2 s against a 474.8 s budget and was "given 0s". 300.0 s is sized off the
#: same 40 rows for the same reason the budget ceiling is a sized figure: the 8 queued
#: rows that ever reached a candidate run had waited 12 / 18 / 24 / 48 / 100 / 106 / 122 /
#: 122 s, so this sits above every historical wait that bought a verdict — real
#: contention still gets a slot with its full working budget — while a blind multi-minute
#: wait can no longer eat the runs.
#:
#:
#: Since #4408 this is the FLOOR of what is applied, not its cap: `probe_queue_ceiling()`
#: lifts the queue to the longest hold a probe measured on its own rows (median 900.0 s of
#: the 69 drawing probes since 2026-11-12), since 300.0 s sat under every hold it had to
#: outlast and 59 lands committed `ok: true` on zero draws. The arithmetic and why only a
#: row that HELD the lock may size it: `measured_tests_lock_hold`.
PROBE_QUEUE_MAX_WAIT_S = 300.0


def probe_queue_ceiling(max_wait_s: float | None = None,
                        ledger: Path | None = None) -> float:
    """Seconds the queue for the gate's tests lock may hold out for.

    `min(max(PROBE_QUEUE_MAX_WAIT_S, H), Gate.SERIAL_MAX_WAIT)`, narrowed further by an
    explicit `max_wait_s`. H comes from `measured_tests_lock_hold()`, so the queue is
    sized by the longest thing a probe has actually been observed to hold the lock for,
    and the constant is what binds when the ledger tail holds no such measurement.

    The constant is the FLOOR, not the cap, and `max_wait_s` is only ever a narrowing:
    an explicit ask can shorten the queue and cannot walk past the ceiling. That is why
    the two are not combined as one `min` the way #2743 wrote it — with the constant
    inside that `min`, a measured 1112.6 s hold could never have lifted the queue off the
    300.0 s that has lost every collision since it was set.

    `Gate.SERIAL_MAX_WAIT` remains the outer cap for the reason `_wait_for_tests_slot`
    gives: a land that out-queues a gate rung is a synchronous request left hanging
    longer than any rung that gates the code half. It is also what keeps a pathological
    H — one enormous `guards.seconds` off a single row — from becoming an open-ended
    queue: the ceiling is bounded by a number the gate itself already tolerates waiting,
    read from the class that owns it rather than restated.
    """
    _path, serial_max = _tests_lock()
    ceiling = max(float(PROBE_QUEUE_MAX_WAIT_S), measured_tests_lock_hold(ledger))
    if max_wait_s is not None:
        ceiling = min(ceiling, float(max_wait_s))
    return min(ceiling, float(serial_max))


def probe_wall_bound(budget: float, max_wait_s: float | None = None,
                     ledger: Path | None = None) -> float:
    """Seconds the whole probe may take: its working budget PLUS the queue's ceiling.

    Two additions to the working budget, both bounded, no third. The queue is
    `probe_queue_ceiling(max_wait_s, ledger)` — the measured hold or the 300.0 s floor,
    capped by `Gate.SERIAL_MAX_WAIT` (see `_wait_for_tests_slot`) — and
    a child run already handed an allowance may still take `GROUP_TERM_GRACE_S` before
    `_reap_group` pulls the group down plus `REAP_DRAIN_S` to wait for it — the two
    figures `_run_selection` bounds a killed run with, so the total is a sum of numbers
    this module already commits to rather than a round guess.

    Those reap terms are counted ONCE and not once per run, and the reason is the same
    reserve that makes the draws shareable: a run that overruns its allowance spends
    `left()` down to zero, `_draw_allowance` then hands out 0.0, and 0.0 is under
    `MIN_RUN_SECONDS`, so nothing after it is launched. The working deadline can therefore
    be passed by one run's reap terms and by no more — which is what turns this from a
    description into the bound `run_budget` holds the next launch to.

    `max_wait_s` is what the caller ASKED the queue for; a smaller ask narrows the bound
    and a larger one never widens it past the ceiling. `agreement` clamps the run
    allowance to this ceiling, so it is a bound and not a description:
    `agent_mcp/automod.py:965` calls `land()` synchronously with no outer timeout, which
    makes unbundling the queue a longer call, and that is only acceptable while the
    longest it can be is a figure someone can read here. It is also why the derived hold
    is capped by `Gate.SERIAL_MAX_WAIT` and not left to grow with the ledger: the widest
    this can state is `PROBE_BUDGET_CEILING_S` of budget + `Gate.SERIAL_MAX_WAIT` of queue
    + `GROUP_TERM_GRACE_S` of grace + `REAP_DRAIN_S` of reap — the four constants this
    function adds, named rather than added up: a value written here is the value the next
    bump orphans, and `tests/test_automod_vault_round.py` recomputes this total from those
    names. A longer queue than the gate's own `tests` rung is not a longer queue at all.
    """
    ceiling = probe_queue_ceiling(max_wait_s, ledger)
    return float(budget) + ceiling + GROUP_TERM_GRACE_S + REAP_DRAIN_S


#: How many trailing bytes of the promotions ledger `probe_budget` reads, sized by
#: measurement rather than by round number. A tail read is only worth paying for if it
#: reaches the rows that carry a measured draw, and on the live 31 MB rolling ledger the
#: cheap tails do not: 256 KB reaches just 3 `vault_land` rows (2 with a `candidate`),
#: 1 MB reaches 10, and 4 MB reaches 42 — parsing which costs 34 ms, 0.01% of the 370 s
#: the widest derived budget allows and less than one second of the ~240 s parallel draw
#: it is sizing. At 3 rows the answer is whichever of three lands happened to re-ask;
#: at 42 the worst case the derivation takes is a worst case over a month of draws,
#: which is what "derived from measured cost" has to mean to be steadier than the
#: constant it replaces.
LEDGER_TAIL_BYTES = 4_194_304


def _tail_rows(path: Path, tail_bytes: int = LEDGER_TAIL_BYTES) -> list[dict]:
    """The JSON objects in the last `tail_bytes` of an append-only ledger.

    A truncated first line is not an error and is not a row: it is the seam of the
    tail, and `append_event` writes one object per line, so the row it cut in half is
    either already counted above or still being written. An unreadable file is an
    empty list, which `probe_budget` reads as "no measured cost" rather than as zero.
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - int(tail_bytes)))
            blob = fh.read()
    except OSError:
        return []
    rows = []
    for line in blob.decode("utf-8", "replace").splitlines()[1 if size > tail_bytes else 0:]:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def measured_tests_lock_hold(ledger: Path | None = None) -> float:
    """H: the longest tests-lock hold a probe has measured, or 0.0 if nothing has.

    A probe that WON the queue holds the lock from before it mirrors the vault until its
    `finally`, so the wall clock it reports — the row's own `guards.seconds`, which
    `_guards_row` writes beside the draw it launched — is the length of that hold. No
    second instrumentation is needed to know how long the lock is held by a winner: the
    winners have been reporting it all along, and the 300 s queue below them is what
    #4408 is about.

    Only a row that launched a draw counts (`guards.candidate.ran` truthy). A zero-draw
    row's `guards.seconds` is the seconds it spent QUEUING, which is a demand on the lock
    and not a measurement of holding it, and this filter is what stops the ceiling from
    feeding on itself: since #3718 a starved row reports `seconds` ≈ the whole ceiling it
    just failed to reach, so counting those rows would raise next probe's queue by this
    probe's starvation, once and then again, with no measurement involved. Same rule
    `_draw_seconds` applies to the cost side, for the same reason — a run that reported
    nothing must not size the next one.

    Read through the SAME `_tail_rows` reader and the SAME default tail
    (`LEDGER_TAIL_BYTES`) that `probe_budget` already reads, so this is one ledger format
    and one tail width, not a second walk of the store; the hold and the draw cost come
    off the same rows, which is what makes the two derived figures comparable when they
    disagree. 0.0 when the tail holds no lock-winning row — an absent, unreadable or
    empty ledger, or one whose every probe starved — and `probe_queue_ceiling` then leaves
    the standing constant in charge.
    """
    path = Path(ledger) if ledger is not None else Path(S.LEDGER_PATH)
    hold = 0.0
    for row in _tail_rows(path):
        if row.get("event") != "vault_land":
            continue
        guards = row.get("guards")
        if not isinstance(guards, dict):
            continue
        cand = guards.get("candidate")
        if not (isinstance(cand, dict) and cand.get("ran")):
            continue
        seconds = guards.get("seconds")
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) \
                and seconds > hold:
            hold = float(seconds)
    return hold


def _draw_seconds(row: dict) -> tuple[float | None, float | None]:
    """(parallel draw seconds, one serial draw's seconds) off one ledger row.

    Only a draw that REPORTED something counts: `guards.candidate` with `ran: 0` and
    a `parallel_retry` with `ran: 0` cost the whole remainder of a budget and bought
    no answer, and averaging or maxing their wall clock into a budget would size the
    next probe by how long the last one failed to answer. Absent or non-positive
    reads as None, and `_guards_row` wrote no seconds on the re-ask blocks at all
    until #2383, which is the input this derivation could not have had before it.
    """
    guards = row.get("guards")
    if not isinstance(guards, dict):
        return None, None
    cand = guards.get("candidate")
    par = (cand.get("seconds") if isinstance(cand, dict) and cand.get("ran") else None)
    serial = None
    for key in ("parallel_retry", "parallel_retry_2"):
        blk = guards.get(key)
        if not isinstance(blk, dict) or not blk.get("ran"):
            continue
        secs = blk.get("seconds")
        if isinstance(secs, (int, float)) and not isinstance(secs, bool) and secs > 0:
            serial = secs if serial is None else max(serial, float(secs))
    par = par if isinstance(par, (int, float)) and not isinstance(par, bool) \
        and par > 0 else None
    return par, serial


def probe_budget_detail(explicit: float | None = None,
                        ledger: Path | None = None) -> dict:
    """The probe's WORKING budget, the named input it came from, and the two facts
    about HOW it came (#5013).

    Returns `{"budget", "source", "origin", "clamped"}`:

    * `origin` is the machine-readable name of the branch that answered —
      `"caller"` (an explicit `timeout=`), `"fallback"` (the standing
      `PROBE_TIMEOUT_SECONDS` because nothing was measured) or `"derived"` (a figure
      measured off the ledger). One word, so the promotions ledger can carry the
      answer; `source` stays the full prose and stays off the row.
    * `clamped` is true only when a DERIVED figure was cut down by
      `PROBE_BUDGET_CEILING_S` — that is, when the box measured a need larger than
      the ceiling is allowed to grant. A grant that merely EQUALS the ceiling from a
      derivation that landed exactly on it is not a clamp, and the fallback constant
      is never one either: the ceiling did not bind it.

    #5013 is why the clamp has to be a field and not a clause of `source`'s prose: on
    the live ledger every one of the 24 guards-bearing `vault_land` rows read
    `budget: 900.0` while the derivation asked for more (1165.6 s measured against
    900.0 s granted as at 2026-12-10), and nothing on the row said so. A reader of
    `promotions.jsonl` could not tell "this box needs exactly the ceiling" from "this
    box needs 30% more than the ceiling and we are quietly taking the loss" — the
    difference is the whole input to re-fitting the ceiling, which is #5009's owed
    entry and is deliberately NOT done here.

    `probe_budget` is the 2-tuple face of this function and the older API; nothing
    about the derivation moved.

    The **named measured-cost input** is the promotions ledger's own `guards` rows:
    `guards.candidate.seconds` is what one full parallel draw of the vault-reading
    selection costs on this box right now, and `guards.parallel_retry` /
    `parallel_retry_2`'s `seconds` is what one serial re-ask draw costs. The budget is
    one of each side's parallel draw plus the draws a full A/B needs —
    `PROPOSED_DRAWS + BASELINE_DRAWS` serial ones — floored at `PROBE_TIMEOUT_SECONDS`
    so a narrow measured day never makes a probe tighter than it already is, and
    capped at `PROBE_BUDGET_CEILING_S`.

    #2283 set both sides to two draws and left the budget at the literal 300.0, and
    the ledger says what that cost: re-measured at the window 2026-10-06T17:00Z onward,
    3 of the 25 `vault_land` rows that carry a `guards` block are `state: skipped` with
    `candidate.failed > 0` and `ok: true` (`2026-10-06T17:57:25Z` #2304 at 292.6 s,
    `2026-10-07T03:54:53Z` at 246.8 s, `2026-10-07T17:15:16Z` #2367 at 238.4 s) — a
    parallel draw of 238-293 s leaves the second draw 7-62 s, and the draws that cannot
    finish are the ones that answer "could not be attributed". Deriving from measured
    cost is what makes the second draw fit; the cap is what keeps it off the gate's lock
    queue.

    Three branches, all pinned in `tests/test_automod_vault_round.py`:
    a readable ledger carrying BOTH a measured parallel draw and a measured serial
    re-ask derives `parallel + (PROPOSED_DRAWS + BASELINE_DRAWS) x serial`; a ledger
    carrying the parallel draw and NOT a re-ask derives the parallel draw times
    `1 + PROPOSED_DRAWS + BASELINE_DRAWS` — the one draw the box measured, charged for
    every draw the A/B owes, floored at `PARALLEL_ONLY_FLOOR_S` and capped at the
    ceiling; and a ledger that is missing, unreadable, empty, carries only draws that
    never reported, or carries a re-ask cost with no parallel draw beside it, is exactly
    `PROBE_TIMEOUT_SECONDS` — 300.0.
    #3718 is why the middle branch exists and why the second one used to be the third.
    Falling back on a missing SERIAL side held the budget under the cost of the very run
    it budgets, and the run it killed was the only thing that could ever have measured
    the missing side. The parallel draw alone is a measured cost, so it is used: a
    serial re-ask draws ONE failing file while the parallel figure is the WHOLE
    selection, so charging the unmeasured side at the measured one is the wide direction
    of error, and wide is the safe direction for a budget — too wide costs wall clock,
    too narrow answers nothing and sustains itself. Only the case with no measured
    PARALLEL draw keeps the constant, because with nothing to size the run that has to
    fit, there is nothing to derive from. (The older sentence here claimed the constant
    was "the number every earlier row was measured against": false. 212 rows carry a
    derived budget between 436.2 s and 900.0 s; the constant is what the derivation
    degraded to, not what the box was running on.)
    `explicit` (a caller's `timeout=`) wins over all three, and the only
    production caller (`vault_round.py`) passes none.
    """
    if explicit is not None:
        return {"budget": float(explicit), "source": "caller-supplied `timeout=`",
                "origin": "caller", "clamped": False}
    path = Path(ledger) if ledger is not None else Path(S.LEDGER_PATH)
    parallel = serial = None
    for row in _tail_rows(path):
        if row.get("event") != "vault_land":
            continue
        par, ser = _draw_seconds(row)
        if par is not None:
            parallel = par if parallel is None else max(parallel, par)
        if ser is not None:
            serial = ser if serial is None else max(serial, ser)
    if parallel is None:
        # No measured PARALLEL draw: whatever the re-ask side says, there is nothing here
        # to size the one run that must fit against, so the standing constant stands.
        # Which side was missing is the useful half of the sentence — "parallel" alone
        # names a ledger whose rows never got a draw off the ground, "parallel + serial
        # re-ask" names one with nothing measured on it at all.
        missing: list[str] = ["parallel"]
        if serial is None:
            missing.append("serial re-ask")
        return {"budget": float(PROBE_TIMEOUT_SECONDS),
                "source": (f"fallback `PROBE_TIMEOUT_SECONDS` "
                           f"({PROBE_TIMEOUT_SECONDS:.0f}s): no "
                           f"measured {' + '.join(missing)} draw cost on the trailing "
                           f"{LEDGER_TAIL_BYTES / 1_048_576:g} MB of {path}"),
                "origin": "fallback", "clamped": False}
    if serial is None:
        # #3718. The parallel side is measured and the serial side is not — the shape
        # this box has been in permanently since 2026-10-31, because the only event that
        # records a re-ask's cost is a re-ask, and a re-ask happens only when a parallel
        # draw finishes and reports failures. Returning the constant here killed the
        # draw at `ran: 0` (300 s against a 385-475 s run), so the failures never
        # existed to re-ask, so the serial cost stayed missing. Charging every draw the
        # A/B owes at the one cost the box HAS measured breaks that loop and keeps the
        # figure an estimate of the thing the budget is for.
        derived = float(parallel) * (1 + PROPOSED_DRAWS + BASELINE_DRAWS)
        budget = min(max(derived, PARALLEL_ONLY_FLOOR_S), PROBE_BUDGET_CEILING_S)
        return {"budget": budget,
                "source": (f"measured from {path}: parallel draw {parallel:.1f}s x "
                           f"{1 + PROPOSED_DRAWS + BASELINE_DRAWS} draws (the "
                           f"{PROPOSED_DRAWS + BASELINE_DRAWS} serial draws the A/B owes are "
                           f"charged at the parallel figure: no serial re-ask cost is "
                           f"measured on the trailing "
                           f"{LEDGER_TAIL_BYTES / 1_048_576:g} MB, and a re-ask draws one "
                           f"failing file, never the whole selection) = {derived:.1f}s, "
                           f"floored at {PARALLEL_ONLY_FLOOR_S:.0f}s and capped at "
                           f"{PROBE_BUDGET_CEILING_S:.0f}s"),
                "origin": "derived",
                # Strictly greater: a derivation that lands exactly on the ceiling was
                # not cut down by it, and a marker that fires either way would make the
                # figure it exists to distinguish unreadable again.
                "clamped": derived > PROBE_BUDGET_CEILING_S,
                "derived_s": derived}
    derived = float(parallel) + (PROPOSED_DRAWS + BASELINE_DRAWS) * float(serial)
    budget = min(max(derived, float(PROBE_TIMEOUT_SECONDS)), PROBE_BUDGET_CEILING_S)
    return {"budget": budget,
            "source": (f"measured from {path}: parallel draw {parallel:.1f}s + "
                       f"{PROPOSED_DRAWS + BASELINE_DRAWS} serial draws x {serial:.1f}s "
                       f"= {derived:.1f}s, floored at {PROBE_TIMEOUT_SECONDS:.0f}s and "
                       f"capped at {PROBE_BUDGET_CEILING_S:.0f}s"),
            "origin": "derived",
            # Strictly greater, as on the parallel-only branch above: the marker means
            # "the ceiling cost us seconds", not "the figure is the ceiling".
            "clamped": derived > PROBE_BUDGET_CEILING_S,
            "derived_s": derived}


def probe_budget(explicit: float | None = None,
                 ledger: Path | None = None) -> tuple[float, str]:
    """The probe's WORKING budget and the prose naming its input — the two figures
    `probe_budget_detail` also returns, without the origin and clamp fields.

    Kept as the face every existing caller and test reads, because the derivation and
    its wording are pinned through this name; #5013 added the machine-readable half
    beside it rather than re-shaping it. Read `probe_budget_detail` for the branches.
    """
    detail = probe_budget_detail(explicit, ledger)
    return detail["budget"], detail["source"]


def _failed_union(draws: list[dict]) -> list[str]:
    """Every node id that failed in ANY draw, in first-seen order (#2383 clause 1).

    First-seen, not alphabetical: the order a reader sees a node in is the order the
    runs reported it, and a sorted list of a capped set would drop a different twelve
    nodes than the ones that actually failed first. Deduplicated because the same node
    recurs across the parallel run and each serial re-ask of its file.
    """
    seen: list[str] = []
    for draw in draws:
        for nid in draw.get("failed") or []:
            if nid not in seen:
                seen.append(nid)
    return seen


#: #3925: #3718's marker key, for the family #3718 ruled on but did not reach. The
#: ruling (session 20261106_024106_owedcheck_b4b7, 2026-11-06T10:44Z) was that a
#: lock-busy land "DOES get the same treatment" as a `ran: 0` land, because it is the
#: same green light: `state: skipped`, no draw, `ok: true` and a commit sha. The KEY is
#: therefore shared, and the SENTENCE cannot be: "the proposed-vault draw ran 0 tests"
#: is false of a draw that was never launched, and a key that means two different
#: things is worth less than either. So one key, two honest strings, and both say the
#: same consequence — the heavy rung judged nothing about this land.
NO_DRAW_VERDICT_MARKER = (
    "no heavy-rung verdict: the probe launched no test draw at all, so the code-agreement "
    "rung judged nothing about this land beyond the cheap validators")


def agreement(*, paths: list[str], ack: list[str] | None = None,
              message: str = "",
              live_root: Path | None = None,
              live_vault: Path | None = None, python: Path | None = None,
              scratch_parent: Path | None = None, timeout: float | None = None,
              budget_ledger: Path | None = None,
              mark_expr: str | None = None) -> dict:
    """Do the tree's vault guards disagree with the vault as proposed?

    `paths` are the paths the landing is about to commit — the proposal, already
    written into the live vault, which is what makes this the only moment the
    question can be asked: after the commit the vault has no "before" to compare
    against, and before the edit there is nothing to judge.

    `message` is the commit message this land is about to put on the vault, and it is
    what lets the proposed mirror carry the proposal as the COMMIT it is about to become
    (`commit_proposal`) rather than as loose bytes. A guard that reads the vault's
    history rather than its working tree cannot see bytes no commit has: the first-ever
    `## Measured in Lloyd` section in any note failed its own provenance guard for that
    reason, and the land was refused (#3366 at 2026-10-26T07:59:25Z). Passing the
    message is also what keeps that guard honest — the provenance rule it implements
    intersects the item numbers the message names with the ones the new section cites, so
    an unrelated or empty message cannot turn a maintenance sweep into a closure. It
    defaults to empty for a caller that has none, which only ever costs the mirror its
    label, never a pass: an empty message makes the intersection empty and the guard
    refuses on the section's own evidence.

    `ack` is this module's ONE excuse, and it is narrow by construction: a list of
    vault-relative paths whose pinned witness the SAME change is re-deriving. #2047 is the
    shape it was written for — `backlog/data/promotions.jsonl` was then a rolling copy of the
    live promotions ledger, `tests/test_retention_sweep.py` pinned figures measured FROM that
    copy, and no ordering let both move together: bytes first, and HEAD's code disagreed with
    the new bytes; pins first, and the candidate disagreed with the bytes still on disk. That
    copy is RETIRED: #2054 re-aimed its readers at the blob in the vault's history and #2064
    deletes the working-tree file, so what the excuse stands for is the shape, not that path —
    any vault path whose pinned witness the same change is re-deriving, identified by the test
    file that names it. An acknowledged path must be one this land declares (`accepted_ack`),
    it speaks only for nodes whose own test file names that file (`excused_ids`), and every
    node it excuses goes on the report — and therefore on the ledger row — with its id, so an
    excused failure is recorded rather than quiet. Everything else about the probe is
    unchanged: it still judges HEAD's code, it still builds the proposal by putting these paths
    back, and an unacknowledged disagreement still refuses.

    `timeout` is the probe's WORKING budget: every pytest run together — the
    proposed-vault run, the serial draws of its failing files against the proposed vault,
    and the draws against the pre-land vault — handed out to each run as it goes. It was
    per run until #2042, which is the arithmetic that made every real probe a non-answer —
    a probe could spend 300 s queueing behind a gate `tests` rung and still be refused by
    its own next 300 s, and the row said only "timed out after 300s". Since #2743 the
    queue for the tests lock is no longer inside this figure either: it has its own
    ceiling (`probe_queue_ceiling()` — the longest measured hold, floored at
    `PROBE_QUEUE_MAX_WAIT_S`, capped at `Gate.SERIAL_MAX_WAIT`) and sits on top, so what a
    busy tests rung costs is the land's wall clock and never a run's allowance. The whole
    probe may therefore take `probe_wall_bound(budget)`, and `lock_wait_s` on the report is
    the part of it the queue took — including since #4408 when the queue is what defeated
    the probe, which is the shape that used to report 0.0 and therefore nothing. Because
    drawing a side `PROPOSED_DRAWS` or `BASELINE_DRAWS` times costs a run
    each, a budget too thin for the second draw answers `skipped` with "could not be
    attributed" instead of refusing: one draw cannot tell a flake from a disagreement.

    `timeout=None` — what the only production caller passes, since it passes nothing —
    takes the budget from `probe_budget`, which derives it from the last measured cost
    of the very runs this probe is about to launch and falls back to
    `PROBE_TIMEOUT_SECONDS` when that input is missing. The figure the probe actually
    ran on goes on the report as `budget` (and on the ledger row beside `seconds`), so
    a later reader can compare what a skip cost against what it was allowed, instead of
    inferring it from the `{budget:.0f}s` inside the `reason` prose (#2383 clause 5).
    `budget_ledger` is that derivation's input, redirectable only so a test can hand it
    a ledger of known cost; production reads the promotions ledger.

    Every child run happens inside the gate's tests lock (`_wait_for_tests_slot`),
    taken before anything is mirrored and released once, in the `finally`. What
    that lock holds is cores. It does not hold `~/obsidian`, which the guardian,
    the reflection writer and the backlog writers keep editing while the probe
    runs — so the two mirrors are made comparable by being copied back to back
    before the first child starts, and the report carries the seconds between the
    two copies as `mirror_gap_s` rather than claiming a moment the lock never gave.

    The proposed-vault run is the only one that runs parallel (`_parallel_workers`):
    it is the whole selection, and serially the selection does not fit this budget
    at all — so where xdist is unusable the answer is a `skipped` that names
    pytest-xdist and the ~735 s serial cost, launched over no child run. Running
    the selection serially "anyway" is how five real probes came back `ran=0`, and
    a non-answer that arrives after five minutes is no better than one that
    arrives at once.

    Returns `{"state": "checked" | "skipped", "refuse": bool, "reason": str, ...}`.
    `refuse` is true only for a node that failed EVERY serial draw against the
    vault as proposed and passed EVERY draw with this land's paths put back:
    `proposed_runs` and `baseline_runs` are how many draws each side completed,
    and a side that could not complete its `*_DRAWS` is a `skipped` and never a
    refusal. Nodes dismissed for failing less than the whole proposed side are
    named by id under `parallel_only_failures` (never failed a serial draw) or
    `flake_only_failures` (failed some draws and not others), and a node that
    failed the pre-land side too is pre-existing rather than this land's.
    `reason` says which of the non-answers it was whenever `state` is `skipped`,
    and each run's own `seconds`, `files`, `targets` and captured `excerpt` ride along so
    a non-answer explains itself. `heavy_rung_verdict` is #3718's marker for the
    non-answer a green result hid, and since #3925 it names every way this probe can
    reach a verdict of nothing: a proposed-vault draw that ran ZERO tests, and a probe
    that never launched a draw at all — the gate's tests lock stayed busy for the whole
    queue, no usable pytest-xdist, no room for a run in what is left of the budget, a
    mirror or a baseline or a proposal commit that could not be made. In every one of
    those shapes the land committed anyway with `ok: true` and a sha.

    #5009 adds the fourth shape: a draw that ran, SAW failures, and could not attribute
    them. #3925 excluded it — "saying 'no verdict' about a draw that judged 12,000 nodes
    would make the key worth less than it says" — and pinned it marker-free so no later
    round took that ruling by default. This is the round that takes it, on the rows: the
    excluded shape is not the rare case, it is ALL 185 `vault_land` rows that carry a
    `guards` dict (`state: skipped` on every one, `checked` on none), and the two lands
    that reddened main for every round gating behind them were that shape. Each shape
    keeps its own sentence, so the key still says WHICH verdict is missing — a draw that
    judged nothing, or a draw that judged thousands and is committing over the failures
    it watched — and `candidate.ran` tells them apart without the prose. The one shape
    that stays marker-free is a skip on the PRE-LAND side, where the proposed draws
    completed and their failures were attributed.
    """
    # The budget is settled before anything else, including the nesting guard below,
    # because a row that carried no `budget` would leave "what was this probe allowed"
    # unanswerable for exactly the skips that never ran — and those are the rows the
    # figure is read for. A failed ledger read is a fallback, never an outage: the
    # probe still runs with `PROBE_TIMEOUT_SECONDS`.
    budget_detail = probe_budget_detail(timeout, ledger=budget_ledger)
    budget, budget_source = budget_detail["budget"], budget_detail["source"]
    started = time.time()
    # The WORKING budget — the seconds the runs get. The queue for the gate's tests lock
    # is charged ON TOP of this, inside `probe_wall_bound`'s total, and not out of it
    # (#2743): `deadline` is moved forward by exactly what the wait costs, once the wait
    # is over, so every allowance below measures the runs against the budget they were
    # always meant to have.
    deadline = started + max(float(budget), 0.0)
    # The stated total: working budget + the queue's ceiling + the reap terms a killed run
    # is already bounded by. Unbundling the queue makes a land a longer synchronous call;
    # this is the figure that keeps that a stated number, and `run_budget` clamps to it.
    # `budget_ledger` is passed through so the queue's ceiling is derived from the same
    # tail `probe_budget` just read, rather than from the live path: the hold that sizes
    # the queue and the draw cost that sizes the budget then come off the same rows, which
    # is what makes the two figures comparable on the row. Each derivation does its own
    # tail read — 34 ms per `LEDGER_TAIL_BYTES` on the live 31 MB store, against a probe
    # bounded in the hundreds of seconds — so the sharing here is of the FORMAT and the
    # width, not of one syscall, and no probe gets a second ledger parser to maintain.
    wall_cap = started + probe_wall_bound(budget, ledger=budget_ledger)
    # `candidate` and `baseline` are deliberately ABSENT rather than empty: a
    # run that was never launched has no numbers, and `_guards_row`
    # (`vault_round.py:654-666`) already writes them only `if cand:`/`if base:`,
    # so the ledger's rule is "no key means no run was started". A `{}` seeded
    # here would make the report say a key exists when every one of its numbers
    # is a placeholder — the same zero-denominator shape #1691 is about.
    report: dict = {"state": "skipped", "refuse": False, "reason": "", "nodes": [],
                    "tree": {}, "files": [],
                    "excerpt": "", "seconds": 0.0, "lock_wait_s": 0.0,
                    "budget": round(float(budget), 1), "budget_source": budget_source,
                    # #5013 clauses 1 and 2. One word naming WHICH branch granted the
                    # figure above — `caller`, `fallback` or `derived` — written on every
                    # branch and not only the fallback one, because the row has to say
                    # "this 900.0 is a cap" as data. It is seeded here, beside the budget
                    # itself, rather than at each of the ~30 `return done(...)` sites: the
                    # budget is settled once, before the nesting guard, so every report
                    # that carries a `budget` carries its origin — including a skip that
                    # never launched a draw, which is exactly the row the figure gets read
                    # for. `budget_clamped` is written ONLY when the ceiling bit, so on a
                    # row written by this code its absence is the statement "the grant was
                    # not cut down" and never a placeholder.
                    "budget_origin": budget_detail["origin"]}
    if budget_detail.get("derived_s") is not None:
        # #5121 clause 3: the ASK, beside the grant. `budget` above is what the probe ran
        # on, so every clamped row said "900.0" while the measurement that produced it had
        # asked for ~3,600 s — the reason 24 lands could read `skipped` with nothing on the
        # row to show that the cap, not the scope, was what silenced the probe. Absent
        # unless a derivation actually happened: a `caller` or `fallback` grant has no
        # uncapped figure to state, and the row keeps its no-placeholder rule.
        report["budget_derived"] = round(float(budget_detail["derived_s"]), 1)
    if budget_detail["clamped"]:
        report["budget_clamped"] = True

    # The ack is split BEFORE anything runs, and both halves ride on the report: an entry
    # naming a path this land does not declare is a caller reaching for an excuse it has no
    # standing to give, and that attempt is worth reading on the row later. It is seeded here
    # rather than only when an ack is supplied because a `checked` row with no `ack` key must
    # mean "no ack was asked for", the same no-placeholder rule as `candidate`/`baseline`.
    _accepted, _unmatched = accepted_ack(ack, list(paths))
    report["ack"] = {"requested": list(ack or []), "accepted": _accepted,
                     "unmatched": _unmatched}

    def done(**kw) -> dict:
        report.update(kw)
        report["seconds"] = round(time.time() - started, 1)
        # #3925: #3718's marker, on every skip that never launched a draw. This report
        # seeds no `candidate`, so the key's absence is this function's own convention
        # for "no run was started" — the same rule `_guards_row` reads. A `skipped`
        # without it is therefore a probe the heavy rung never got an answer from, which
        # is what `ok: true` beside a commit sha used to hide. One rule at the one place
        # every skip is written, so the next pre-launch `return done(...)` cannot
        # re-open the hole the way the ten pre-launch returns did. A skip that DID launch a
        # draw sets its own string before calling this and `setdefault` leaves it alone:
        # the `ran: 0` branch says the draw ran nothing, and `_name_unadjudicated`
        # (#5009) says the draw ran, saw these node(s) fail, and could not attribute them
        # — the shape #3925 left marker-free and #5009 marks, because on the ledger it
        # turned out to be every row there is. A `skipped` whose skip comes from the
        # PRE-LAND side still carries no key: there the proposed draws completed and their
        # failures were attributed, so the one sentence this key must never say is the one
        # about judging nothing.
        if report["state"] == "skipped" and "candidate" not in report:
            report.setdefault("heavy_rung_verdict", NO_DRAW_VERDICT_MARKER)
        return report

    def left() -> float:
        """Seconds of the probe's WORKING budget still unspent by a run."""
        return deadline - time.time()

    def wall_left() -> float:
        """Seconds left before the probe's stated total is spent (`probe_wall_bound`)."""
        return wall_cap - time.time()

    def run_budget() -> float:
        """The whole working budget: the CANDIDATE parallel draw's allowance, and no
        other run's. It is the first run of the probe and the only one with no sibling
        still owed, so taking the remainder wholesale is right for it — #2521 moved the
        serial draws to `_draw_allowance`, which is what a side with a draw still owed
        has to use.

        Since #2743 the remainder is the RUNS' remainder. Whether the queue for the tests
        lock should be charged against it at all was the ruling #2521's owed-check entry
        carried, and the ledger answered it: of the 40 queued rows in
        `backlog/data/2026-10-15.2743-lloyd-automod-promotions.jsonl`, all 25 that waited
        past half their budget ended `candidate.ran: 0`, because the wait had already
        spent what the child needed to finish (#2729: 352.0 s queued of a 503.9 s budget,
        the child launched with 150 s for a ~311 s selection). The queue is charged on top
        now, and the only thing it costs the runs is the overshoot: `acquire_wait` polls
        every 2.0 s, so a wait can come back up to one interval past its own ceiling, and
        `min(left(), wall_left())` is what gives those seconds back to the wall bound
        rather than to a run that would only time out.
        """
        return max(min(left(), wall_left()), 0.0)

    def share(draws_owed: int) -> float:
        """A serial draw's allowance: `_draw_allowance` over the runs' remainder.

        Named once so no draw site can drift back to measuring the queue. The wait for the
        tests lock is paid for outside the working budget (#2743), so `left()` is exactly
        what the draw and its #2521 reserve are about: a probe given a 503.9 s budget that
        queued 352.0 s draws against the 503.9 s it was handed, not the 151.9 s the wait
        left behind.
        """
        return _draw_allowance(left(), draws_owed)

    if os.environ.get(NESTING_ENV) == "1":
        return done(reason=(f"not run inside a test run or a probe child "
                            f"({NESTING_ENV}=1): nesting is what this prevents"))

    root = Path(live_root or DEFAULT_LIVE_ROOT)
    if live_vault is not None:
        vault = Path(live_vault)
    else:
        from scripts.automod import vault_round as VR   # one source of truth
        vault = Path(VR.VAULT)
    interp = Path(python or sys.executable)
    mark, _failed, _summary = _gate_tools()

    head = W.git(root, "rev-parse", "HEAD")
    commit = head.stdout.strip()
    report["tree"] = {"root": str(root), "commit": commit}
    if head.returncode != 0 or not commit:
        return done(reason=f"cannot read the code tree's HEAD at {root}")

    files = guard_selection(root)
    report["files"] = files
    if not files:
        return done(reason=f"no test file under {root / 'tests'} names a vault root")

    workers, why_serial = _parallel_workers(interp)
    report["workers"] = workers
    if workers <= 1:
        # Before the scratch directory, the probe worktree and the queue for the
        # gate's lock, all of which a run that will not fit the budget would only
        # have cost. `refuse` stays False: this is #2036's standing rule that a
        # probe outage never blocks a land, and it is also never a pass — the
        # state stays `skipped` and the reason names the missing thing.
        return done(reason=(
            f"the selection was not run: {why_serial}, and "
            f"{len(files)} vault-reading file(s) cost ~{SERIAL_SELECTION_COST_S:.0f}s "
            f"serially against this {budget:.0f}s probe budget — which is how the "
            f"five probes that ran serially all ended at `ran=0`. pytest-xdist is "
            f"what makes this probe answerable at all, so this is a non-answer and "
            f"not agreement"))

    parent = Path(scratch_parent) if scratch_parent else W.WORK_ROOT
    report["leaked_scratch_pruned"] = _prune_leaked_scratch(parent)
    parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=str(parent)))
    tree = scratch / "tree"
    probe_data = scratch / "probe-data"
    # One HOME per draw (#3033), because a draw's vault is reachable two ways and both
    # must name one directory: `LLOYD_VAULT_ROOT` for the guards that honour it,
    # `Path.home() / "obsidian"` for the 125 that do not. Each mirror lives INSIDE its
    # own home — `<home>/obsidian` — which is the layout `_run_selection` derives the
    # child's `HOME` from, so the proposed draw gets the proposed mirror and every
    # baseline draw the reverted one through one path each, and a guard that writes
    # into its vault home writes into this scratch tree, which dies in the `finally`
    # below. Both homes live inside this probe's scratch, so the `finally` and
    # `_prune_leaked_scratch` reach them, and their names say which side drew — a
    # witness line written by a child is the only place a reader can see that.
    home_proposed = scratch / "home-proposed"
    home_head = scratch / "home-head"
    proposed_vault = home_proposed / HOME_VAULT_NAME
    base_vault = home_head / HOME_VAULT_NAME
    slot = None
    try:
        wt = W.git(root, "worktree", "add", "--detach", "-q", str(tree), "HEAD")
        if wt.returncode != 0:
            return done(reason=f"probe worktree failed: {wt.stderr.strip()[:200]}")
        if run_budget() < MIN_RUN_SECONDS:
            return done(reason=(f"no run fits what is left of the {budget:.0f}s probe "
                                f"budget: {left():.1f}s for {len(files)} vault-reading "
                                f"file(s), less than the {MIN_RUN_SECONDS:.0f}s a pytest "
                                f"run needs to report anything"))

        # One slot for both runs: the lock the gate's `tests` rung holds for its
        # whole suite (`gate.py:1251`). Before #2042 this module launched its child
        # pytest with no lock at all while the gate ran eight xdist workers on
        # 32 cores holding that lock for minutes — two pytest runs of an overlapping
        # file set on one box do not finish in half the time of one, and all three
        # probes that were ever armed spent their entire budget inside that
        # contention and answered nothing. Held from here to the `finally`, so the
        # probe's children never run beside the gate's eight workers. What the lock
        # holds is cores, and nothing more: `~/obsidian` goes on being written by
        # the guardian, the reflection writer and the backlog writers while this
        # probe runs, so the two mirrors are made comparable by the order they are
        # copied in below, and the seconds between the copies go on the report as
        # `mirror_gap_s`. #2283: this comment used to promise the two copies were
        # bytes of the same instant, and that promise is how a 222 s gap between
        # them went unnoticed through four refusals of a file no test reads.
        # The queue gets the CALLER's clock, which is #4408's whole point. Timing it here
        # rather than reading an attribute off the exception means no give-up can quietly
        # price itself at zero because some raiser forgot to attach a figure: whatever
        # raises `LockHeld` inside this try, the seconds between entering and leaving it
        # are the wait, and they go on the report. The skip itself is unchanged — `state:
        # skipped`, `refuse: False`, no `candidate`, and the land goes ahead `ok: true`,
        # because #2036's standing ruling is that a probe outage is never a veto. What
        # changes is that it is no longer a skip that cannot say what it cost: 59 rows
        # since 2026-11-12 ended exactly this way carrying the seeded `lock_wait_s: 0.0`,
        # which the projection's truthy test dropped, so on the very rows the queue caused
        # its own cost was unrecordable and "the probe ran and found nothing" read the same
        # as "the probe never ran" — including vault `c73d21c9`, the zero-draw land that
        # turned main red as #4543. A ceiling of zero still yields 0.0 and no key, which
        # then means "no wait was measured", never "the queue was free".
        queue_started = time.time()
        try:
            slot, waited = _wait_for_tests_slot(ledger=budget_ledger)
        except S.LockHeld as exc:
            return done(reason=(f"the gate's tests lock stayed busy for the whole "
                                f"queue: {exc}"),
                        lock_wait_s=round(time.time() - queue_started, 1))
        report["lock_wait_s"] = waited
        # The wait is the LAND's cost, not the runs': the working deadline moves forward
        # by exactly what the queue took, so every allowance below is measured against the
        # budget the probe was handed and not against what a busy tests rung left of it
        # (#2743). What the wait does cost is `probe_wall_bound`'s total, which
        # `run_budget` clamps the next launch to — so a queued probe stays inside a stated
        # number of seconds instead of inside a budget that stopped meaning what it said.
        deadline += waited

        # The proposed run reads a MIRROR too, and that is the whole safety
        # argument for copying rather than linking: `land()` calls this with the
        # edit already written into the working tree, so handing the child
        # `vault` directly would point every guard in the selection at the tree
        # the land is about to `git add`. A guard that writes to its vault — the
        # retention sweep's `--apply` nodes do — would then be an unreviewed
        # second author of the commit, and the route would be judging a vault
        # while it edited it. The mirror is the same bytes the live tree holds at
        # the instant it is copied, and a mutation inside it dies with the scratch
        # directory.
        mirror_copied = time.time()
        why = _copy_vault(proposed_vault, vault)
        if why:
            return done(reason=f"cannot mirror the vault as proposed: {why}")
        # The "before" mirror is copied HERE, beside the "after" one and before any
        # child starts, not after the proposed run finishes. The A/B asks whether
        # the same tree says something different about two vault states, and every
        # second the two copies are apart is a second some other writer can move a
        # byte this land is then charged for. #2283 measured the old order on a real
        # refusal: the proposed run cost 222.4 s, the pre-land mirror was copied
        # only after it, and the two nodes the refusal named do not read the vault
        # at all. The cost of building it up front is one `cp -a` that a clean probe
        # never spends a second run on.
        base_build = baseline_vault(base_vault, vault, list(paths))
        report["baseline_vault"] = {"restored": base_build["restored"],
                                    "removed": base_build["removed"]}
        report["mirror_gap_s"] = round(time.time() - mirror_copied, 1)
        if not base_build["ok"]:
            return done(reason=f"cannot build the pre-land vault: {base_build['reason']}")
        # Both mirrors are down, so the proposal now becomes a commit on the PROPOSED
        # one before either child starts. A guard that reads `git log` of its vault is
        # asking a question about history, and a mirror of working-tree bytes has no
        # history containing the proposal — the route was refusing lands over a heading
        # whose only possible introducing commit was the one it had not made yet (#3367;
        # #1752/#1753's class). The pre-land mirror is deliberately left alone: it holds
        # these paths at HEAD's bytes, so a real regression still reads
        # fails-after/passes-before rather than matching on both sides.
        #
        # A commit that cannot be made is a probe that cannot judge, and #2036 says what
        # that is worth: a non-answer, never a refusal.
        staged = commit_proposal(proposed_vault, list(paths), message)
        report["proposal_commit"] = staged
        if not staged["ok"]:
            return done(reason=f"cannot commit the proposal into the mirror: "
                               f"{staged['reason']}")
        cand = _run_selection(interp, tree, files, proposed_vault, probe_data,
                              mark_expr or mark, run_budget(), workers)
        report["candidate"] = {"ran": cand["ran"], "failed": cand["failed"],
                               "note": cand["note"], "seconds": cand["seconds"],
                               "files": cand["files"], "workers": cand["workers"]}
        report["excerpt"] = cand["excerpt"]
        if not cand["ran"]:
            # #3718. This is the shape that committed 85 lands over no verdict at all:
            # `refuse` stays False by the standing ruling at `scripts/automod/vault_guards.py:468`
            # ("a probe that cannot judge does NOT refuse … Silence is what is not
            # allowed"), and `candidate.ran: 0` did say it — but only to a reader who
            # already knew to ask, and `land()` still handed back `ok: true` with a
            # commit sha. The key is the refusal-shaped signal that ruling forbids
            # being a refusal. It is present ONLY where the heavy rung never issued a
            # verdict because its draw ran nothing; a draw that RAN and could not
            # attribute what it saw carries `unadjudicated` with `candidate.ran > 0`
            # beside it, and never this key.
            report["heavy_rung_verdict"] = (
                "no heavy-rung verdict: the proposed-vault draw ran 0 tests, so the "
                "code-agreement rung judged nothing about this land beyond the cheap "
                "validators")
            return done(state="skipped",
                        reason=f"the proposed-vault run answered nothing: {cand['note']}")
        if not cand["failed"]:
            n = int(cand["ran"])
            return done(state="checked", refuse=False,
                        reason=(f"{n} vault-reading node{'s' if n != 1 else ''} "
                                f"{'pass' if n != 1 else 'passes'} against the vault "
                                f"as proposed"))

        # #2044, the gate's own rule at `gate.py:1856-1869` moved beside a parallel
        # run: a node that failed only when the selection ran on `workers` workers
        # is a fact about the box during the run, not about this land. The gate
        # learned that the hard way — a guard of its own asserting a 90 ms budget
        # lost it under eight workers — and its answer is to re-ask every failing
        # file serially and let THAT run be the verdict. Without the same step here
        # a load flaker would fabricate a refusal against a prose land that agrees
        # with the tree, which is the one thing this check must never do.
        #
        # #2283 widens that step to the serial side as well, because one serial draw
        # is still exactly one observation: every refusal of 2026-10-06 rested on
        # one draw of one side, against nodes that never read the landed path. Every
        # failing file is therefore drawn `PROPOSED_DRAWS` times against the
        # proposed vault and a node must lose EVERY one of those draws to be a
        # disagreement. The two dismissal lists say which kind of non-disagreement
        # each node is: `parallel_only_failures` lost no serial draw at all, and
        # `flake_only_failures` lost some draws and won others — an order dependence
        # in that test, or the box, and in neither case a prose/code disagreement.
        def _name_unadjudicated(asked: list[dict]) -> None:
            """Say which failures this probe SAW and is about to leave unattributed.

            Every return that follows this definition up to the re-ask's verdict leaves
            a completed proposed-side run's failures unadjudicated, and the row used to
            record that as a bare count under `candidate.failed` — the same number the
            rows that DID adjudicate them carry, so a reader of `promotions.jsonl` could
            not count the lands that committed over a seen failure without reading three
            `reason` sentences and guessing. The ids were in hand all along
            (`cand["failed"]`, each `draws[i]["failed"]`) and dropped:
            `parallel_only_failures` is built further down than every one of these
            returns. Capped at 10 with the true total beside it, because the three live
            rows of this shape carried 2, 1 and 1 failures and the wide re-ask behind
            one of them was 135 nodes.

            Called only where the PROPOSED side is what went unadjudicated. A skip on
            the pre-land side means the proposed draws completed and their failures were
            already attributed — naming them again would say the opposite of what
            happened.

            #3925 clause 3 deliberately left this shape WITHOUT #3718's loud key, on the
            reasoning that "saying 'no verdict' about a draw that judged 12,000 nodes
            would make the key worth less than it says", and pinned it marker-free so a
            later round could not take that ruling by default. #5009 is the round that
            takes it, because the ruling's premise is not what the rows say: over all 185
            `vault_land` rows carrying a `guards` dict (2026-11-24 → 2026-12-08) the
            seen-failure shape is not the rare exception worth protecting, it is
            EVERY ROW — `state: skipped` on 185 of 185, `checked` on none — and the two
            lands that reddened main for every round gating behind them were this shape.
            A reader of `promotions.jsonl` therefore had to know to look for
            `unadjudicated` and then read three `reason` sentences to find out that a
            green `ok: true` land had committed over failures its own probe had watched.
            The key now names that too, and the shapes stay distinguishable by what the
            string says and by `candidate.ran`: a draw that judged 12,000 nodes and could
            not attribute two of them says so in its own sentence, and never claims that
            no draw was launched.
            """
            union = _failed_union([cand] + asked)
            report["unadjudicated"] = union[:10]
            report["unadjudicated_count"] = len(union)
            if union and cand["ran"]:
                report["heavy_rung_verdict"] = (
                    f"no heavy-rung verdict on {len(union)} failure(s) it SAW: the draw "
                    f"against the vault as proposed ran {cand['ran']} test(s), these "
                    f"node(s) failed, and the re-ask that would attribute them did not "
                    f"answer — this land commits over failures the probe watched")

        retry_files = _failing_files(cand["failed"])
        # #5009 clause 1: the FIRST serial re-ask is drawn over the failing NODE ids the
        # parallel run already reported, not over the files that contain them. The
        # store-37 row that reddened main collapsed 84 failing nodes into 22 WHOLE files
        # and re-ran them serially twice on the 271.4 s the candidate left of its 900.0 s,
        # each draw handed `_draw_allowance`'s half of the scrap (~135 s), and neither
        # finished — `proposed_runs: 0`, `state: skipped`, `refuse: false`, and the vault
        # committed. That is the shape on 185 of 185 landed rows.
        #
        # The draw after it is FILE-scoped too, but over the files of the nodes that are
        # STILL losing, not over every file the parallel run named (#5121). #2283's witness
        # survives intact, because what is re-run is a loser's whole file — what stops being
        # paid for is the 21 files whose nodes the node draw had already cleared. The cheap
        # question still comes first, and now the second question is cheap as well: a node
        # draw over 84 ids costs a fraction of a 22-file draw, and `share()` recomputes
        # `left()` after every run, so what is left goes to a draw that can finish.
        #
        # A failure set whose ids carry no `::` part — the gate's `_failed_node_ids` also
        # emits bare `ERROR tests/test_x.py` lines for a file that will not collect — is
        # asked at file scope from the first draw, because a bare path is already the right
        # argument for it and nothing is dropped. Past `RE_ASK_MAX_NODES` the same
        # fallback applies, and both directions of it are SAFE: a file-scoped draw re-runs
        # MORE than the node ids would, so a node the fallback moves can only be dismissed
        # more easily, never refused more easily.
        retry_nodes = _node_targets(cand["failed"])
        node_scoped = bool(retry_nodes) and len(retry_nodes) <= RE_ASK_MAX_NODES
        report["retry_scope"] = "node" if node_scoped else "file"
        max_files = _parallel_retry_max_files()
        if not retry_files or len(retry_files) > max_files:
            # Past the gate's ceiling the failure set is a broken tree, not
            # load — but `gate.py:1852`'s answer to that (re-run the WHOLE suite
            # serially) is exactly the ~`SERIAL_SELECTION_COST_S` s run this
            # probe cannot fit, so what it cannot attribute it says it cannot
            # attribute. Never a refusal, and never a serial whole-selection
            # re-run that would answer nothing anyway.
            report["parallel_failures"] = cand["failed"][:50]
            # …and which of them the probe actually SAW. Nothing re-asked past this
            # point, so the union is the parallel run's own list in its own order;
            # `parallel_failures` beside it is a 50-bound truncation of the same list,
            # and neither number is the count of what went unadjudicated.
            _name_unadjudicated([])
            return done(reason=(
                f"the parallel proposed-vault run's {len(cand['failed'])} failing "
                f"node(s) name {len(retry_files)} file(s), past the "
                f"{max_files}-file ceiling at which a parallel failure is still "
                f"re-askable file by file, and the whole {len(files)}-file "
                f"selection re-run serially is the "
                f"~{SERIAL_SELECTION_COST_S:.0f}s run this {budget:.0f}s probe "
                f"cannot fit — so they are neither this land's nor the tree's"))
        draws: list[dict] = []
        while len(draws) < PROPOSED_DRAWS:
            room = share(PROPOSED_DRAWS - len(draws))
            if room < MIN_RUN_SECONDS:
                break
            # #5009 clause 2: #2283 is NOT narrowed by the cheaper first draw, because the
            # draw after it is the file-scope one over every file the failures name —
            # `retry_files`, unchanged, not the files of the nodes still standing. #2283's
            # rule is that a node is a disagreement only after a draw over its WHOLE FILE
            # at the vault as proposed also loses it, because a node re-asked alone can
            # pass on the order its neighbours were run in — which is what the four
            # refusals of 2026-10-06 were, and what
            # `test_a_node_that_loses_one_serial_draw_and_wins_the_next_is_a_flake_not_a_refusal`
            # keeps a real order-dependent flaker in the tree to prove: dismissed at node
            # scope, still caught by this draw. A node that passes the file draw fails the
            # "lost every proposed draw" test and is dismissed under
            # `flake_only_failures`/`parallel_only_failures`, never as a disagreement. With
            # one draw configured there would be no cheap node draw at all, which is why
            # the condition is "the first draw" rather than "every draw".
            #
            # After the first draw the file scope narrows to the files of the nodes still
            # standing (#5121 clause 1): a node the node draw cleared has no live claim on
            # this land, and re-running its whole file is what a 22-file draw paid for to
            # answer nothing. A draw that reported no failures at all has nothing to narrow
            # to, so the old whole-set scope stands and #2283's witness is unshortened.
            targets = (retry_nodes if (node_scoped and not draws)
                       else (_failing_files(draws[-1]["failed"]) or retry_files)
                       if node_scoped else retry_files)
            draws.append(_run_selection(interp, tree, targets, proposed_vault,
                                        probe_data, mark_expr or mark, room, 1))
            # No break on `ran: 0` any more, and #2521 is why the old rule came off.
            # It read "the budget that just failed to buy one will not buy two", which
            # was true only while every draw was handed the WHOLE remainder: a draw
            # that timed out there had by definition spent everything, and a second one
            # could only time out again. Inside a reserved share that premise is gone —
            # the timed-out draw spent `room` and the next draw's share is still
            # standing beside it — so breaking here would report `proposed_runs: 0` for
            # a probe that still had half its remainder unused, and the row would say
            # the budget ran out when it did not.
        for i, draw in enumerate(draws):
            # No per-draw scope key: which scope each draw had is `retry_scope` plus the
            # index (`parallel_retry` is the cheap node draw, `parallel_retry_2` the
            # file-scope witness), and the block's exact key set is pinned elsewhere in
            # this file's own tests as the shape of the ledger row.
            #
            # Since #5013 the two denominators say the scope again in numbers, and they
            # were already computed and thrown away here: `targets` is how many arguments
            # the draw put on the command line and `files` how many distinct test files
            # those arguments span (84 over 22 on the node-scoped draw that collapsed the
            # store-37 failure set, equal on a file-scoped one). `targets != files` IS the
            # node scope, so the block now reads as a cost question — how much it re-ran,
            # how long it took — not only as a verdict.
            blk = {"ran": draw["ran"], "failed": draw["failed"], "note": draw["note"],
                   "seconds": draw["seconds"], "files": draw["files"],
                   "workers": draw["workers"]}
            # `_run_selection` reports `targets` on every path it returns, so a draw that
            # reports none is a stand-in rather than a measurement, and `targets: None`
            # would be exactly the placeholder this module's own convention forbids
            # ("no key means no run was started", above at the report seed).
            if draw.get("targets") is not None:
                blk["targets"] = draw["targets"]
            report["parallel_retry" if i == 0 else f"parallel_retry_{i + 1}"] = blk
        completed = [d for d in draws if d["ran"]]
        report["proposed_runs"] = len(completed)
        if not draws:
            _name_unadjudicated(draws)
            return done(reason=(
                f"the serial re-ask of the parallel run's "
                f"{len(cand['failed'])} failing node(s) could not start inside the "
                f"{budget:.0f}s probe budget ({left():.1f}s left, which is under the "
                f"{MIN_RUN_SECONDS:.0f}s one draw needs once that is shared between the "
                f"{PROPOSED_DRAWS} draws still owed), so they are "
                f"neither this land's nor the tree's"))
        if not completed:
            _name_unadjudicated(draws)
            return done(reason=(f"the serial re-ask of the parallel run's failures "
                                f"answered nothing, so they cannot be attributed to "
                                f"this land: {draws[0]['note']}"))
        # The captured output follows the run the verdict came from. The
        # parallel run's tail still names the nodes that were just dismissed
        # as load, and `refusal_text` prints what `excerpt` holds — so leaving
        # it would put a flaker's FAILED line into the prose bug report of a
        # land that agrees with the tree.
        report["excerpt"] = draws[-1]["excerpt"]
        if len(completed) < PROPOSED_DRAWS:
            # The union across every draw that reported, not just the parallel run's:
            # a node the serial re-ask also lost is still a failure this land is
            # committing over, and the whole reason a second draw exists is that the
            # first one could not settle it alone.
            #
            # But the draw that DID complete adjudicated something, and #5121 says the row
            # has to record that instead of the nothing: `skipped` was the state on all 24
            # probe-bearing lands since 2026-12-08 even though every one of them had a
            # candidate run and a node draw that came back with names. `checked` here is
            # not a verdict on those nodes — `refuse` stays false and they go out under
            # `unadjudicated`/`unadjudicated_count` exactly as before — it is the ledger
            # saying a re-ask ran and what it saw. The two returns above this one are the
            # rows where nothing ran, and they stay `skipped`.
            _name_unadjudicated(draws)
            return done(state="checked", refuse=False,
                        reason=(f"only {len(completed)} of the {PROPOSED_DRAWS} draws "
                                f"against the vault as proposed could run inside the "
                                f"{budget:.0f}s probe budget ({left():.1f}s left), and "
                                f"one draw cannot tell a flake from a disagreement, so "
                                f"the failure could not be attributed to this land"))
        sets = [set(d["failed"]) for d in completed]
        seen: list[str] = []
        for draw in [cand] + completed:
            for nid in draw["failed"]:
                if nid not in seen:
                    seen.append(nid)
        confirmed = [nid for nid in seen if all(nid in s for s in sets)]
        dismissed = [nid for nid in seen if nid not in set(confirmed)]
        flake_only = [nid for nid in dismissed if any(nid in s for s in sets)]
        parallel_only = [nid for nid in dismissed if nid not in set(flake_only)]
        if parallel_only:
            # Named on the report the way `gate.py:1861` names them on the rung's
            # counts, so a flaker is a number in the ledger and not a mystery.
            report["parallel_only_failures"] = parallel_only
        if flake_only:
            report["flake_only_failures"] = flake_only
        if not confirmed:
            n = int(cand["ran"])
            bits = []
            if parallel_only:
                bits.append(f"{len(parallel_only)} failing under parallelism alone")
            if flake_only:
                bits.append(f"{len(flake_only)} losing only some of the "
                            f"{len(completed)} serial draws")
            return done(state="checked", refuse=False,
                        reason=(f"{n} vault-reading node{'s' if n != 1 else ''} "
                                f"{'pass' if n != 1 else 'passes'} against the vault "
                                f"as proposed, once the {len(dismissed)} that did not "
                                f"lose every serial draw were dismissed "
                                f"({', '.join(bits)}): " + ", ".join(dismissed[:5])))
        failing_files = _failing_files(confirmed)
        if share(BASELINE_DRAWS) < MIN_RUN_SECONDS:
            # Asking for the pre-land run here would burn a run on a budget that
            # cannot report, which is the state the three #2042 rows are in.
            # Refusing on a red node alone is the wider rule the module docstring
            # refuses to adopt, so the honest answer is "could not attribute".
            #
            # The test is the FIRST DRAW'S allowance, not the raw remainder (#2521):
            # `BASELINE_DRAWS` draws are owed here, and launching one with 8 s of a
            # 300 s probe left would spend the room the second needs and land on
            # `base_draws[-1]` over an empty list. Same skip, same reason, one stricter
            # line — and never a refusal, which is #2036's standing rule.
            return done(reason=(f"the pre-land run could not start inside the "
                                f"{budget:.0f}s probe budget ({left():.1f}s left), so "
                                f"the {len(confirmed)} failing node(s) are neither "
                                f"this land's nor the tree's"))
        base_draws: list[dict] = []
        while len(base_draws) < BASELINE_DRAWS:
            room = share(BASELINE_DRAWS - len(base_draws))
            if room < MIN_RUN_SECONDS:
                break
            base_draws.append(_run_selection(interp, tree, failing_files, base_vault,
                                             probe_data, mark_expr or mark, room, 1))
            # As on the proposed side: a draw that answered nothing spent only its own
            # share, so the draw still owed keeps its own and gets asked anyway. The
            # `not completed_base` skip below is still the answer when neither reports.
        for i, draw in enumerate(base_draws):
            report["baseline" if i == 0 else f"baseline_{i + 1}"] = {
                "ran": draw["ran"], "failed": draw["failed"], "note": draw["note"],
                "seconds": draw["seconds"], "files": draw["files"],
                "workers": draw["workers"]}
        completed_base = [d for d in base_draws if d["ran"]]
        report["baseline_runs"] = len(completed_base)
        if not completed_base:
            return done(reason=(f"the pre-land run answered nothing, so a failure "
                                f"cannot be attributed to this land: "
                                f"{base_draws[-1]['note']}"))
        if len(completed_base) < BASELINE_DRAWS:
            return done(reason=(f"only {len(completed_base)} of the {BASELINE_DRAWS} "
                                f"draws against the pre-land vault could run inside the "
                                f"{budget:.0f}s probe budget ({left():.1f}s left), so "
                                f"the failure could not be attributed to this land"))
        # A node that fails here too is red with this land's paths put back as well
        # as with them in place: the tree and the box are saying it either way. The
        # ids go into `reason` because the ledger row's `reason` is what a reader of
        # `promotions.jsonl` actually reads, and an unattributable condition that
        # names no ids is indistinguishable from a probe that judged nothing.
        base_failed: set[str] = set()
        for draw in completed_base:
            base_failed |= set(draw["failed"])
        new = [n for n in confirmed if n not in base_failed]
        excused = excused_ids(new, report["ack"]["accepted"], tree)
        if excused:
            report["excused"] = excused
            new = [n for n in new if n not in set(excused)]
        if new:
            # Which of these nodes the landed paths can actually be said to have
            # moved: a node whose own test file never mentions a landed path is a
            # failure this land did not author, and the prose accusation below is
            # only ever justified for the nodes that do name one. #2283: the four
            # refusals of 2026-10-06 accused nodes that build their vault out of
            # `tmp_path` and read no vault path at all.
            report["landed_paths"] = list(paths)
            report["nodes_naming_landed_path"] = _nodes_naming_a_landed_path(
                new, tree, list(paths))
        if not new:
            if excused:
                return done(state="checked", refuse=False,
                            reason=(f"{len(excused)} new failure(s) excused by an "
                                    f"acknowledged pinned-witness refresh over "
                                    f"{', '.join(report['ack']['accepted'])} — the nodes "
                                    "read that file and their expected figures move with "
                                    "it, and each id is on this row"))
            # The ids go on the report as their own key rather than tacked onto
            # `reason`: a red-everywhere condition that names nothing reads the same
            # as a probe that judged nothing, and the real instance of this branch
            # (`/tmp` inode pressure, #2283) is only recognisable in the ledger if
            # the pair that failed on BOTH sides is on the row.
            report["pre_existing"] = confirmed
            return done(state="checked", refuse=False,
                        reason=(f"{len(confirmed)} failing node(s) fail against the "
                                f"pre-land vault too — pre-existing, not this land"))
        if excused:
            return done(state="checked", refuse=True, nodes=new,
                        reason=(f"{len(new)} new failure(s) this land has to answer, "
                                f"after {len(excused)} were excused by the ack over "
                                f"{', '.join(report['ack']['accepted'])}: "
                                + "; ".join(new)))
        # The ids belong in `reason` too, not only in `nodes`: the ledger row's `reason`
        # is the field a reader of `promotions.jsonl` actually reads, and a refusal whose
        # prose says only "3 new failure(s)" sends them back to the run log for the thing
        # the report already knows. The SECOND half of the sentence is not free: "a code
        # assertion disagrees with the change being landed" is a claim about the landed
        # paths, so it is made only when some failing node's own file names one, and the
        # rest of the time the row says what is true instead — that the disagreement
        # could not be attributed to this land.
        if report.get("nodes_naming_landed_path"):
            claim = "a code assertion disagrees with the change being landed"
        else:
            claim = ("and no failing node's own test file names any path this land "
                     "commits, so the disagreement could not be attributed to it")
        return done(state="checked", refuse=True, nodes=new,
                    reason=(f"{len(new)} new failure(s) against the proposed vault; "
                            + claim + ": " + "; ".join(new)))
    finally:
        if slot is not None:
            slot.release()
        W.git(root, "worktree", "remove", "--force", str(tree))
        W.git(root, "worktree", "prune")
        shutil.rmtree(scratch, ignore_errors=True)


def refusal_text(report: dict) -> str:
    """The refusal, in the guard's own words, named against the tree it ran in.

    The node's failure output is what states the counts — `assert 13 == 12`, or
    `'thirteen' … neither a digit nor one of the words the guard knows` — so the
    refusal quotes it rather than paraphrasing a number this module would have to
    re-derive from prose, which is the trap #2036's own triage names for the
    detection side and this is the reporting side of the same rule.

    #2283 is the other half of that rule, about the DIAGNOSIS rather than the count.
    "The prose states something the code does not do" was appended to every refusal
    this module ever wrote, including four that named a guardian-alert pair whose
    whole world is `tmp_path` — prose nobody had changed, accused in the past tense of
    a disagreement the probe could not have seen. The accusation is now a claim about
    evidence and is made only for a node whose own test file names a path this land
    commits (`nodes_naming_landed_path`); where no node does, the text says the
    unexplained ids and that the disagreement cannot be attributed to the change.
    """
    tree = report.get("tree") or {}
    nodes = report.get("nodes") or []
    paths = report.get("landed_paths") or []
    draws = int(report.get("proposed_runs") or 0)
    base_draws = int(report.get("baseline_runs") or 0)
    lines = [f"{n}: fails against the vault as proposed"
             f"{f' (every one of {draws} draws)' if draws > 1 else ''} and passes "
             f"against the vault before this land"
             f"{f' (every one of {base_draws} draws)' if base_draws > 1 else ''}, in "
             f"the default selection at {tree.get('root', '?')}"
             f"@{str(tree.get('commit', ''))[:8]}" for n in nodes]
    explained = set(report.get("nodes_naming_landed_path") or [])
    if explained:
        lines.append("The prose states something the code does not do. Land the code "
                     "half first, or state the count the tree actually has.")
    named = ("; this land commits " + ", ".join(paths)) if paths else ""
    unexplained = [n for n in nodes if n not in explained]
    if unexplained:
        lines.append("No test file for " + ", ".join(unexplained) + " names any path "
                     f"this land commits{named}, so the disagreement for those nodes "
                     "could not be attributed to the change being landed.")
    # 600 chars of output, not 1200: `land()` truncates the whole message at 1200,
    # and cutting the excerpt is how a refusal that names no counts gets written.
    excerpt = str(report.get("excerpt") or "").strip()
    if excerpt:
        lines.append("guard output: " + excerpt[-600:])
    return "\n".join(lines)


def autonomy_description_errors(*, paths: list[str], vault: Path,
                                tree_root: Path) -> list[str]:
    """#2317: does a landed autonomy task description still quote a stale constant?

    `agreement()` above answers "does some node already read both sides and now
    disagree" — and for a task description quoting a script's window it could only
    ever answer no, because no node read the description's numbers at all. That is
    how `01dea8bc` moved `LEDGER_ARCHIVE_AGE_DAYS` from 30 to 14 and left
    `autonomy/79-retention-sweep.md` saying 30 for three weeks, which is the drift
    #1573 and #1734 had each already repaired once on that one file. This is the
    state-side check the delta probe structurally cannot be: it reads the number in
    the prose and the number in the tree and compares them directly.

    **Input is the front-matter `description` and nothing else** — the same
    YAML-parsed field `app/autonomy._build_task_prompt` hands the model, read through
    the scheduler's own recovery parser (`constant_quotes.front_matter_description`).
    Not the body, not an Activity Log line, not `status:` or any other run-state
    field. A land that appends an activity note or reformats the body therefore
    cannot be refused here, and neither can an engine's own state write: the only
    thing that can disagree is a quoted number in the text the task is prompted with.

    The refusal names the constant and BOTH numbers, because the fix is to type one
    of them and a refusal that said only "disagrees" would send the author back to
    grep the script.

    **The rule is the state of the landed file, not the delta this land carried**, and
    that is deliberate even though the neighbouring rail one function over is a delta
    one: #2190 refuses a CHANGED schedule value precisely so the nightly writers can
    keep rewriting task files, whereas the defect here is the prose sitting in the
    vault. A check that fired only when a land edited the description would survive
    exactly the way #2043's drift did — the code moved, nobody edited the description,
    and the next writer to touch that file was a nightly job three weeks later. So a
    land that changes only the body or an Activity Log line on a task whose description
    AGREES with the tree is waved through (`test_an_activity_log_land_that_keeps_the_
    description_correct_is_not_refused`), and one on a task whose description already
    disagrees is refused with the number to fix. The second is the cost of this design
    and is stated in the refusal; the first is what "the description is the only
    input" means.

    Zero mismatches is not automatically a pass: a description that names no tree
    constant resolves zero pairs and produces no error for the same reason a correct
    one does. The denominator is `constant_quotes.Report.resolved`, and the corpus
    count is what the `@live_vault` witness node in `tests/test_constant_quotes.py`
    prints; this function returns only the refusals, since it has no report row of
    its own to put a count on and inventing a refusal out of a thin corpus would
    refuse ordinary task files.
    """
    from scripts.automod import constant_quotes as CQ

    # The same path filter `vault_round.schedule_state_errors` uses, so the two
    # rails that read a task file's front matter agree on which files they read.
    wanted = sorted(p for p in set(paths)
                    if p.startswith("autonomy/") and p.endswith(".md"))
    if not wanted:
        return []
    tree = CQ.tree_constants(Path(tree_root))
    errors: list[str] = []
    for rel in wanted:
        f = Path(vault) / rel
        if not f.exists():
            continue  # a deletion retires the prose with the file
        report = CQ.mismatches(CQ.front_matter_description(
            f.read_text(encoding="utf-8", errors="replace")), tree)
        errors.extend(
            f"{rel}: its description quotes {name} as {quoted}; the tree says "
            f"{actual}. Land the description saying {actual}, or land the code "
            f"that moves {name} back to {quoted} — the prose is what the task is "
            f"prompted with."
            for name, quoted, actual in report.found)
    return errors




#: ── #5138: what a DRAW may be told about its vault, and what it may not ────────
#:
#: Everything below this marker sits BELOW every `vault_guards.py:NNN` line a
#: comment, an `architecture/` page or a test cites — including the widest sweep
#: any round has run against it, `tests/test_skill_lint_size.py::
#: test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct`, which
#: re-checks every numeric pointer a committed diff authors. It is the rule that
#: round `SM_20261212_145557` learned the hard way and #5123 wrote down for
#: `vault_round.py`: a diff that grows the cited region re-dates every cite above
#: it, and the sweep that proves it lives in the same tree.
#:
#: #5138 is the item that fixed the family these are what is LEFT of. A draw's
#: pytest process used to inherit `LLOYD_VAULT_ROOT` from the identity dict above,
#: `app/data_root.vault_root()` honours that name AHEAD of
#: `Path.home() / "obsidian"`, and every fixture that sandboxes the vault by
#: redirecting home therefore wrote its files under its own scratch tree while the
#: code under test kept reading the mirror. Measured over the six files the item
#: names, in a draw that is `_run_selection` itself with `probe_home`'s farm home
#: and a whole-vault mirror, at base `2b2dd8c0e`: **34 nodes failed of 1,075 with
#: the export, 1 without it** (349 s and 250 s).
#:
#: An entry in `KNOWN_ENV_FAILURES` earns its place by two measurements, not one.
#: The first: a draw over the WHOLE `guard_selection` selection on the tree
#: carrying the entry, with the gate's mark expression, the ids being exactly what
#: that draw reported failing. The second: the same node GREEN on the gate's
#: `tests` rung, which runs the identical tree without the farm home, the mirror
#: and the steered `HOME`. A node red on both is a red in the tree, not an env
#: failure, and belongs in a fix, not here;
#: `tests/test_automod_hardening.py::test_the_known_env_list_is_pinned_exact_and_documented`
#: refuses an entry whose comment does not cite the rung that runs it green.
#:
#: Being on the list changes two things and only two: the node is reported
#: separately as `known_env_failed` instead of counted as a failure the probe
#: watched and could not adjudicate, and it is never re-asked. Nothing is taken OUT
#: of a draw: the pytest command line still names every file and node it would
#: have named, with no `--deselect` and no `-k`, so a listed node still runs, its
#: result is still read, and a listed node whose cause was fixed comes back as a
#: pass and stops being reported at all.
#: `tests/test_automod_hardening.py::test_nothing_leaves_a_draw_except_a_listed_node`
#: pins that.
#:
#: The list is EMPTY as #5138 lands, and that is a measurement, not an omission.
#: The one residue the item's A/B recorded inside the six files —
#: `tests/test_automod_spec.py::test_the_idle_worker_grant_adds_one_entry_and_edits_no_existing_one`
#: — failed on BOTH sides of the export ("ARM A (no mirror, no export): 1 failed")
#: and again as a single node run twice, so it is not something the mirror
#: manufactures and this list has no licence to name it: an entry here asserts the
#: node is green on the gate's `tests` rung, and nothing has measured that.
#: #5138's owed-check job rules on whether it is a real red at HEAD or an artefact
#: of a fresh scratch tree.

#: Nodes the probe's draw cannot run green for a reason the draw's own environment
#: creates, and that the gate's `tests` rung runs green. See the block above.
KNOWN_ENV_FAILURES: tuple[str, ...] = ()

#: The ceiling on that list. The failure this bounds is the silent one: a draw that
#: manufactures failures nobody reads becomes a list nobody reads, and the probe
#: reports a clean verdict over a candidate it never actually judged. Six is the
#: #5138 residue measured (1) plus room for a known flake per heavy file family,
#: without a land being able to look clean because the list grew to fit the noise.
#: Past it `_known_env_split` refuses to use the list at all, which is the loud
#: outcome, and the fix belongs in the environment as #5138's clause 3 states.
KNOWN_ENV_FAILURES_MAX = 6

#: Cap on the ids the row may carry beside the figure, in the shape
#: `vault_round._guards_row` already applies to `unadjudicated`. A constant because
#: `tests/test_automod_hardening.py::test_the_pinned_nodes_are_named_by_id` reads it
#: rather than a second copy of the number.
KNOWN_ENV_NODES_ON_ROW = 10

def _same_dir(a: Path, b: Path) -> bool:
    """Whether two paths are the same directory, following a symlink or two.

    `Path.resolve()` is what makes this work for the farm home, whose `obsidian` is
    a symlink to a mirror the caller renamed (`child_home`'s mangled-name route):
    comparing strings would call those two directories and hand the draw a knob it
    does not need — which is the #5138 family back again, on the half of the probe
    that names its mirror anything but `obsidian`.
    """
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def _knob_only_when_it_moves(a: Path, b: Path) -> str:
    """`str(a)` when `a` and `b` are NOT the same directory; `""` when they are.

    An empty value is what `app/data_root.py` reads as no override at all:
    `vault_root()` ends on `Path(override) if override else Path.home() /
    "obsidian"`, and the falsy-empty case is exactly why
    `tests/test_dashboard_sections.py`, `tests/test_prefetch.py`,
    `tests/test_intel_pipeline_scorer.py` and the rest of the #5138 family are
    green outside a probe today — they patch `pathlib.Path.home` per test and never
    touch the name. So an empty value does not merely hide the knob, it hands the
    test back the mechanism it is written against. And the name stays in the dict
    either way, which is what the `architecture/autonomy.md` citation at :851 needs
    and what `tests/test_automod_vault_round.py::
    test_the_prober_hands_its_child_one_vault_and_still_clears_the_knob` pins from
    the child's own `os.environ`.
    """
    return "" if _same_dir(a, b) else str(a)


def _draw_knob(vault: Path, home: Path) -> str:
    """The `LLOYD_VAULT_ROOT` value a draw's pytest process gets: `vault` only when
    it is NOT already the directory `<home>/obsidian`.

    While the two are one directory the knob adds nothing to `HOME`: both routes
    resolve to the same mirror, and the only thing the extra channel can do is
    outrank a fixture that redirected `Path.home()` — which is the #5138 family, 33
    of its 34 nodes. And neither case is ever reached by a name match, which is
    load-bearing: `child_home` derives a draw's home FROM the vault it was shown and
    symlinks `<home>/obsidian` to it when the vault carries another name, so a string
    comparison would call a scratch corpus and its own derived home two directories
    and export the knob for every `--vault-root` draw — the family, back again. The
    symlinked case is pinned by `tests/test_automod_vault_round.py::
    test_a_corpus_outside_the_farm_home_is_still_the_draws_only_vault`.

    The witnesses at `tests/test_automod_vault_round.py:1344`, `:1363`, `:2701` and
    `:3423` read the documented route — the override name, falling back to the home —
    and #5138 moved them off the bare subscript onto it, because an empty value would
    otherwise have turned each into the missing-environment error clause 3 forbids.
    """
    return _knob_only_when_it_moves(vault, Path(home) / HOME_VAULT_NAME)


def _known_env_split(node_ids: list[str]) -> dict:
    """Turn a draw's failing ids into the fields the row is built from.

    #5138's clause 3, and the whole of what `KNOWN_ENV_FAILURES` is allowed to do: a
    listed node moves from `failed` to `known_env_failed`, in first-seen order, and
    nothing else changes. It is still run, still read from pytest's own report, and
    still named — by id — in the row a land books, so a reader can see the node the
    probe is not asking about rather than having to wonder what it was. Nothing is
    taken out of the draw itself: no `--deselect`, no `-k`, so a listed node whose
    cause was fixed comes back as a pass on its own and stops being reported at all.

    Past `KNOWN_ENV_FAILURES_MAX` the list stops being a record and starts being a way
    to look clean, so this refuses to use it: everything the draw reported stays a
    failure the land must answer for, which is the loud outcome.
    """
    pinned = set(KNOWN_ENV_FAILURES)
    if not pinned:
        return {"failed": list(node_ids)}
    if len(pinned) > KNOWN_ENV_FAILURES_MAX:
        raise AssertionError(
            f"KNOWN_ENV_FAILURES holds {len(pinned)} node(s), over the "
            f"KNOWN_ENV_FAILURES_MAX = {KNOWN_ENV_FAILURES_MAX} this module will "
            "report against: a draw is not clean because the list grew to fit it")
    out = {"failed": [n for n in node_ids if n not in pinned],
           "known_env_failed": [n for n in node_ids if n in pinned]}
    if out["known_env_failed"]:
        out["known_env_failed_nodes"] = out["known_env_failed"][:KNOWN_ENV_NODES_ON_ROW]
    return out


#: The probe polls the tests lock at this interval. A wait shorter than one poll never
#: slept: the lock was free, and the elapsed time is the FIFO ticket's own bookkeeping
#: (`state.LockTicket`, a few ms and more under load), not a queue. Before the queue
#: was ordered (2026-12-24) a free lock was one flock call and rounded to 0.0 by itself.
PROBE_LOCK_POLL_S = 2.0


def _queued_seconds(elapsed: float) -> float:
    """Seconds a probe queued for the tests lock; 0.0 when it never had to sleep."""
    return round(elapsed, 1) if elapsed >= PROBE_LOCK_POLL_S else 0.0
