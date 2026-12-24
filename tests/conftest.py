"""Test isolation from live runtime state.

The suite must not depend on the state of the running system. Two things
leaked in and broke tests that had nothing to do with them:

  * `config.yaml knowledge_graph.write_enabled`, which a knowledge-graph
    rebuild sets to false — six fact-write tests started failing because a
    rebuild was in progress on the machine.
  * `app.kg_store`'s process-default store, which points at the live
    database unless a test configures it.

Both are forced to a known value here. A test that wants the other value
patches it explicitly.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _default_state_dirs_to_scratch() -> None:
    """No pytest run reads or writes the machine's automod, guardian or request-manifest state.

    `scripts.automod.state` and the guardian's `policy` resolve their state
    dir from the environment **at import**, and default to the production
    path. `gate._child_env` sets both variables so a candidate's tests cannot
    reach the production ledger — but that covers the gate's own pytest only.
    A round's model runs the suite from Bash with a plain environment, thirty
    times a day (31 launches across 22 turns on 2026-09-18), and every one of
    those addressed `~/.local/state/lloyd-automod` by default, relying on each
    test to patch each path it touches. One did not: a `land()` whose leaked
    SIGTERM handler wrote `land_failed` for the fixture round `SM_L` into the
    live ledger, twice in one day, when the model `pkill`ed its own run.

    Set here, at conftest import, because that is the one moment that is
    before every test module's `from scripts.automod import state`. A caller
    that already chose a state dir (the gate, `review_tools`) keeps it.

    `LLOYD_MANIFEST_STORE` joined that list on 2026-09-19, for the same reason in
    a sharper form: `app/component_manifest.py` (#581) writes one NDJSON line per
    model request to `~/.local/state/lloyd-request-manifests` by default, and the
    first full-suite gate run that had the module in its tree put **48 fabricated
    lines** from fixture strings into that directory (`app/harness/finalizer.py`
    38, `app/secondary_models.py` 6, `app/harness/client.py` 4). The store is the
    artifact #581 exists to produce, and the clause that closes it is read off it
    — "24 h of mixed traffic read off the live store: zero manifest-write errors"
    — so a suite that writes there is a suite that corrupts its own acceptance
    evidence. Tests that own a store point the variable at their own `tmp_path`,
    as the three `test_component_manifest*`/`test_prompt_diff` files already do.

    `LLOYD_DAILY_NOTE_DIR` joined on 2026-09-21 for the same reason one level up
    the tree: `autonomy._append_fast_failure_alert` (#1209) appends a line to
    today's note under `~/obsidian/memory/` by default, and an existing
    failure-backoff test already drives a task through three sub-second failures
    without caring where an alert might go. Measured with this guard removed and
    the variable aimed at an empty directory: the scheduler, timeout, silence and
    grant-policy suites (173 tests, all passing) wrote one `2026-09-21.md`
    carrying one `Autonomy #` alert line, 387 bytes. A fixture writing "Autonomy
    #N failed 3 times in a row" into the live note is the same class of pollution
    as the manifest lines above, and worse, because the note is the surface a
    human reads to decide whether the fleet is healthy. Tests that assert on the
    alert point it at their own `tmp_path`.
    `LLOYD_EGRESS_DB` joined on 2026-09-21 with #628, and it is the sharpest case
    in this docstring: `agent_mcp/egress.py` records every destination the four
    web tools name, defaulting to the live `~/lloyd/workers.db`, and telemetry is
    ON by default — so a suite that fetches `example.com` in a fixture appends
    rows to the same table the item's own step 2 is derived from. The allow-list
    a human seeds is read off that table; fixture hosts in it are not noise, they
    are a forged inventory. Tests that assert on destinations point the variable
    at their own `tmp_path`, as `tests/test_egress_telemetry.py` does.
    `LLOYD_DAILY_NOTE_APPEND_LEDGER` joined on 2026-10-05 with #2213, as the
    ledger's half of the `LLOYD_DAILY_NOTE_DIR` pair: `app.autonomy._witness_daily_note_append`
    (#1799) appends one JSONL row per CONFIRMED alert line to
    `~/lloyd-data/alerts/daily-note-appends.jsonl` by default, so with the notes
    redirected and the ledger not, any suite test driving a confirmed append
    witnesses into the file the `daily_note_appends` health leg reads — green
    evidence no alarm produced (a single `mktemp -d` probe row made that leg
    report `witnessed (1 rows examined, 0 lost)` on 2026-10-04). The writer now
    refuses that combination outright; this default is the second half of the
    invariant, so the suite's own default resolves nowhere near the production
    ledger. Tests that assert on witness rows point it at their own `tmp_path`,
    as `tests/test_daily_note_append_witness.py` does.
    """
    scratch: Path | None = None
    for var, sub in (("LLOYD_AUTOMOD_STATE", "automod"), ("LLOYD_GUARDIAN_STATE", "guardian"),
                     ("LLOYD_MANIFEST_STORE", "request-manifests"),
                     ("LLOYD_DAILY_NOTE_DIR", "daily-notes")):
        if os.environ.get(var):
            continue
        if scratch is None:
            scratch = Path(tempfile.mkdtemp(prefix="lloyd-test-state-"))
            atexit.register(shutil.rmtree, scratch, ignore_errors=True)
        (scratch / sub).mkdir(parents=True, exist_ok=True)
        os.environ[var] = str(scratch / sub)
    if not os.environ.get("LLOYD_EGRESS_DB"):
        # A file, not a directory: the tuple above creates directories, and this
        # one is the sqlite path `agent_mcp.egress.db_path()` reads.
        if scratch is None:
            scratch = Path(tempfile.mkdtemp(prefix="lloyd-test-state-"))
            atexit.register(shutil.rmtree, scratch, ignore_errors=True)
        os.environ["LLOYD_EGRESS_DB"] = str(scratch / "egress-events.db")
    if not os.environ.get("LLOYD_DAILY_NOTE_APPEND_LEDGER"):
        # Same file-shaped case (#2213), same scratch dir: the JSONL witness path
        # `app.autonomy._daily_note_append_ledger()` reads. The notes dir above
        # is redirected unconditionally, so WITHOUT this the pair-invariant skip
        # in `_witness_daily_note_append` would fire in every test that drives a
        # confirmed append — correct for pollution, but the un-override witness
        # path would have no in-suite coverage at all.
        if scratch is None:
            scratch = Path(tempfile.mkdtemp(prefix="lloyd-test-state-"))
            atexit.register(shutil.rmtree, scratch, ignore_errors=True)
        os.environ["LLOYD_DAILY_NOTE_APPEND_LEDGER"] = str(
            scratch / "daily-note-appends.jsonl")


_default_state_dirs_to_scratch()


# `scripts/automod/vault_guards.py` judges a vault land by running the tree's
# vault-reading selection as a pytest subprocess (~70 s, one throwaway worktree
# and one whole vault mirror per call), and `vault_round.land` calls it. `land()`
# is called ~25 times by `tests/test_automod_vault_round.py` alone; left alone,
# every one of those nests a second full selection inside the suite. This variable
# is the nesting rule, not an off switch: production never sets it, so every real
# landing is probed, and the tests that pin the probe itself hand `agreement`
# roots of their own and clear it. Same shape as the block just above — the suite
# must not reach the machine, and here must not reach a second copy of itself.
os.environ.setdefault("LLOYD_VAULT_GUARD_PROBE", "1")


def _live_data_root() -> Path | None:
    """`~/lloyd-data` as the ACCOUNT defines it, the anchor under the data guards.

    The reason `_production_tree` gives for the same choice applies here: `$HOME` is
    exactly what `gate._child_env` moves (it sets `HOME=<round>/home`), so a data
    root read off `$HOME` would name a round's own scratch on every gate run and the
    live one on nothing else. `None` rather than a guess when the passwd entry
    cannot be read: a guard that cannot name the directory it protects has nothing
    to refuse, and must say so by declining, not by refusing every run.
    """
    try:
        import pwd
        return (Path(pwd.getpwuid(os.getuid()).pw_dir) / "lloyd-data").resolve()
    except Exception:  # pragma: no cover - no passwd entry, or an unresolvable home
        return None


def _is_under(path: Path, root: Path) -> bool:
    """Is `path` `root` itself, or below it? Resolved on both sides.

    The comparison spans a symlink — `/tmp` is one on some installs, and a `$TMPDIR`
    spelled `~/lloyd-data/tmp` does not look like the resolved root the guard was
    handed — and a half-resolved comparison fails in the direction that matters: it
    reports a path INSIDE the protected root as outside it.
    """
    resolved = path.expanduser().resolve()
    anchor = root.expanduser().resolve()
    return resolved == anchor or resolved.is_relative_to(anchor)


#: The parents `tempfile` itself would create a scratch directory under, in the
#: order `tempfile._candidate_tempdir_list` consults them: these three environment
#: variables, then these platform defaults. The helper below walks THIS list and no
#: other. A guard that read only `TMPDIR` would miss a run that `TEMP` had already
#: moved, and a guard with an order of its own would move the suite's scratch
#: somewhere `tempfile` would not have put it — including out of the deliberately
#: short `TMPDIR` the gate hands its children (`scripts/automod/gate.py::
#: MAX_CHILD_TMPDIR`, 48 bytes, because Chromium's singleton socket lands 45 bytes
#: past it), which is how a safety guard breaks every browser test.
_TEMP_ENV_VARS = ("TMPDIR", "TEMP", "TMP")
_PLATFORM_TEMP_DIRS = ("/tmp", "/var/tmp", "/")


def _test_scratch_dir(prefix: str, live_root: Path | None) -> Path:
    """`tempfile.mkdtemp(prefix)`, created somewhere that is not inside `live_root`.

    `mkdtemp` honours `$TMPDIR`, and that is the whole of #4239: the guard that keeps
    the suite out of `~/lloyd-data` called it with no `dir=` at all, so a run
    launched with `TMPDIR=/home/alansrobotlab/lloyd-data/tmp/triage-4236` created its
    substitute data root — and a schema-only `workers.db`, 7 tables and 0 data rows,
    which the guardian reported as shadowing the populated
    `/home/alansrobotlab/lloyd-data/workers.db` — four directories deep inside the
    root the guard exists to protect.

    A candidate is skipped for the two reasons `tempfile.gettempdir` skips one (not a
    directory, not writable) plus the one this helper exists to add: it is under the
    live root. When there is nowhere left to go the answer is a refusal naming the
    variable to move, never a directory written into the thing being protected.

    Returns the CREATED directory; registering its removal is the caller's job.
    """
    candidates = [Path(os.environ[var]).expanduser() for var in _TEMP_ENV_VARS
                  if os.environ.get(var)]
    candidates += [Path(name) for name in _PLATFORM_TEMP_DIRS]
    for candidate in candidates:
        if not (candidate.is_dir() and os.access(candidate, os.W_OK)):
            continue
        if live_root is not None and _is_under(candidate, live_root):
            continue
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(candidate)))
    raise pytest.UsageError(
        f"no temporary directory outside {live_root} to hold the suite's scratch "
        f"root: {' '.join(_TEMP_ENV_VARS)} and {' '.join(_PLATFORM_TEMP_DIRS)} all "
        f"resolve inside it. Point TMPDIR at a directory outside that root and run "
        f"again.")


def _data_root_to_scratch() -> None:
    """No pytest run writes into the machine's data root (`~/lloyd-data`).

    `app.paths.DATA_ROOT` resolves at import and, in the production checkout,
    names the live sessions, `workers.db` and logs. Pointing `LLOYD_DATA` at a
    scratch directory here, before any test module imports `app.paths`, is what
    keeps every store the suite touches — including those no fixture isolates —
    off the live one. A caller that chose a root of its own (the gate sets the
    round's) keeps it; a caller that chose the LIVE root is refused, with the
    same opt-in as the tree guard below.

    Refusing the root a caller NAMED was never the whole invariant. The replacement
    now comes from `_test_scratch_dir`, because until #4239 the guard asked
    `tempfile.mkdtemp` — which answers a path under `$TMPDIR` — and so could place
    the substitute inside the very root it had just refused, leaving a leftover
    database for the guardian to file as a shadow of the populated one.
    """
    live = _live_data_root()
    chosen = os.environ.get("LLOYD_DATA")
    if chosen:
        if (live is not None and Path(chosen).expanduser().resolve() == live
                and os.environ.get(LIVE_TREE_OPT_IN) != "1"):
            raise pytest.UsageError(
                f"refusing to run the suite with LLOYD_DATA={chosen}, the live data "
                f"root. Leave LLOYD_DATA unset and conftest gives the run a scratch "
                f"root. If you are a human and you mean it, set {LIVE_TREE_OPT_IN}=1.")
        return
    scratch = _test_scratch_dir("lloyd-test-data-", live)
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)
    os.environ["LLOYD_DATA"] = str(scratch)

#: Set to "1" to run the suite against the production checkout anyway. Named on
#: the refusal below, because a guard whose way past it is undocumented gets
#: worked around by deleting the guard.
LIVE_TREE_OPT_IN = "LLOYD_ALLOW_LIVE_TREE_TESTS"


def _production_tree() -> Path | None:
    """`~/lloyd` as the ACCOUNT defines it, not as `$HOME` says it.

    `Path.home()` honours `$HOME`, and since 2026-09-22 `gate._child_env` sets
    `$HOME` to the round's own home precisely so that `Path.home()/"lloyd"` is
    the WORKTREE — that is the other half of this incident's fix. Reading
    production through `Path.home()` would therefore make this guard fire on
    every gate run and on nothing else: the loop would stop running its tests,
    which is the one failure worse than the one being prevented. The passwd
    entry is the anchor `$HOME` cannot move.

    `None` rather than a guess when the entry cannot be read: this guard exists
    to refuse a specific directory, and a guard that cannot name it has nothing
    to refuse.
    """
    try:
        import pwd
        return (Path(pwd.getpwuid(os.getuid()).pw_dir) / "lloyd").resolve()
    except Exception:  # pragma: no cover - no passwd entry, or an unresolvable home
        return None


def _refuse_the_production_tree() -> None:
    """The suite may not run with `~/lloyd` as its own tree.

    Every test that builds a repo, a home or a store resolves it from somewhere,
    and the two anchors are `app.paths.LLOYD_HOME` (from `__file__`) and
    `Path.home()/"lloyd"`. Both are the PRODUCTION tree when the suite is
    launched from `~/lloyd`, so a fixture's teardown is aimed at the running
    system rather than at a checkout nobody minds losing.

    On 2026-09-22 that happened. An implement round's gate `tests` rung had
    failed with 24 errors, and the model re-ran the full suite **in the live
    tree** to decide whether those failures were pre-existing — 9,716 node ids,
    rootdir `/home/alansrobotlab/lloyd`, starting 11:15:57. At 11:18:50
    something under it removed the tree: `.git`, `.venvs`, `qmd`, `data`,
    `web/node_modules`, the model weights, every tracked file, in about 35
    seconds. Three directories survived with their original inodes — `~/lloyd`,
    `web/` and `event_logs/` — because live writers re-created files inside them
    mid-walk and the closing `rmdir` hit ENOTEMPTY, which is the signature that
    identifies it as a recursive delete of the root rather than a `git clean`.

    No layer below could see it. `app/harness/protected_paths.py` parses Bash
    COMMAND STRINGS, and `pytest tests/` is not destructive on its face; the
    deletion happened inside the test process, in Python, which is not a tool
    call. So the refusal belongs at the one place every invocation passes
    through however it is spelled — conftest import, before a single fixture
    runs.

    Anchored on the passwd entry, not on `$HOME` — see `_production_tree`. A
    round's worktree is never refused, which is what keeps the gate working.

    The supported route is a throwaway checkout: `git worktree add --detach
    <path> HEAD` and run there. The gate already does exactly this
    (`gate._failures_at_base`), which is what makes "is this failure
    pre-existing?" a question nobody needs the live tree to answer.

    Not a `pytest.skip` and not a warning: both leave the run going. Not
    conditional on the selection either — a single file is the same fixtures
    with the same teardowns, and "how much of the suite" was never what made
    this safe or unsafe.
    """
    if os.environ.get(LIVE_TREE_OPT_IN) == "1":
        return
    production = _production_tree()
    if production is None or ROOT.resolve() != production:
        return
    raise pytest.UsageError(
        f"refusing to run the suite against the production tree at {production}. "
        f"A fixture teardown here deletes the running system, and on 2026-09-22 "
        f"one did — the whole tree in 35 seconds. Run from a throwaway checkout "
        f"instead, on disk and never under /tmp (a 1M-inode tmpfs that filled on "
        f"2026-09-22 and 2026-09-29): `~/lloyd/.venvs/lloyd/bin/python -m "
        f"scripts.automod.hygiene checkout HEAD -- ~/lloyd/.venvs/lloyd/bin/python "
        f"-m pytest ...` (from {production}) makes one under "
        f"~/lloyd-work and removes it when the command ends (by hand: `git worktree "
        f"add --detach ~/lloyd-work/check-$$ HEAD`, and `git worktree remove` it "
        f"after). Only reading a file at a commit needs no checkout: `git show "
        f"<rev>:<path>`. To answer 'does this failure already "
        f"exist at base?', that IS the supported route (see "
        f"scripts/automod/gate.py::_failures_at_base). If you are a human and "
        f"you mean it, set {LIVE_TREE_OPT_IN}=1.")


def _provision_frontend_deps() -> None:
    """Give this tree the frontend dependencies its parent checkout already has (#2233).

    Called here, at import, rather than from `gate.py`, for the reason
    `tests/frontend_deps.py` gives in full: the gate runs pytest with
    `cwd=self.worktree`, so this file — the round's own — is the surface on which a fix
    to the round's environment can be judged by the round that changes it. And it runs
    per worker process, which is where the race the helper settles actually lives: the
    tests rung runs `-n <workers> --dist loadfile`, and every worker imports this file.

    What it can cost a run is one symlink, `web/node_modules`, pointing at the parent
    checkout's install (641 MB, gitignored, and identical by construction because
    `package.json` and the lockfile are paths the gate denies). What it cannot do is
    fail: a tree it cannot link keeps the skips it always had, so a box where nobody ran
    `npm install` is still green.
    """
    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in sys.path:
        # Named explicitly rather than left to pytest's `prepend` import mode, which
        # does put a conftest's own directory on the path: a hook that depends on an
        # import detail nobody verified is a hook that silently stops linking.
        sys.path.insert(0, tests_dir)
    try:
        import frontend_deps                      # sibling module of this file
    except ImportError:                           # a partial tree: not this hook's business
        return
    frontend_deps.ensure_node_modules_link(ROOT)


_refuse_the_production_tree()
_data_root_to_scratch()
_provision_frontend_deps()


@pytest.fixture(autouse=True)
def _no_voice_alerts_in_tests(monkeypatch):
    """The guardian's sixth channel synthesises speech and plays it aloud.

    `Notifier.alert` fans out to it like any other channel, so without this an
    ordinary `pytest tests/` would talk to the room — and, worse, would do it
    from a detached process that outlives the test. Muted for every test; the
    ones that exercise the channel assert on the dispatch decision instead.
    """
    monkeypatch.setenv("LLOYD_VOICE_ALERTS", "0")
    # The phone push (#5038) is off until push.json names a server, but a test that
    # points a Notifier at the live guardian state dir must not page a phone either.
    monkeypatch.setenv("LLOYD_PUSH_ALERTS", "0")
    # `app.delivery` (reminders, watches, errands → Alan) runs its policy and
    # journal under test and skips every planned channel except `note`: the note
    # is still written, because it is the copy a mute must not stop and the store
    # it lands in is reached in-process, cap and TTL and all. Deleting the mute
    # here (`delenv`) would not be neutral either: an unset `LLOYD_DELIVERY`
    # reads as channels ON, so the toast and the page are real.
    monkeypatch.setenv("LLOYD_DELIVERY", "0")
    # `app.personal_capture` asks an engine for commitments after a chat window;
    # under test it calls none unless the test hands it a model.
    monkeypatch.setenv("LLOYD_PERSONAL_CAPTURE", "0")
    # A hand-run receipt's reading is cached for two minutes in production;
    # a test that changes a store and asks again is asking a new question.
    monkeypatch.setenv("LLOYD_RECEIPT_CACHE_SECONDS", "0")


@pytest.fixture(autouse=True)
def _memory_entries_unstamped_in_tests(monkeypatch):
    """`memory_tools.date_stamp_entries` is on in production (#622), and
    `memory_add` then prefixes each entry with its write date. The writer-lane
    and characterization tests assert entries byte for byte, so they run on the
    code default (off); the tests that exercise the stamp set it themselves.
    `typed_entries` (review 2026-09-24 P4) is held off for the same reason.
    """
    try:
        from app import config
    except Exception:
        return
    monkeypatch.setitem(config.CONFIG, "memory_tools",
                        {**(config.CONFIG.get("memory_tools") or {}),
                         "date_stamp_entries": False, "typed_entries": False})


@pytest.fixture(autouse=True)
def _no_skill_embed_fusion_in_tests(monkeypatch):
    """`skills.embed_fusion` is on in production (2026-11-09) and its first chat
    turn loads ~2.5 GB of embedder weights and spends a minute embedding the
    library in a background thread. A test that drives prefetch would do that in
    the test process, under xdist once per worker. Held off here; the tests that
    exercise the leg (`tests/test_skill_embed_rank.py`) set it and fake the model.
    `skills.search_embed_rerank` (the skills_search TOOL's re-order, on since
    2026-11-10) loads the same weights on a tool call, so it is held off too.
    """
    try:
        from app import config
    except Exception:
        return
    skills_cfg = dict(config.CONFIG.get("skills") or {})
    skills_cfg["embed_fusion"] = {**(skills_cfg.get("embed_fusion") or {}), "enabled": False}
    skills_cfg["search_embed_rerank"] = False
    monkeypatch.setitem(config.CONFIG, "skills", skills_cfg)


@pytest.fixture(autouse=True)
def _no_desktop_or_journal_alerts_in_tests(monkeypatch):
    """The other two channels that reach the room from a test process.

    `Notifier`'s `external` gate suppresses vault notes and backlog tasks, and
    was added after drill rollbacks polluted the live vault on 2026-09-06. It
    never covered the toast or the journal line, because those need nothing
    but a session bus — so a test that builds a default `Notifier` and only
    cares whether *voice* dispatched still paints the user's screen.

    That is what happened on 2026-09-07: every self-mod gate run toasted
    `Lloyd guardian: real rollback / body` and wrote
    `STILL BROKEN :: 2026-09-06 liveness failed` to the live journal at
    priority 2, from the fixture strings in `test_guardian_speak.py` and
    `test_guardian_predicates.py`. A fake critical incident in the journal is
    worse than a stray toast: it is the record you consult *after* an
    incident, and it now contains fiction.

    DBUS is blanked as well as the switch flipped, so the nag unit's
    bash `notify-send` fallback — which reads the environment, not
    `LLOYD_DESKTOP_ALERTS` — cannot fire from a test either. Tests that assert
    on the channel's dispatch decision set these explicitly.
    """
    monkeypatch.setenv("LLOYD_DESKTOP_ALERTS", "0")
    monkeypatch.setenv("LLOYD_JOURNAL_ALERTS", "0")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)


@pytest.fixture(autouse=True)
def _promoter_cannot_reach_the_live_backend(monkeypatch):
    """No test asks the RUNNING backend whether a round is in flight.

    `round.land` waits for the other round's turn by reading the live pool
    (`promote.wait_for_rounds`), up to 75 minutes. A test that reaches it
    unpatched is then a test whose duration depends on what production is
    doing — it hung the first time it ran beside a real round (2026-09-17).
    The discard port refuses at once, which reads as "pool state unreadable"
    and returns. A test about the promoter's HTTP patches `_get`, as before.

    One unreadable poll is enough here: production waits out
    `ROUNDS_UNREADABLE_POLLS` of them, a minute, which no test should spend.
    And the aggregator is as unreachable as the backend, so
    `promote.restart_needed` never asks the LIVE services what they have
    loaded — it fails closed to "restart", the landing every older test means.
    """
    try:
        from scripts.automod import promote
        monkeypatch.setattr(promote, "BACKEND", "http://127.0.0.1:9")
        monkeypatch.setattr(promote, "MCP_HEALTH", "http://127.0.0.1:9/health")
        monkeypatch.setattr(promote, "ROUNDS_UNREADABLE_POLLS", 1)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _review_grader_cannot_reach_the_live_backend(monkeypatch):
    """No test posts a grading turn to the RUNNING backend.

    On 2026-10-01 `automod.review.confirm` went to `shadow` in config.yaml
    (#2017). The review-rung tests stub the first reader (`RV.grade`) and were
    written while the policy was off, so none of them stubbed the second one:
    from that commit on, every refusal a fixture staged went through
    `Gate._review_confirm` to the real `review.run_grader`, which resolves the
    LIVE backend and writes its session into the live data root. 705 turns and
    32.3M input tokens in one day, 35-50 per gate `tests` run, each a worker
    session titled `review #7 (SM_REV)` grading "the thing happens once"
    against `(no diff)` — and nothing read the votes, because the same tests
    stub the ledger.

    The tripwire: `review.backend_url` is how `run_grader` and `cancel_grader`
    find the live backend when a caller named none, and it is the first thing
    `run_grader` does — before the session file. `pytest.fail` rather than a
    raise, because `review.confirm_refusal` reads a reader that raised as
    "upheld" and the test would pass having learned nothing. Not the discard
    port the promoter fixture uses: `run_grader` retries a refused connection.
    A test about the transport passes `backend=` or replaces `run_grader`.

    And the policy those tests assumed is pinned rather than inherited: the
    suite reads `automod.review.confirm` as `off`, the code default, whatever
    config.yaml carries this week. A test about `shadow` or `on` replaces
    `app.config.CONFIG` itself, after this fixture, and wins.
    """
    try:
        from app import config as C
        from scripts.automod import review as RV
    except Exception:
        return
    automod = dict(C.CONFIG.get("automod") or {})
    automod["review"] = {**(automod.get("review") or {}), "confirm": RV.CONFIRM_OFF}
    monkeypatch.setitem(C.CONFIG, "automod", automod)

    def _refuse(root=None):
        pytest.fail("a test reached scripts.automod.review.backend_url with no stub: it was "
                    "about to POST to the live backend. Replace `RV.run_grader` (or pass "
                    "`backend=`) — see _review_grader_cannot_reach_the_live_backend.")

    monkeypatch.setattr(RV, "backend_url", _refuse)


#: The session-backed model runner, named once so this guard and
#: `tests/test_model_runner_guard.py` cannot disagree about which function a test is
#: being refused. Every session-backed source shares it: `autotriage`, `autocode`,
#: `board_steward`, `owed_check`, `youtube_digest`, `deep_research`, `arch_review`,
#: `bench_mine`.
MODEL_RUNNER_NAME = "run_prompt_in_session"

#: Captured per process on the guard's first install: the real runner. Kept because an
#: identity check is the only way a test can tell the guard's raiser from somebody else's
#: stub, and #4816's failure mode is exactly a stub that is quietly absent.
_MODEL_RUNNER_ORIGINALS: dict = {}

#: The production `httpx.AsyncClient` exactly as conftest IMPORT saw it: the class, plus the
#: two dunders a test replaces when it takes the transport away from the live backend —
#: `__init__` (to capture the request or inject a transport) and `__aenter__` (to make the
#: request never return). Captured at import and not lazily: the guard's first install can
#: already be inside a test whose own fixture had replaced the class, and a baseline taken
#: then would make every later REAL call look authorised.
_PRISTINE_ASYNC_CLIENT: tuple = ()


def _capture_pristine_async_client() -> None:
    """Record the untouched async client trio, once, from conftest import."""
    global _PRISTINE_ASYNC_CLIENT
    if _PRISTINE_ASYNC_CLIENT:
        return
    import httpx
    _PRISTINE_ASYNC_CLIENT = (httpx.AsyncClient, httpx.AsyncClient.__init__,
                              httpx.AsyncClient.__aenter__)


_capture_pristine_async_client()


def async_transport_is_production() -> bool:
    """Would a call made right now build the production client and open a real socket?

    This is the guard's whole opt-out, and it is one measurement rather than a roster of
    exempt tests. The sanctioned ways of running the real function on purpose all take the
    transport, by one of three means: the opt-in `worker_turn_post` fixture replaces the
    CLASS; `tests/test_session_platform_checks.py::test_a_session_platform_turn_with_no_wakeup_target_wakes_no_one`
    patches `__init__` and crosses an in-process `httpx.ASGITransport`; and
    `tests/test_workers_sources.py::test_an_overrunning_turn_is_cancelled_in_the_backend`
    and `tests/test_autocode_cancel.py::test_cancelling_a_running_round_sends_the_interrupt`
    each patch `__aenter__` so the request never returns. Named by node, not by line,
    because a line inside a test moves whenever the test above it grows. All three move at
    least one of the three objects, so all three run unmodified; a test that touches none
    of them has nothing between itself and the backend.

    The class is compared first and on its own, so a replacement that does not define the
    dunders (a lazy stub) is still read as taken transport instead of raising
    `AttributeError` here — and an `AttributeError` is an `Exception`, which the sources'
    `except Exception` around the turn would swallow into a quiet outcome.
    """
    if not _PRISTINE_ASYNC_CLIENT:
        _capture_pristine_async_client()
    import httpx
    pristine_cls, pristine_init, pristine_aenter = _PRISTINE_ASYNC_CLIENT
    client = httpx.AsyncClient
    if client is not pristine_cls:
        return False
    return (getattr(client, "__init__", None) is pristine_init
            and getattr(client, "__aenter__", None) is pristine_aenter)


def model_runner_originals() -> tuple:
    """The unpatched `(run_prompt_in_session, httpx.AsyncClient)` pair.

    A test that wants to say "the guard replaced the function that was standing here" needs
    the one that was standing here: an identity check is the only way to tell the guard's
    raiser from somebody else's stub. Captured on the guard's first install, which is after
    collection-time imports and before any test body — so it is the process's real runner,
    not whatever some fixture is holding this minute. The client half is the import-time
    baseline itself, which is the only honest answer for a class a fixture may have
    replaced before this was ever called.
    """
    if not _MODEL_RUNNER_ORIGINALS:
        from workers.sources import _common
        _MODEL_RUNNER_ORIGINALS["runner"] = _common.run_prompt_in_session
    return _MODEL_RUNNER_ORIGINALS["runner"], _PRISTINE_ASYNC_CLIENT[0]


#: The modules currently holding the runner, cached against `len(sys.modules)` — see
#: `_model_runner_binders` for why a rescan is needed and why it costs nothing.
_MODEL_RUNNER_BINDER_CACHE: dict = {"count": -1, "names": ()}


def _model_runner_binders(real):
    """Every loaded module holding `real` under `MODEL_RUNNER_NAME`.

    Two seams bind the runner and the guard has to stand in both. Sources that import it
    inside the function body (`workers/sources/autotriage.py:1110`, `autocode.py:3076`,
    `board_steward.py:1794`, `owed_check.py:403`) resolve it through `_common` at call
    time, which is why their tests patch `C`. Three others bind it into their own
    namespace at import — `arch_review.py:112`, `deep_research.py:41`,
    `youtube_digest.py:77` — which is why THEIR tests patch the source module instead,
    and a guard that patched only `_common` would leave that second family one call away
    from the same live turn. (`bench_mine.py:96` also imports from `_common` at module
    level, but its import list does not include this name, so it is not a holder — the
    scan finds holders by the attribute they actually carry, which is why nothing here
    keeps a roster.)

    Scanned by object identity rather than kept as a written roster, so the next source
    that binds the name at import is covered the moment it is imported and this file
    cannot acquire a stale list. The result is cached against `len(sys.modules)`: an
    import is the only way a new holder can appear, and this runs before every test in a
    suite of 28,000, so the scan has to cost nothing while nothing is changing.
    """
    count = len(sys.modules)
    if count != _MODEL_RUNNER_BINDER_CACHE["count"]:
        _MODEL_RUNNER_BINDER_CACHE["count"] = count
        _MODEL_RUNNER_BINDER_CACHE["names"] = tuple(
            name for name, mod in list(sys.modules.items())
            if getattr(mod, MODEL_RUNNER_NAME, None) is real)
    return _MODEL_RUNNER_BINDER_CACHE["names"]


def _model_runner_refusal(real, bound_on: str):
    """The stub the guard installs: refuse, unless this test already owns the transport.

    `bound_on` is the module this copy stands in, and that is why there is one copy per
    holder: the line the message prints has to name the module the call resolves
    through, because for the import-time family `monkeypatch.setattr(_common, ...)` —
    the advice that is right for `autotriage` — would install a stub the call never
    reads.

    The one way through is `async_transport_is_production()` being false: the test has
    replaced the client class or one of the two dunders the runner uses to open it, so the
    call cannot reach a backend and the sanctioned uses that run this function ON PURPOSE
    (`worker_turn_post`, the in-process `httpx.ASGITransport` crossing, the two
    `__aenter__` timeout tests) keep running it, unmodified. Anything else is refused
    before a session id is minted.
    """
    import functools

    @functools.wraps(real)
    async def _refuse(*args, **kwargs):
        if not async_transport_is_production():
            return await real(*args, **kwargs)
        pytest.fail(
            f"a test reached `{MODEL_RUNNER_NAME}` with no stub of its own. That is the "
            "session-backed model runner: it mints a real session and POSTs "
            "`/api/message/stream` to the live backend, where the turn runs with the "
            "BACKEND's tools — so the backlog directory this run patched is invisible to "
            "it, and the turn can file an item into Alan's board. That is how #4813 came "
            "to exist: a round's own test run made the call (#4816). Install a stub "
            f"before the call — monkeypatch.setattr({bound_on}, \"{MODEL_RUNNER_NAME}\", "
            "fake) — or take its transport with the `worker_turn_post` fixture (or a "
            "patched `httpx.AsyncClient`), which is how a test runs the real function on "
            "purpose.")

    return _refuse


@pytest.fixture(autouse=True)
def _no_test_reaches_the_model_through_the_session_runner(monkeypatch):
    """A triage test that FORGETS its model stub must fail, not file an item.

    `run_prompt_in_session` is how every session-backed worker source gets a turn: it
    mints a session under the sessions dir and POSTs `/api/message/stream` to
    `service_url("backend")` (`workers/sources/_common.py:1236`, `:1338`). The turn then
    runs in the BACKEND process, with the backend's real tools and the backend's real
    vault — so a test's `monkeypatch.setattr(B, "BACKLOG_DIR", tmp)` does not apply to
    it. When `tests/test_autotriage.py::test_a_cluster_verdict_re_opens_the_item_it_
    routes_onto` (on `automod/SM_20261203_110810`) defined a `fake` runner and never
    installed it, four real sessions ran its rendered group prompt and one of them filed
    item #4813 into the live board, 14 seconds after the round's commit
    (`~/obsidian/backlog/4813-*.md` `created: '2026-12-03T11:55:40.482084'`).

    That is why this is autouse and not a convention. The convention works — every
    `group_triage: True` call site on main stubs the runner, and
    `tests/test_backlog_sweep.py:367` is the pattern — and the convention held right up
    until the one node that dropped the line. A guard that only exists in the tests that
    remember it is not a guard: the exposure is the NEXT triage test.

    Why `pytest.fail` and not a plain `RuntimeError`: the suite's own convention at
    `tests/conftest.py` `_refuse` inside the review-backend guard — "raises BaseException
    so a caller's broad `except Exception` cannot swallow the refusal" — which exists
    because the sources around a turn are written broad: `workers/sources/autotriage.py`
    carries `except Exception` with a `# noqa: BLE001` at `:1057` and `:1132`, and
    `workers/sources/board_steward.py` and `workers/sources/owed_check.py` carry the same
    shape. A guard that raised an ordinary exception could therefore be turned into a
    logged warning by the code surrounding the call, and the suite would report
    `1 passed` on a model turn that never ran. `Failed` derives from `BaseException`, and
    no code under `workers/` catches that.

    Installed for every test, so it cannot be lost by import order or by a test selecting
    a subset: it stands wherever the name is currently held (`_model_runner_binders`),
    re-installed per test because `monkeypatch` restores what it moved, and always
    OUTSIDE the test's own patch — conftest fixtures set up first, so a test that
    installs its own stub wins and sees its fake called unchanged. A test that reaches
    the runner with the real transport in place fails here.
    """
    try:
        real, real_client = model_runner_originals()
    except Exception:
        return
    if not callable(real):
        return
    names = set(_model_runner_binders(real))
    names.add("workers.sources._common")
    for name in sorted(names):
        mod = sys.modules.get(name)
        if mod is None:
            continue
        monkeypatch.setattr(mod, MODEL_RUNNER_NAME, _model_runner_refusal(real, name))


#: The commands a test must never be allowed to execute (#1853). Chosen by COMMAND
#: name, never by a later token: `app/harness/service_control.py:186` (systemctl) and
#: `:202` (pkill/killall) reduce an argv to a verdict the same way on the production
#: side, and matching a later token would refuse `tests/test_data_home.py:1404`, which
#: stops a whole fake fleet through `subprocess.run(["bash", "-c", program])` (its
#: runner, `tests/test_data_home.py:1330`) with a STUB `systemctl` first on PATH — there
#: the command name is `bash`, and the word `systemctl` sits inside one quoted token of
#: the program. `supervisorctl` is deliberately NOT in this set: a bare `supervisorctl
#: status` is a read the suite asks for on purpose (`tests/test_service_control_guard.py`
#: answers it ALLOWED), so refusing the name would refuse the query, not the change.
DANGEROUS_SUBPROCESS_COMMANDS = frozenset({"systemctl", "pkill", "killall"})


class LiveServiceControlRefused(RuntimeError):
    """A test asked to run one of `DANGEROUS_SUBPROCESS_COMMANDS`, and did not stub it.

    A `RuntimeError` subclass so a node that only expects "it refused" catches it
    without importing anything, and a node that wants to name which guard fired can
    catch this. The message carries the whole argv: the point of the error is that the
    reader can see WHICH command was reached for.
    """


def _dangerous_subprocess_command(cmd: object) -> str | None:
    """The command `cmd` would execute, if it is a refused one; else None.

    `cmd` is what `subprocess.run`/`subprocess.call` received as argv: a list/tuple
    whose first element is the program, or one string for a shell. The DECIDING field
    is the command name — argv[0]'s basename for a list, the first token's basename for
    a string — so `/usr/bin/pkill` is refused exactly as `pkill` is, and an absolute
    path never smuggles a danger word past the set. The string is split on whitespace,
    not with `shlex`: an unbalanced quote inside a shell program must not raise here,
    because this function runs on the way to commands that are about to run for real.
    """
    if isinstance(cmd, (list, tuple)):
        if not cmd:
            return None
        first = cmd[0]
    elif isinstance(cmd, (str, bytes, os.PathLike)):
        first = cmd
    else:
        return None
    first = first if isinstance(first, str) else os.fsdecode(first)
    if isinstance(cmd, (str, bytes, os.PathLike)):
        first = first.split(maxsplit=1)[0] if first.strip() else ""
    name = os.path.basename(first)
    return name if name in DANGEROUS_SUBPROCESS_COMMANDS else None


@pytest.fixture(autouse=True)
def _no_live_service_control_in_tests(monkeypatch):
    """No test may restart the supervisor, kill the sync or reload systemd for real.

    Three commands reach the machine instead of the checkout, all of them on the
    guarded names' ordinary path. `tick()` issues a real
    `subprocess.run(["systemctl", "--user", "restart", policy.SUPERVISORD_UNIT])` as
    soon as `sup_down_streak` passes `policy.SUPERVISORD_DOWN_STREAK` (3) —
    `agent-services/guardian/guardian.py:1280-1236`, `policy.py:54` — `_stop_sync`
    issues a real `pkill -f "sync --path …"` at `guardian.py:1054`, and the promoter
    reaches `systemctl --user daemon-reload` (`scripts/automod/promote.py:775`) and
    `systemctl --user restart lloyd-guardian` (`:724`) through its own thin `_run`
    wrapper (`promote.py:547`), which calls the module-global `subprocess.run`.

    Until #1853 the only protection was each test remembering its own
    `monkeypatch.setattr(subprocess, "run", fake_run)`, so it existed exactly where
    someone had already been bitten: the two nodes that drive the supervisord branch
    stub it themselves (`tests/test_guardian_pool_watch.py:357`,
    `tests/test_guardian_predicates.py:1080`), the first of those saying why in a
    comment (:344-350 — "a red node of that shape restarts production's supervisor
    from inside the gate's pytest run"), while the promoter's nodes defend the WRAPPER
    and not the call (`tests/test_automod_hardening.py:1091`, `:1116` stub `P._run`).
    A new module that stubs neither re-inherits the trap, which is what spent the
    implement turns of `SM_20260928_190007`. And `_refuse_the_production_tree` (this
    file, `:160`) already refuses to run the suite against the production tree, which is
    precisely why that is not an answer: a worktree isolates files, not
    `systemctl --user`.

    Two names are wrapped, and why those two is worth keeping exact. `check_output`
    reaches the guard through the module-global `run`, and `check_call` through the
    module-global `call` — measured on this interpreter (CPython 3.12.14), where
    `check_call` calls `call` and `call` calls `Popen`, so `check_call` does NOT pass
    through `run`. `Popen` is deliberately not wrapped: the tests that use it stub it
    separately (`tests/test_guardian_speak.py:214`, `:233`, `:258`), and wrapping the
    two module-level entry points covers every way the suite spells these three
    commands today.

    A node that installs its own stub still wins: its `monkeypatch.setattr` runs after
    this fixture's and `undo()` pops in reverse, so the existing per-node interceptions
    keep their behaviour untouched and this fixture is only the floor beneath them —
    which is what keeps `tests/test_guardian_vaultwatch.py`'s four nodes that run the
    real sync/backup/restore scripts (`:158`, `:189`, `:217`, `:225`) running them.
    """
    real_run, real_call = subprocess.run, subprocess.call

    def _refuse_or_forward(original, *args, **kwargs):
        cmd = args[0] if args else kwargs.get("args")
        danger = _dangerous_subprocess_command(cmd)
        if danger is not None:
            raise LiveServiceControlRefused(
                f"refused to run {danger} from a test, which would reach the machine "
                f"and not this checkout: argv={cmd!r}. Stub it in the node "
                f"(monkeypatch.setattr(subprocess, \"run\", fake_run)) — see "
                f"tests/conftest.py::_no_live_service_control_in_tests. #1853")
        return original(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: _refuse_or_forward(real_run, *a, **k))
    monkeypatch.setattr(subprocess, "call",
                        lambda *a, **k: _refuse_or_forward(real_call, *a, **k))


@pytest.fixture(autouse=True)
def _primary_engine_probe_is_not_consulted(monkeypatch):
    """No test's claim depends on whether the real primary engine is up.

    The pool's third claim gate (`workers/pool.py::_primary_hold_held`) asks
    `127.0.0.1:8096/health` before it will let an `autocode` round claim, so left
    live it would make every pool test's answer depend on whether the engine
    happened to be loading its weights while the test ran — and, worse, a test
    suite run while the engine is down would hold a source and then report it as
    a real result. Same hazard as the two fixtures above (a live process reaching
    into a test's verdict), and the same remedy taken from them: neutralise the
    outside signal, do not stub the code under test.

    Disabled rather than pointed at a discard port, and that distinction is the
    whole fixture: an unreachable engine is the gate's ON state, so redirecting
    the URL would engage the hold in every test and quietly change what each one
    asserts. The gate's own behaviour is covered in `tests/test_round_hold.py`,
    which re-enables it with a fake probe.
    """
    try:
        from workers import pool as P
        monkeypatch.setattr(P, "primary_hold_config", lambda: {"enabled": False})
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_automod_lock(tmp_path, monkeypatch):
    """No test reads the machine's automod lock to decide anything.

    `autocode._loop_is_free` asks whether a landing holds that lock before it
    will call anything free, so read unpatched, every `(True, "free")` the
    suite asserts would depend on whether a real landing happened to be in
    flight while the test ran — and on this box one usually is. Same shape of
    hazard as the fixture above (a live process's state reaching into a test's
    verdict), different mechanism and different file.

    It redirects rather than stubs: the lock file still exists and `S.Lock`
    still takes a real `flock` on it, so lock behaviour is tested on the real
    class, only not on production's file. A test that wants to *be* the holder
    constructs `S.Lock(its_own_path)`."""
    from scripts.automod import state as S
    monkeypatch.setattr(S, "LOCK_PATH", tmp_path / "lloyd-automod" / "lock")


@pytest.fixture(autouse=True)
def _landing_not_merged_at_start():
    """Every test starts with `promote._LANDING_MERGED` False, its import-time value.

    A process global: a successful `promote.promote` sets it at the fast-forward and only
    `round.land`'s `finally` clears it, so a test that drives the promoter directly leaves
    it True for whatever file the xdist worker runs next. `round._landing_raised` then reads
    every pre-merge refusal as post-merge and records nothing — which is how
    `test_automod_survey_fixes.py::test_a_bare_refusal_before_the_merge_is_recorded_and_changes_no_verdict`
    failed in 35 of 112 parallel gate runs (2026-12-17..24; reproduced by running
    `test_land_train.py` before it in one process). Touched only when the module is
    already imported, so it costs nothing to a test that never loads the promoter.
    """
    promote = sys.modules.get("scripts.automod.promote")
    if promote is not None:
        promote._LANDING_MERGED = False


@pytest.fixture(autouse=True)
def _writes_enabled_in_tests(monkeypatch):
    """Fact writes are on unless a test says otherwise."""
    try:
        from agent_mcp import facts as facts_mod
    except Exception:          # module not importable in this test's env
        return
    monkeypatch.setattr(facts_mod, "_writes_enabled", lambda: True, raising=False)


@pytest.fixture(autouse=True)
def _isolate_default_store(request, tmp_path_factory):
    """No test writes to the live knowledge-graph store.

    Tests that need a store call `kg_store.configure(...)` themselves; this
    only guarantees the *default* never resolves to the production file, and
    puts it back afterwards.
    """
    from app import kg_store
    original = kg_store._default_path
    kg_store.reset()
    kg_store._default_path = _fresh_scratch_dir(tmp_path_factory, "kg") / "kg.sqlite"
    yield
    kg_store.reset()
    kg_store._default_path = original


@pytest.fixture(autouse=True)
def _isolate_research_store(tmp_path_factory):
    """No test writes to the live research registry.

    Same shape and same reason as `_isolate_default_store` above: the default
    must never resolve to `~/lloyd/research.db`, because a test that proposes
    a topic would otherwise put it in front of the deep-research worker. Tests
    that want a registry call `research_store.configure(...)` themselves.
    """
    from app import research_store
    original = research_store._default_path
    research_store.reset()
    research_store._default_path = _fresh_scratch_dir(tmp_path_factory, "research") / "research.db"
    yield
    research_store.reset()
    research_store._default_path = original


@pytest.fixture(autouse=True)
def _isolate_background_records(tmp_path_factory, monkeypatch):
    """No test writes a session or an event log into the live tree.

    Recording became universal on 2026-09-10: every autonomy run and every
    `run_prompt_on_primary` worker turn now writes a session JSON and an event
    log. A test that drives one of those paths — and several do, for reasons
    that have nothing to do with recording — would otherwise leave a real
    transcript in `~/lloyd/sessions/`, where it shows up in the history list,
    in session recall and in the retention sweep.

    Same shape as the two isolators above: the *default* never resolves to the
    production directory. A test that patches these itself still wins, because
    its `monkeypatch` runs after this fixture's.
    """
    root = _fresh_scratch_dir(tmp_path_factory, "lloyd-records")
    monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", root / "sessions")
    monkeypatch.setattr("app.event_log.EVENT_LOGS_DIR", root / "event_logs")
    monkeypatch.setattr("app.event_log.BLOBS_DIR", root / "event_logs" / "blobs")


@pytest.fixture(autouse=True)
def _isolate_usage_store(tmp_path_factory, monkeypatch):
    """No test writes a usage row into the live `usage.db`.

    `usage_store.DB_PATH` resolves from `__file__`, so in `~/lloyd` it is the
    production database behind the dashboard's token panel and its
    prefix-miss counter. Until 2026-09-10 only the chat path wrote rows; the
    background recorder writes one per run now, and several tests drive it.
    `usage_store._conn` reopens when `DB_PATH` moves, so the per-thread
    connection cache cannot carry a test's writes into the next one's file.
    """
    monkeypatch.setattr("app.usage_store.DB_PATH",
                        _fresh_scratch_dir(tmp_path_factory, "usage") / "usage.db")


@pytest.fixture(autouse=True)
def _isolate_backlog_dedupe(tmp_path_factory, monkeypatch):
    """No test appends to the live dedupe log or queries the live qmd daemon.

    `backlog_write_task` runs the write-time dedupe on every create, and its
    log path is a `Path.home()` literal. Tests that patched `BACKLOG_DIR` and
    nothing else — `test_backlog_okf_frontmatter.py`, `test_backlog_tags_shape.py`
    — wrote a real row per run and POSTed their fixture text to the daemon. On
    2026-09-13, 656 of `dedupe.jsonl`'s 1004 rows were fixtures ("A newly
    written task" 498, "Filed by a digest run" 158): the log that exists to
    tune the merge threshold was two-thirds noise.

    `dedupe_config` is pinned to the defaults so `config.yaml` cannot flip
    `merge` under a test. Test-local patches still win — their `monkeypatch`
    runs after this one — which is how `test_backlog_dedupe.py` feeds rows in.
    """
    try:
        from agent_mcp import backlog_similar as SIM
    except Exception:          # module not importable in this test's env
        return
    monkeypatch.setattr(SIM, "DEDUPE_LOG",
                        _fresh_scratch_dir(tmp_path_factory, "dedupe") / "dedupe.jsonl")
    monkeypatch.setattr(SIM, "semantic_candidates", lambda text, **kw: [])
    monkeypatch.setattr(SIM, "dedupe_config", lambda: dict(SIM.DEFAULTS))


@pytest.fixture(autouse=True)
def _recall_ranked_by_qmd_in_tests(monkeypatch):
    """No test's recall reaches the LIVE djev on GPU 2 unless it asks to (#1336).

    `agent_mcp.vault.recall_reranker()` is "djev" whenever `djev.enabled` is on in
    the live config, and a test that stubs qmd's reply with two rows or more would
    then send a real ranking to :8011 — production load and a result that depends
    on a GPU. Pinned to the cross-encoder path the existing recall tests were
    written against; `tests/test_recall_djev_ranker.py` opts back in, with djev
    stubbed.
    """
    import agent_mcp.vault as _vault
    monkeypatch.setattr(_vault, "RECALL_RERANKER", "qmd")
    # Same reason, other engine: config.yaml turns the topics merge on (#1456),
    # which drafts on the LIVE primary. `tests/test_recall_topics_merge.py` sets
    # the mode itself through config, which this block only defaults.
    monkeypatch.setitem(__import__("app.config", fromlist=["CONFIG"]).CONFIG,
                        "vault_recall", {"topics_merge": "off"})
    yield


@pytest.fixture(autouse=True)
def _entity_seeding_off_in_tests(monkeypatch):
    """Recall tests seed lexically unless they ask otherwise (#1486).

    `retrieval.entity_seeding` is on in the live config, and its semantic half
    would load a 0.6B embedder and read the production entity-vector index from
    any test that reaches `_vault_recall`. The env switch (not a monkeypatch) so
    the live-corpus subprocesses inherit it too; the tests of the feature patch
    `entity_linker.seeding_config` or clear the variable for their subprocess.
    """
    monkeypatch.setenv("LLOYD_ENTITY_SEEDING", "0")
    # #1485: the episodic floor too, so recall tests keep the request they pin
    # whatever `retrieval.recall.episodic_floors` says; its own tests override.
    monkeypatch.setenv("LLOYD_RECALL_EPISODIC", "0")


# Placed here rather than beside `_isolate_backlog_dedupe` forty lines above
# because prose elsewhere in the repo names `tests/conftest.py:819` — the line
# above — as an ABSOLUTE number, and the citation-liveness nodes grade the file as
# it stands. `tests/test_backlog_unattended.py::
# test_the_runtime_root_exception_is_documented_and_sits_below_the_cited_lines`
# records what happens otherwise: `SM_20261117_193757` was gate-refused for
# reddening five such nodes with a diff that inserted a helper a thousand lines
# above the constants it cited. Anything this file gains goes below those cites.
@pytest.fixture(autouse=True)
def _isolate_automod_backlog(tmp_path_factory, monkeypatch):
    """No test files a real backlog item into the human's board (#4488).

    `scripts.automod.backlog` binds `BACKLOG_DIR = vault_root() / "backlog"` at
    import, and `vault_root()` is `Path.home() / "obsidian"` unless overridden.
    Inside an automod round `$HOME` is the round home, whose `obsidian` is a
    symlink into the house vault — `scripts/automod/worktree.py::HOME_LINK_SKIP`
    skips `lloyd` and `lloyd-data`, not `obsidian` — so any test that reaches the
    module's writer with no `backlog_dir=` creates a real item on Alan's board.
    Item #4487 is one: 6 KB, `status: done`, its title and both of its owed rows
    verbatim fixture strings from `tests/test_owed_check.py`, filed with no ledger
    row for the loop that filed it, and it cost a sweep pass plus a triage turn to
    discover it was never a request.

    Per-file patches cannot close that hole. `tests/test_owed_check.py` and
    `tests/test_backlog_unattended.py` do patch the global, and
    `tests/test_backlog_red_tree.py` borrows the latter's fixture — but 25 test
    files import `scripts.automod.backlog` and never name `BACKLOG_DIR`, clean only
    because they happen not to call a writer, and none of them covers an in-process
    probe. So the default moves here, where the suite's other `_isolate_*` fixtures
    put it: `_isolate_backlog_dedupe` above is the same failure class on the dedupe
    log, whose docstring counts 656 of 1004 rows as fixtures.

    A test that wants its own board still wins — its `monkeypatch` runs after this
    one's, and an explicit `backlog_dir=` never passed through this global. What a
    test-local patch can no longer do is point the board back at the house and
    write: `scripts.automod.backlog.refuse_live_board_write` refuses that before a
    file is born, and the loop's own production writers, which have no
    `PYTEST_CURRENT_TEST`, file the live board exactly as they did.

    `tests/test_automod_backlog_isolation.py` is the check, including the child
    pytest run with `HOME` at a fake home whose `obsidian` is a symlink.
    """
    try:
        from scripts.automod import backlog as AUTOMOD_BACKLOG
    except Exception:          # module not importable in this test's env
        return
    monkeypatch.setattr(AUTOMOD_BACKLOG, "BACKLOG_DIR",
                        _fresh_scratch_dir(tmp_path_factory, "automod-backlog"))


@pytest.fixture(autouse=True)
def _fact_write_gate_off_in_tests(monkeypatch):
    """Fact writes in tests never ask the live djev (#1487).

    `knowledge_graph.write_gate.mode` is `noop` in the live config, and every
    `_fact_add` would otherwise put a djev read in front of a fixture's write.
    The gate's own tests arm it with `monkeypatch.setenv(gate.MODE_ENV, …)` and a
    fake `djev.ask_sync`, which overrides this.
    """
    monkeypatch.setenv("LLOYD_FACT_WRITE_GATE", "off")


@pytest.fixture(scope="session", autouse=True)
def _isolate_djev_shadow(tmp_path_factory):
    """No test appends a row to the log the djev floors are calibrated from.

    `~/.local/state/lloyd-djev/shadow.jsonl` is what `eval/djev/replay.py
    --floors` reads, and step 5 of `architecture/djev.md` §9.3 is "let the
    shadow rows accumulate, then set the floor from them" — a corpus that is
    mostly fixtures yields a floor set from fixtures. Its three paths are
    `Path.home()` literals bound at import (`app/djev_shadow.py:68-71`), and
    three seams (`agent_mcp/backlog.py:561`, `agent_mcp/vault.py:1289`,
    `scripts/memory/entity_semantic_gate.py:225`) call the recorder from code
    that has no idea a test is running. Re-measured 2026-09-21 08:19Z over the
    live log: 36 of its 44 `dedupe` rows carried one of two fixture titles and
    27 of its 32 `rerank` rows carried an empty `meta`, in a file six hours
    old — nothing decays, `_write()` only appends.

    SESSION scope, not per test, because the recorder's worker is a daemon
    thread that drains whenever it likes and `_write()` re-reads `SHADOW_LOG`
    at write time (`:295`). `tests/test_djev_shadow.py` has patched these names
    per test since the recorder landed and still leaked: after its `monkeypatch`
    tears down, the module points at the home path again and the row arrives
    there. Its own per-test patch still wins while the test runs — a narrower
    patch applied later simply covers it — and restores TO this one afterwards.

    **And deliberately no teardown, for the same reason.** The first cut of
    this fixture restored the three names on session teardown and still left a
    row in `$HOME/.local/state/lloyd-djev/shadow.jsonl` after
    `HOME=$FH pytest tests/test_backlog_dedupe.py tests/test_backlog_spawn_loop.py`:
    neither module calls `flush()`, so a job whose djev read outlasts pytest's
    teardown lands wherever the module points then, and restoring put the home
    path back exactly when a drain was in flight. Nothing reads these globals
    after the session ends — the process exits — so the restore bought nothing
    and cost the isolation. Measured after dropping it: the file is not created
    at all.

    Paths, not `LLOYD_DJEV_SHADOW=0`, because that variable is itself asserted
    on: `test_djev_rerank_arm.py::test_the_eval_mutes_the_shadow_recorder`
    reads it out of the process to prove `eval/run_eval.py`'s own `os.environ.setdefault("LLOYD_DJEV_SHADOW", "0")` set it, and an
    ambient mute makes that assertion hold with the line under test deleted. A
    redirected path silences the same writes without touching the switch.

    All three globals move together, because they are three independent leaks:
    `_write()` opens `SHADOW_LOG`, `_record_pending_drops()` writes
    `PENDING_DROPS`, and both `mkdir` `STATE_DIR`.

    #5330 adds two more, and they are the leak that matters most: a rotation now
    FOLDS the rows it cut into `shadow.corpus.jsonl`, which is the append-only
    calibration corpus `eval/djev/replay.py --floors` reads to set a floor. A test
    that rotates a fixture log without repointing it would write fixture rows into
    the one file the floors are calibrated from — permanently, because nothing ever
    rewrites it — which is #1324's defect shape with a longer half-life. Same
    reasoning as above: patched at session scope, no teardown.

    Pinned by `tests/test_djev_shadow_isolation.py`, whose child-pytest node is
    #1324's reproduction (`HOME=$FH pytest tests/test_backlog_dedupe.py
    tests/test_backlog_spawn_loop.py` must leave no shadow log in `$FH`) run as
    an assertion, so the automod gate's own full-suite run — which inherits
    `HOME` from `_child_env` — is covered by the same property.
    """
    try:
        from app import djev_shadow
    except Exception:          # module not importable in this test's env
        return
    root = tmp_path_factory.mktemp("djev-shadow")
    djev_shadow.STATE_DIR = root
    djev_shadow.SHADOW_LOG = root / "shadow.jsonl"
    djev_shadow.PENDING_DROPS = root / "dropped_at_shutdown.json"
    djev_shadow.SHADOW_CORPUS = root / djev_shadow.CORPUS_NAME
    djev_shadow.CORPUS_SOURCES = root / djev_shadow.CORPUS_SOURCES_NAME


@pytest.fixture
def worker_turn_post(monkeypatch):
    """Capture the body of a worker's loopback POST, with no backend to POST to.

    `workers.sources._common.run_prompt_in_session` is the one entry every
    session-backed source uses (`deep-research`, `youtube-digest`, `autotriage`,
    `autocode`), and what it puts in `payload["text"]` is the whole of the
    instruction the turn gets. A test cannot assert that from a stubbed
    `run_prompt_in_session` — the source's own test replaces that function, so
    anything it does downstream is invisible there. This swaps only the
    transport: the function runs unpatched through its payload build, and the
    list returned is the JSON body in request order.

    Not autouse: it replaces `httpx.AsyncClient` globally for the test, which
    is exactly what a test that is verifying a real POST wants and what every
    other test would choke on. `tests/test_session_platform_checks.py` owns the
    variant that crosses the wire for real.

    `.report(3, 5)` says what each turn's `done` event reports, consumed one
    element per POST in turn order; an element of `None` means a `done` with no
    `num_turns` key at all. Calling it is optional and every test that skips it
    gets what it always got — one turn reporting one step — because the return
    value is still the same list of bodies, read by index and length exactly as
    before. It lives on the fixture rather than in a second stub because the
    number a turn reports is the fixture's business, and `#2087` is the reason:
    the copies of this stub that sources wrote for themselves could not express
    "the turn reported 7 steps", which is why nothing pinned the step count on a
    run row until that item.
    """
    import httpx

    class _Posts(list):
        """The captured bodies, plus the knob for what each turn reports."""

        def __init__(self) -> None:
            super().__init__()
            self._report: list = []
            self._configured = False

        def report(self, *num_turns) -> "_Posts":
            self._report = list(num_turns)
            self._configured = True
            return self

        def _next(self):
            """What the next turn's `done` reports, and loudly if it shouldn't.

            A test that scripts `(3, 5)` and then gets a third turn has a wrong
            expectation, not a stubbed environment: silently answering `1` would
            shift the sum the test is asserting and read as a product bug. So the
            exhaustion is an error, and only once `report()` has been called — a
            test that never configured anything keeps the historical answer.
            """
            if self._report:
                return self._report.pop(0)
            if self._configured:
                raise AssertionError(
                    "worker_turn_post.report() was given "
                    f"{self._report!r} and has run out, so the job ran more turns "
                    "than the test scripted — fix the test, do not assume 1")
            return 1

    captured = _Posts()

    class _Streamed:
        """A finished turn, in the SSE shape `_aiter_sse` parses."""

        status_code = 200

        def __init__(self, num_turns):
            self._num_turns = num_turns

        async def aread(self) -> bytes:
            return b""

        async def aiter_lines(self):
            payload = '{"response": "stubbed", "stop_reason": "end_turn"'
            if self._num_turns is not None:
                payload += f', "num_turns": {self._num_turns}'
            yield "event: done"
            yield "data: " + payload + "}"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url, json=None, headers=None):
            captured.append(dict(json or {}))
            return _Streamed(captured._next())

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return captured


@pytest.fixture()
def credential_home(tmp_path, monkeypatch):
    """A scratch `$HOME` holding one fake file at every credential-read deny root.

    #3524's two test files both need this layout, and the point of the fixture is
    what it is NOT: no test of the credential-read deny touches the real
    `~/lloyd/.env`, `~/.ssh` or `~/.config/gh` on this box. The deny roots resolve
    per call from `$HOME` (exactly like `protected_write_roots()`), so pointing
    `$HOME` here exercises the mechanism against bytes this fixture wrote.

    Alongside the roots it seeds the three paths the `youtube-digest` job actually
    reads — its bundle transcript, `lloyd/eval/lloyd_profile.md`, and an existing
    note under `obsidian/knowledge/youtube/` — plus `.env.example`, the sibling
    whose name starts like the entry and must stay readable, and a `ssh_backups`
    sibling of `~/.ssh` for the same reason.
    """
    home = tmp_path / "home"
    seed = {
        "lloyd/.env": "LLOYD_TEST_SECRET=do-not-read-in-production\n",
        "lloyd/.env.example": "LLOYD_TEST_SECRET=\n",
        ".ssh/id_ed25519": "-----TEST KEY-----\n",
        ".config/gh/hosts.yml": "github.com:\n  oauth_token: test\n",
        ".openclaw/config.json": "{}\n",
        "ssh_backups/id_ed25519": "-----TEST KEY-----\n",
        "lloyd/eval/lloyd_profile.md": "# profile the video is scored against\n",
        "obsidian/knowledge/youtube/existing-note.md": "# an existing note\n",
        "bundles/b1/transcript.txt": "[00:00] hello\n",
    }
    for rel, text in seed.items():
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


#: The env file for `credential_vault`, written here so the count is visible in one
#: place. Three secret-shaped names plus three configuration names, in the same
#: 6-name shape the real `~/lloyd/.env` has on this box: the three configuration
#: names exist so a node can require that a placeholder pass changed exactly three
#: variables and not six — an all-caps env file would otherwise let a change that
#: vaulted a base URL or a model id through as "everything works".
CREDENTIAL_VAULT_ENV = """\
LLOYD_TEST_ALPHA_SECRET=alpha-real-value-0123456789
LLOYD_TEST_BETA_KEY=beta-real-value-0123456789
LLOYD_TEST_GAMMA_TOKEN=gamma-real-value-0123456789
LLOYD_TEST_DELTA_BASE_URL=https://gateway.invalid
LLOYD_TEST_EPSILON_MODEL_OPTION=fixture-model-a
LLOYD_TEST_ZETA_MODE=off
"""


@pytest.fixture()
def credential_vault(tmp_path, monkeypatch):
    """A scratch `$HOME` whose `lloyd/.env` holds fixture credentials. #3846.

    The sibling of `credential_home` above, and the same rule applies for a harder
    reason: a node that measures the placeholder pass must not measure the box's own
    secrets. `credential_home` seeds `lloyd/.env` with ONE `LLOYD_TEST_SECRET=` line,
    which is what #3524 needs (one readable path); the placeholder tests need the file
    to be a population — several secret-shaped names and several that are not — so a
    node can say "exactly these three changed, and these three did not".

    It matters under the promotion gate specifically, and not only for hygiene. The
    gate's tests rung runs pytest with `HOME` set to a round home whose `lloyd` is the
    checked-out TREE, so `Path.home()/"lloyd"/".env"` is a path that does not exist
    there: a node that counted the vaulted names off that file counted zero and then
    asserted three, and a node that hashed "the vaulted values" hashed nothing and
    passed while proving nothing. Both readings are a fixture problem, and both are
    this fixture's job to remove.

    Patching `$HOME` alone moves everything the store resolves from `~`: the env file
    (`env_file_path()` is `Path.home()/"lloyd"/".env"`) AND the credential registry
    (`store_path()` is `os.path.expanduser("~/lloyd-data/secrets/credentials.json")`),
    which is why the fixture does not also touch `$LLOYD_DATA` — the registry does not
    read that name, and a second redirect would only make it unclear which of the two
    moved. A node that wants a registry writes one at `credential_store.store_path()`,
    which lands inside this scratch tree, so no test can read or write the real one.

    The six names are ALSO put into this process's own environment, which is what
    makes a "the child's environment is unchanged apart from the three vaulted names"
    node able to say that: `app/config.py` loads `~/lloyd/.env` with
    `os.environ.setdefault`, so on a real turn the vaulted names are in the process
    env before a child is ever spawned, and a fixture that wrote only the file would
    have the placeholder pass operating on names no child env carried.
    """
    home = tmp_path / "home"
    env = home / "lloyd" / ".env"
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text(CREDENTIAL_VAULT_ENV, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for line in CREDENTIAL_VAULT_ENV.splitlines():
        key, _, value = line.partition("=")
        monkeypatch.setenv(key.strip(), value.strip())
    return home


# ── per-test scratch directories that do not scan the base temp ────────────
#
# Six autouse fixtures above each hand every test a fresh directory, and until
# 2026-11-22 they asked `tmp_path_factory.mktemp(<prefix>)` for it. That call is
# `make_numbered_dir`: it lists the WHOLE base temp to find the highest
# `<prefix>N` before it creates the next one, and nothing removes these
# directories while the session runs — so every test left six more entries
# behind for every later test to list, six times over (seven with `tmp_path`).
# The cost per test grows with the number of tests the worker has already run,
# which makes the suite's setup cost quadratic in its own size. Measured on this
# box: six `mktemp` calls cost 0.7 ms in an empty base temp, 45.5 ms at 20,000
# entries and 91.8 ms at 40,000, and a `-n 4` run of the 26,176-test suite ended
# with 22,041-53,220 entries per worker. `architecture/testing.md`, "Where the
# tests rung's time goes".
#
# Same contract as before for every caller: a new, empty, existing directory
# (mode 0700) that no other test was given, kept for the session. What changed
# is where it lives (`<basetemp>/isolate/<prefix>-<n>`, one level down, so
# `tmp_path`'s own numbering scan no longer walks them either) and how its name
# is chosen (a process-wide counter instead of a directory listing).
import itertools as _itertools

_SCRATCH_SEQ = _itertools.count()


def _fresh_scratch_dir(factory, prefix: str) -> Path:
    """A new empty directory for one test, without listing the base temp."""
    root = Path(factory.getbasetemp()) / "isolate"
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / f"{prefix}-{next(_SCRATCH_SEQ)}"
    path.mkdir(mode=0o700)       # never exist_ok: a reused name is a bug, loudly
    return path


# ── the guardian's vault-note sink, confined (#4593) ─────────────────────────
#
# `agent-services/guardian/policy.py:626` binds `VAULT_ROOT = vault_root()` AT
# IMPORT, and `Guardian.__init__` hands that constant to the alert fan-out
# (`guardian.py:569`) and to `VaultWatch` (`:576`), while the cert watch reads
# `self.repo`. The two halves can therefore sit in different trees, and any test
# that builds a real `Guardian` over its own `tmp_path` measures a throwaway
# directory and publishes the verdict into the vault ITS PROCESS resolved at
# import — the live one, because inside a round `$HOME/obsidian` is a symlink
# into the house vault and outside one it is the house vault.
#
# The result on 2026-11-25 and 2026-11-26: `memory/<day>.md` filled with
# "The tailnet TLS leaf is expired, missing or unreadable" naming a leaf under a
# pytest trial tree. On the 25th one check owned 1,952 of the file's 2,562 bytes
# (76.2 %) over 175 folded fires; on the 26th its section owned 2,614 of 2,739
# (95.4 %). The alarm can never clear: the tree it names is deleted with the
# trial, while the real pair is valid (`agent-services/cert/
# goliath.taile37041.ts.net.crt`, 4,837 B, `notAfter=Dec 19 01:16:29 2026 GMT`).
# The writer is any `tick()` on a `Guardian` whose `repo` is a tmp tree — 13 test
# files construct one and call it — which is why the default moves here, beside
# `_isolate_automod_backlog`, rather than into a per-file marker: `live_vault`
# would buy the same page quiet by deleting every guardian log-tail test from the
# self-mod lane, and the two producers named in #4593 are load-bearing tests of
# WHERE a check sits in the tick.
#
# Patching the ATTRIBUTE is the only thing that can work at this point in the
# process, and exporting `LLOYD_VAULT_ROOT` is the one thing that must not be
# done: `vault_root()` honours the variable only while the module is being
# imported, so an autouse `setenv` after import moves nothing, and
# `tests/test_guardian_sink_confinement.py:71` derives its leak target —
# `LIVE_VAULT` — from that same variable, so a suite-wide export would turn the
# suite that pins which process may write a human-facing surface into a suite
# asserting an untouched scratch directory. Both halves are pinned by
# `tests/test_guardian_sink_confinement.py::
# test_the_seam_moves_the_attribute_and_leaves_the_resolution_rule_untouched`.
_GUARDIAN_POLICY_FILE = ROOT / "agent-services" / "guardian" / "policy.py"


def _guardian_policy_module():
    """The guardian's `policy` module in this process, or None if it cannot be had.

    Looked up in `sys.modules` first: thirteen test files put `agent-services/
    guardian` on `sys.path` and `import policy` themselves, so by the time a
    fixture runs the module is usually already here. Loading it from the tree
    under test is the other half, and it is not optional —
    `tests/test_guardian_voice_loss_escalation.py:942` imports `guardian` INSIDE
    the test body, after every fixture has run, so a seam that only patched an
    already-imported module would leave that node (one of the two #4593 names)
    writing to the live vault while every other node looked confined. Registering
    it under its real top-level name is what makes a later `import guardian` bind
    the module this fixture patches; `app/harness/policy.py` is `app.harness.policy`
    and cannot be reached by that name.
    """
    module = sys.modules.get("policy")
    if module is not None:
        loaded = getattr(module, "__file__", None)
        if loaded and Path(loaded).resolve() == _GUARDIAN_POLICY_FILE.resolve():
            return module
        return None                      # a different `policy`: not ours to move
    if not _GUARDIAN_POLICY_FILE.is_file():
        return None
    import importlib.util
    try:
        spec = importlib.util.spec_from_file_location(
            "policy", str(_GUARDIAN_POLICY_FILE))
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules["policy"] = module   # before exec: a sibling's `import policy`
        spec.loader.exec_module(module)
        return module
    except Exception:                    # noqa: BLE001 - an importable tree is not owed
        sys.modules.pop("policy", None)
        return None


@pytest.fixture(scope="session")
def guardian_sink_vault(tmp_path_factory) -> Path:
    """The scratch vault every confined alarm of this session lands in.

    Shaped like a real vault on purpose: `Notifier._daily_note_path`
    (`notify.py:1570`) answers None for a vault with no `memory/`, so a sink
    aimed at an empty directory writes nothing anywhere and every "the live vault
    is untouched" below would be the zero of a scan that could not have found
    anything. With `memory/` present an alarm that fires has exactly one place to
    land, and a node can read its own section back out of it.

    One per session rather than one per test because the note IS the incident
    state — `resolve` and the fold counter are read back off the file, never held
    in process memory — so a per-test vault would model a guardian that restarts
    between every tick.
    """
    vault = Path(tmp_path_factory.getbasetemp()) / "guardian-sink-vault"
    (vault / "memory").mkdir(parents=True, exist_ok=True)
    return vault


@pytest.fixture(autouse=True)
def _no_assistant_loop_in_tests(monkeypatch):
    """The assistant loop (`app/assistant_loop.py`) fires reminders and polls the
    live calendar through a Thunderbird bridge it spawns. A test that runs the
    backend's lifespan must start neither; the loop's own tests drive one pass at
    a time with fakes instead of starting it."""
    monkeypatch.setenv("LLOYD_ASSISTANT_LOOP", "0")


@pytest.fixture(autouse=True)
def _guardian_vault_note_sink_to_scratch(guardian_sink_vault, monkeypatch):
    """No pytest process appends a guardian alarm to the human's daily note (#4593).

    The attribute, not the environment variable, and for the reason in the header
    above: `policy.VAULT_ROOT` is bound at import, so it is the only handle that
    still exists when a test runs. A test that wants its own vault still wins —
    its `monkeypatch.setattr(policy, "VAULT_ROOT", ...)` runs after this one's,
    which is what `tests/test_guardian_vaultwatch.py:163-164` already does.

    Confined in the SINK and nowhere near a check: `check_cert_expiry` still
    answers `absent` for a cert directory holding no pair, which is also the
    reading of a leaf that was never minted at all (`guardian.py:1898-1902`), so
    silencing it there would be the false negative the watch exists to catch.
    `tests/test_guardian_cert_expiry.py::
    test_the_absent_leaf_still_pages_under_the_confined_sink` is that line.
    """
    module = _guardian_policy_module()
    if module is None:
        return
    monkeypatch.setattr(module, "VAULT_ROOT", str(guardian_sink_vault))


# ── In-session node verdicts, for a node that grades its own file (2026-12-24) ──────────
#
# `tests/test_architecture_coverage_doc_claims.py::test_the_gate_selection_drops_nothing_and_the_named_node_passes`
# asserts that every other node of its file PASSED under the gate's mark expression. It
# answered that by running the whole file again as a child pytest — 210 s of the file's
# 373 s on the 2026-12-23 gate junit, paid again by every serial re-ask, base probe and
# reconfirm — when the session running it had just produced those verdicts itself. So each
# node's phase reports are recorded here as they are made, an `after_its_file` node is moved
# behind the rest of its module, and `session_node_verdicts` hands it what this process saw.
# A run that did not collect every node it needs still has the child run.

_SESSION_NODE_REPORTS: dict[str, list[tuple[str, str, bool]]] = {}
_SESSION_SKIP_REASONS: dict[str, str] = {}


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "after_its_file: run this node after every other node of its module, so it can read "
        "their verdicts from `session_node_verdicts` (tests/conftest.py)")


def pytest_collection_modifyitems(config, items):
    """Move each `after_its_file` item behind the last item of its own module."""
    for item in [it for it in items if it.get_closest_marker("after_its_file") is not None]:
        items.remove(item)
        last = max((i for i, it in enumerate(items)
                    if getattr(it, "module", None) is getattr(item, "module", object())),
                   default=None)
        items.insert(len(items) if last is None else last + 1, item)


def pytest_runtest_logreport(report):
    """Record each phase report by node id as `(when, outcome, was_xfail)`."""
    _SESSION_NODE_REPORTS.setdefault(report.nodeid, []).append(
        (report.when, report.outcome, bool(getattr(report, "wasxfail", False))))
    if report.skipped and isinstance(report.longrepr, tuple) and len(report.longrepr) == 3:
        _SESSION_SKIP_REASONS[report.nodeid] = str(report.longrepr[2])


def _node_verdict(phases: list[tuple[str, str, bool]]) -> str:
    """One word for a node's phases: passed, failed, skipped, xfailed or incomplete."""
    if any(xfail for _when, _outcome, xfail in phases):
        return "xfailed"
    outcomes = [outcome for _when, outcome, _xfail in phases]
    if "failed" in outcomes:
        return "failed"
    if "skipped" in outcomes:
        return "skipped"
    if any(when == "call" and outcome == "passed" for when, outcome, _x in phases) \
            and any(when == "teardown" for when, _o, _x in phases):
        return "passed"
    return "incomplete"


@pytest.fixture
def session_node_verdicts() -> dict[str, str]:
    """`{nodeid: verdict}` for every node this process has finished so far."""
    return {nid: _node_verdict(phases) for nid, phases in _SESSION_NODE_REPORTS.items()}


@pytest.fixture
def session_skip_reasons() -> dict[str, str]:
    """`{nodeid: "Skipped: <reason>"}` for every node this process has seen skip."""
    return dict(_SESSION_SKIP_REASONS)
