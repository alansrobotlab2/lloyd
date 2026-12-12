"""The properties added after the 2026-09-06 review of the self-modification loop.

Every test here pins a failure that was reachable in the shipped design and
that no existing test could see. They are grouped by the question they answer:

  * can the loop be driven by the AGENT, not just by a human at a terminal?
  * does a rollback destroy work it was never asked to judge?
  * can the watchdog survive performing its own rescue?
  * does a check that reports "healthy" have any way to say otherwise?

The common shape of the bugs below is a mechanism that looks like it is doing
something and is structurally incapable of it — a knob nothing reads, a
detector keyed on state that has already been deleted, a floor satisfied by a
suite that ran nothing. Tests that only exercise the happy path cannot find
those, so most of what follows asserts a negative.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GUARDIAN_DIR = ROOT / "agent-services" / "guardian"
sys.path.insert(0, str(GUARDIAN_DIR))

import detect      # noqa: E402
import gstate      # noqa: E402
import policy      # noqa: E402
import rollback as rb  # noqa: E402

from scripts.automod import state as S  # noqa: E402

@pytest.fixture(autouse=True)
def _qmd_config_dir_is_a_tmp_dir(tmp_path, monkeypatch):
    """#3158: taking a pin now GENERATES `<name>.yml` in the qmd config dir, so a
    test that drives `PinnedCorpus.__enter__` without naming a config dir would
    generate into the operator's real `~/.config/qmd` — a test writing the live
    machine's corpus config. Redirect the module to a per-test directory (a test
    that names its own still wins, since its `setenv` runs after this fixture);
    with no `index.yml` inside, the sync records a refusal and writes nothing,
    which is the behaviour these tests were written against.
    """
    monkeypatch.setenv("QMD_CONFIG_DIR", str(tmp_path))



def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=False)


@pytest.fixture()
def isolated_state(tmp_path, monkeypatch):
    """Point the state module at a scratch dir. Never the live one — on the
    way OUT as well as on the way in.

    The teardown used to `delenv` and reload. A reload re-reads the
    environment, so with the variable deleted `S.STATE_DIR` came back as
    `~/.local/state/lloyd-automod` and stayed there for **every test that ran
    after this file**, the gate's tests rung included: `gate._child_env` sets
    `LLOYD_AUTOMOD_STATE` precisely so candidate tests cannot reach the
    production ledger, and this fixture unset it one file into the run. From
    2026-09-09 to 2026-09-18 that was latent, then it cost twice in a day —
    `land_failed` rows for a fixture round (`SM_L`) in the live ledger, and
    `test_a_landing_owns_its_marker…` spinning in `round._land_lock` for as
    long as PRODUCTION had a promotion under observation (822 s in one run).
    Restore what was there; `tests/conftest.py` guarantees something was.
    """
    import importlib
    before = os.environ.get("LLOYD_AUTOMOD_STATE")
    monkeypatch.setenv("LLOYD_AUTOMOD_STATE", str(tmp_path / "state"))
    importlib.reload(S)
    S.ensure_dirs()
    yield tmp_path / "state"
    if before is None:
        monkeypatch.delenv("LLOYD_AUTOMOD_STATE", raising=False)
    else:
        monkeypatch.setenv("LLOYD_AUTOMOD_STATE", before)
    importlib.reload(S)


@pytest.fixture()
def repo(tmp_path):
    """A repo with parent A, promotion B, and a later human commit C."""
    r = tmp_path / "lloyd"
    (r / "app").mkdir(parents=True)
    git(r.parent, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    (r / "app" / "mod.py").write_text("VALUE = 'A'\n", encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "A")
    a = git(r, "rev-parse", "HEAD").stdout.strip()

    (r / "app" / "mod.py").write_text("VALUE = 'B'\n", encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "B: the promotion")
    b = git(r, "rev-parse", "HEAD").stdout.strip()

    # A nightly job commits straight to live `main` during the window.
    (r / "app" / "nightly.py").write_text("KEEP = True\n", encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "C: unrelated nightly work")
    c = git(r, "rev-parse", "HEAD").stdout.strip()
    return {"path": r, "a": a, "b": b, "c": c}


# ===========================================================================
# 1. The loop has to survive being driven by the agent
# ===========================================================================

def test_a_detached_child_escapes_its_parents_process_group(tmp_path):
    """The single defect that made the autonomous path unusable.

    A landing restarts lloyd-mcp, and when driven from an MCP tool the
    promoter runs INSIDE lloyd-mcp. Both supervisor confs set
    `stopasgroup`/`killasgroup`, so supervisord signals the whole process
    group — killing the promoter partway through its own restart. The tree is
    already fast-forwarded, the aggregator is stopped, the backend serves old
    code with no tools, and `current.json` is stuck in `landing`, which the
    guardian is explicitly told to ignore. Nothing watches it, nothing reverts.

    A new session is precisely what a process-group signal cannot reach.
    """
    log = tmp_path / "child.log"
    pid = S.spawn_detached([sys.executable, "-c", "import time; time.sleep(30)"], log)
    try:
        assert os.getsid(pid) != os.getsid(0), "child shares our session; a group kill takes it"
        assert os.getpgid(pid) != os.getpgid(0), "child shares our process group"
    finally:
        os.kill(pid, 9)


def test_the_detached_child_survives_a_group_kill(tmp_path):
    """The same property, demonstrated the way supervisord would do it."""
    log = tmp_path / "child.log"
    pid = S.spawn_detached([sys.executable, "-c", "import time; time.sleep(30)"], log)
    try:
        os.killpg(os.getpgid(0), 0)          # our group exists and is signalable
        assert os.getpgid(pid) != os.getpgid(0)
        os.kill(pid, 0)                       # still alive, in its own group
    finally:
        os.kill(pid, 9)


def test_the_master_switch_covers_the_cli_not_only_the_tool(isolated_state, tmp_path):
    """`automod.enabled` was checked in the MCP wrapper alone.

    The skill's own worked examples drive `python -m scripts.automod.round`,
    so "the loop ships inert" was true of the surface nobody used and false of
    the one they did.
    """
    (tmp_path / "config.yaml").write_text("automod:\n  enabled: false\n", encoding="utf-8")
    assert S.is_enabled(tmp_path) is False
    with pytest.raises(S.AutomodDisabled):
        S.require_enabled("land a round", tmp_path)

    (tmp_path / "config.yaml").write_text("automod:\n  enabled: true\n", encoding="utf-8")
    assert S.is_enabled(tmp_path) is True
    S.require_enabled("land a round", tmp_path)          # does not raise


def test_a_missing_config_reads_as_disabled(tmp_path):
    """Fail closed. An unreadable config must not enable a live promotion."""
    assert S.is_enabled(tmp_path / "nope") is False


def test_worker_turns_cannot_drive_the_loop():
    """`domain-research` reads arbitrary web pages into its context.

    The automod tools were advertised to every worker prompt, so the machinery
    that rewrites production sat one prompt injection away from a source whose
    whole job is ingesting untrusted text. The backlog worker was told not to
    use them in its PROMPT, which is not a control.
    """
    # The names live in `app/tool_bans.py` since X4 (2026-09-24); `_common`
    # re-exports them, and must hand out the same tuples, not a copy that
    # could drift.
    src = (ROOT / "app" / "tool_bans.py").read_text()
    for tool in ("automod_start", "automod_gate", "automod_land", "automod_rollback"):
        assert tool in src, f"{tool} is not disallowed for worker turns"
    import app.tool_bans as TB
    import workers.sources._common as C
    assert C.WORKER_AUTOMOD_BAN is TB.WORKER_AUTOMOD_BAN
    assert C.WORKER_GRANT_MINT_BAN is TB.WORKER_GRANT_MINT_BAN


def test_subagents_cannot_drive_the_loop():
    """A Task runs inside the aggregator a landing restarts.

    It reads the workers' shared ban (`app/tool_bans.py`) rather than a private
    copy, which had fallen four names behind (review 2026-09-24, D4); the ban's
    own contents are pinned by `test_worker_turns_cannot_drive_the_loop`.
    """
    from app.tool_bans import WORKER_AUTOMOD_BAN
    src = (ROOT / "agent_mcp" / "builtin_task.py").read_text()
    assert "for name in WORKER_AUTOMOD_BAN" in src, (
        "builtin_task no longer disallows the shared automod ban")
    for tool in ("automod_start", "automod_land", "automod_rollback"):
        assert tool in WORKER_AUTOMOD_BAN


def test_the_drain_endpoint_is_loopback_only():
    """Its only legitimate caller is the promoter, on this box.

    `server.py`'s auth middleware enforces the client-cert allowlist only when
    a fingerprint is actually forwarded, so on the tailnet this was an
    unauthenticated way to make the backend refuse every turn for 10 minutes.
    """
    src = (ROOT / "app" / "routers" / "automod.py").read_text()
    assert "_is_loopback" in src and "loopback-only" in src


# ===========================================================================
# 2. A rollback must not destroy work it was never asked to judge
# ===========================================================================

def test_a_surgical_revert_keeps_later_commits(repo):
    """The 26-commit incident, one level down.

    There the wrong TARGET was chosen. Here the right target is reached by the
    wrong ROUTE: `reset --hard` to the promotion's parent is only correct
    while HEAD still IS the promotion, and nightly jobs commit straight to
    live `main` during the 15-minute window.
    """
    r = repo["path"]
    new_head = rb.revert_commit(str(r), repo["b"])

    assert new_head not in (repo["a"], repo["b"], repo["c"])
    # The promotion is undone...
    assert (r / "app" / "mod.py").read_text() == "VALUE = 'A'\n"
    # ...and the unrelated nightly work is still there.
    assert (r / "app" / "nightly.py").exists(), "a rollback ate work it never judged"
    assert rb.head_branch(str(r)) == "refs/heads/main"
    assert rb.commits_between(str(r), repo["c"], new_head) == 1


def test_a_conflicting_revert_raises_rather_than_guessing(repo):
    """Overlapping later work has no safe automatic answer, so escalate."""
    r = repo["path"]
    (r / "app" / "mod.py").write_text("VALUE = 'C-touched-the-same-line'\n", encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "D: conflicts with the revert")
    with pytest.raises(rb.RollbackError):
        rb.revert_commit(str(r), repo["b"])
    # And it must not leave a revert half-applied.
    assert not git(r, "status", "--porcelain").stdout.strip()


def test_the_denylist_catches_the_same_change_under_a_new_sha(isolated_state, repo):
    """Keying on the SHA alone was never going to catch anything.

    A round that is re-cut produces a new SHA for identical content and sails
    straight past. The content hash of the touched paths is the half that
    implements "do not re-land this change".
    """
    r = repo["path"]
    h_b = S.changed_tree_hash(r, repo["b"], ["app/mod.py"])
    assert h_b

    S.deny(repo["b"], tree_hash=h_b)
    assert S.is_denied(commit=repo["b"])

    # Re-derive the identical change on a fresh branch: new SHA, same content.
    git(r, "checkout", "-q", repo["a"])
    (r / "app" / "mod.py").write_text("VALUE = 'B'\n", encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "B again, re-derived")
    redone = git(r, "rev-parse", "HEAD").stdout.strip()

    assert redone != repo["b"]
    assert S.is_denied(commit=redone) is False, "different SHA, as expected"
    assert S.is_denied(tree_hash=S.changed_tree_hash(r, redone, ["app/mod.py"])) is True


def test_a_tree_hash_that_git_cannot_answer_is_not_a_denial(isolated_state, repo):
    """Refusing to promote because git hiccuped is worse than the bug."""
    assert S.changed_tree_hash(repo["path"], repo["b"], []) is None
    assert S.changed_tree_hash(repo["path"], "0" * 40, ["app/mod.py"]) is None
    assert S.is_denied(tree_hash=None) is False


def test_the_writer_drain_ignores_readers_and_log_holders(tmp_path):
    """The old predicate was "cwd is under the repo", true of every shell.

    It was therefore never empty: the drain burned its full 20s on every
    rollback and logged 44 pids that meant nothing, so the one thing it
    existed to detect was invisible inside the noise. Scoping matters as much
    as the fd check — supervisord holds `logs/server.err` open for append
    forever, so an unscoped scan just swaps one always-true predicate for
    another.
    """
    repo = tmp_path / "lloyd"
    (repo / "app").mkdir(parents=True)
    (repo / "logs").mkdir()
    (repo / "app" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "logs" / "server.err").write_text("", encoding="utf-8")
    watch = ("app", "agent_mcp", "workers", "scripts", ".git")
    # skip_pids=() so this process can be its own subject; production excludes
    # the guardian itself, which holds the repo open to tag/stash/reset.
    def holders():
        return rb.repo_write_holders(str(repo), watch, skip_pids=())

    with open(repo / "app" / "mod.py", "r"):                     # a READER
        assert os.getpid() not in holders(), "a reader cannot corrupt a checkout"
    with open(repo / "logs" / "server.err", "a"):                # a LOG writer
        assert os.getpid() not in holders(), "supervisord holds this open forever"
    with open(repo / "app" / "mod.py", "a"):                     # a CODE writer
        assert os.getpid() in holders(), "the one case the drain exists for"


# ===========================================================================
# 3. The watchdog has to survive performing its own rescue
# ===========================================================================

def test_wait_healthy_beats_the_watchdog_while_it_waits():
    """WATCHDOG=1 was sent once per loop iteration, and a rollback IS one.

    Two blocking stops plus a 90s health wait comfortably exceeds the unit's
    WatchdogSec=90, so systemd killed the guardian mid-rescue, restarted it,
    and the resume path began the same rollback again — a loop that can never
    reach BROKEN, in exactly the case BROKEN exists to report.
    """
    import probes
    beats = []
    ok, _ = probes.wait_healthy("http://127.0.0.1:1/nothing", 2.0, 0.2,
                                interval=0.2, on_tick=lambda: beats.append(1))
    assert ok is False
    assert beats, "no watchdog ping during the wait"


def test_the_beat_is_tied_to_progress_not_a_background_thread():
    """A thread pinging on its own would defeat the point: a HUNG guardian
    would keep the watchdog satisfied forever."""
    src = (GUARDIAN_DIR / "guardian.py").read_text()
    assert "def _beat" in src
    assert "threading" not in src, "a heartbeat thread would hide a hung guardian"


def test_a_stale_rollback_request_is_discarded_not_obeyed():
    """It reasoned about state that has since moved on."""
    src = (GUARDIAN_DIR / "guardian.py").read_text()
    assert "ROLLBACK_REQUEST_MAX_AGE_SECONDS" in src
    assert policy.ROLLBACK_REQUEST_MAX_AGE_SECONDS > 0


def test_a_rollback_request_round_trips(isolated_state):
    S.request_rollback(reason="because", trigger="regression",
                       target="a" * 40, commit="b" * 40,
                       changed_paths=["app/x.py"])
    back = S.read_rollback_request()
    assert back["target"] == "a" * 40 and back["commit"] == "b" * 40
    assert back["changed_paths"] == ["app/x.py"]
    S.clear_rollback_request()
    assert S.read_rollback_request() is None


def test_nothing_inside_the_blast_radius_rolls_back_inline():
    """The backend and the aggregator are both STOPPED by a rollback.

    Calling it inline meant issuing the stop that kills your own caller and
    then never reaching `git reset`: the stack goes down and the tree does not
    move, which is worse than either doing it or not doing it.
    """
    for rel in ("agent_mcp/automod.py", "workers/sources/automod_regression.py"):
        src = (ROOT / rel).read_text()
        assert "_rollback_inline(" not in src, f"{rel} still reverts inline"
        assert "request_rollback" in src, f"{rel} does not hand the rollback over"


# ===========================================================================
# 4. Predicates that could not say "unhealthy"
# ===========================================================================

def _running(**kw):
    d = {"statename": "RUNNING", "start": 0}
    d.update(kw)
    return d


def _down(**kw):
    base = dict(now=1e9, grace=1.0, probe_fail_streak=0, probe_threshold=3,
                start_history=[], crash_loop_starts=3, crash_loop_window=180.0)
    base.update(kw)
    info = base.pop("info", _running())
    return detect.process_down(info, **base)


def test_a_degraded_aggregator_is_not_a_dead_one():
    """A 503 from /health means "some module is degraded" and it ANSWERED.

    Counting that as a refused connection gave a closed Thunderbird bridge
    three ticks to look like a dead aggregator, while the careful
    newly-degraded-since-LKG check sat after the down predicate and never got
    a vote.
    """
    down, why = _down(probe_http_streak=3, probe_http_threshold=policy.PROBE_HTTP_ERROR_STREAK)
    assert down is False, why


def test_a_backend_parked_in_degraded_eventually_counts():
    """It is alive, but a router that never mounted is a real bad promotion."""
    down, why = _down(probe_http_streak=policy.PROBE_HTTP_ERROR_STREAK,
                      probe_http_threshold=policy.PROBE_HTTP_ERROR_STREAK)
    assert down is True and "non-200" in why


def test_the_three_probe_budgets_are_ordered_by_what_they_mean():
    """Refused is the shortest: nothing listening needs no patience. Busy and
    answering-badly both get wider budgets (timeout in seconds, 503 in ticks)."""
    tick = policy.TICK_SECONDS
    assert policy.PROBE_FAIL_STREAK * tick < policy.PROBE_TIMEOUT_BUDGET_SECONDS
    assert policy.PROBE_FAIL_STREAK < policy.PROBE_HTTP_ERROR_STREAK


def test_our_own_quarantine_stop_is_not_an_outage():
    """Flap protection stops the backend on purpose.

    Reading that back as death produced a "service down" alert every 15
    minutes for as long as the quarantine lasted.
    """
    down, _ = _down(info={"statename": "STOPPED", "start": 0}, intentional_stop=True)
    assert down is False


def test_exited_is_never_excused_by_an_intentional_stop():
    """STOPPED is somebody's deliberate stop; EXITED is the process ending."""
    down, why = _down(info={"statename": "EXITED", "start": 0}, intentional_stop=True)
    assert down is True and "EXITED" in why


def test_the_chronic_set_expires():
    """Learned once and kept forever, it describes the box as it was on first
    boot — so every recurring error that starts later is "novel" indefinitely
    and the next promotion is reverted for a failure it did not cause."""
    assert policy.CHRONIC_REFRESH_SECONDS > 0
    src = (GUARDIAN_DIR / "guardian.py").read_text()
    assert "_chronic_built_ts" in src
    assert "_chronic_loaded" not in src, "the load-once guard makes the TTL unreachable"


# ===========================================================================
# 5. Checks satisfied by having done nothing
# ===========================================================================

def test_the_test_rung_requires_tests_to_have_RUN():
    """`pytest -q` exits 0 having collected everything and run none of it.

    A collected-count floor alone is satisfied by a suite that skipped itself
    wholesale, which is one conftest line away.
    """
    from scripts.automod import gate as G
    counts = G._parse_pytest_summary("collected 1632 items\n\n1632 skipped in 2s")
    assert counts["collected"] == 1632 and counts["passed"] == 0
    assert counts["collected"] >= G.PYTEST_MIN_COLLECTED, "the old floor passes this"
    assert counts["passed"] < G.PYTEST_MIN_PASSED, "the new floor must not"


def test_skips_are_parsed_at_all():
    from scripts.automod import gate as G
    assert G._parse_pytest_summary("1600 passed, 12 skipped in 30s")["tests_skipped"] == 12


def test_the_skipped_test_count_does_not_masquerade_as_a_skipped_rung():
    """`_rung` records a rung as skipped from `data["skipped"]`, and
    `rung_tests` returns the pytest counts as its data — so a suite with three
    skipped tests recorded the whole `tests` rung as skipped on the ledger,
    where `scorecard.py` reads it. A round that ran its entire suite was
    indistinguishable from one that never ran it.
    """
    from scripts.automod import gate as G
    counts = G._parse_pytest_summary("1600 passed, 12 skipped in 30s")
    assert "skipped" not in counts, "the count must not collide with the flag"
    assert counts["tests_skipped"] == 12


def test_gate_rungs_run_candidate_code_against_scratch_state():
    """static/tests/venv ran candidate code against the LIVE state dir.

    A candidate test that forgot its isolation fixture could write a real
    BROKEN or promotions-halted flag, or append to the production audit trail,
    from inside the gate that is supposed to be read-only judgment.
    """
    from scripts.automod import gate as G
    g = G.Gate.__new__(G.Gate)
    g.round_id = "SM_TEST"
    g.worktree = Path("/tmp/nonexistent-worktree")
    env = G.Gate._child_env(g)
    assert "/lloyd-automod" not in env["LLOYD_AUTOMOD_STATE"], "points at live state"
    assert env["LLOYD_VOICE_ALERTS"] == "0"
    assert env["LLOYD_GUARDIAN_STATE"] != env["LLOYD_AUTOMOD_STATE"]


def test_the_idle_gate_can_see_turns_that_never_touch_a_session_queue():
    """Worker jobs call run_query directly.

    A landing that restarts the backend during a ten-minute research job kills
    it, and the ConnectErrors it logs on the way down land inside the window
    the error-rate detector is watching — so the promotion is reverted for the
    damage its own landing caused. That is the 2026-09-06 20:14 signature.
    """
    from app.harness.loop import active_run_count, _run_started, _run_finished
    from app.sessions_io import active_turn_summary

    before = active_run_count()
    _run_started()
    try:
        assert active_run_count() == before + 1
        assert active_turn_summary()["harness_runs"] >= 1
    finally:
        _run_finished()
    assert active_run_count() == before


def test_the_promoter_treats_a_harness_run_as_busy():
    src = (ROOT / "scripts" / "automod" / "promote.py").read_text()
    assert "harness_runs" in src, "wait_idle cannot see worker turns"


# ===========================================================================
# 6. State that has to outlive the thing that wrote it
# ===========================================================================

def test_settling_records_what_landed_and_what_it_replaced(tmp_path):
    """`current.json` is DELETED at settle.

    Anything asking "what landed recently, and what did it replace?" after the
    window closed had nothing to read — which is why the nightly quality check
    found no promotion under observation essentially always.
    """
    st = gstate.AutomodState(tmp_path)
    st.write_last_settled({"commit": "b" * 40, "parent": "a" * 40,
                           "settled_ts": time.time()})
    back = gstate.read_json(st.last_settled)
    assert back["parent"] == "a" * 40


def test_the_guardian_reads_the_eval_baseline_and_never_writes_it(tmp_path):
    """LKG has exactly one writer, and that is what makes it mean
    observed-healthy-in-production rather than measured-by-somebody."""
    st = gstate.AutomodState(tmp_path)
    gstate.write_json_atomic(st.eval_last, {"commit": "b" * 40, "overall": {"ndcg10": 0.5}})
    assert st.read_eval_last()["commit"] == "b" * 40
    assert not hasattr(st, "write_eval_last"), "the guardian must not write the measurement"

    st.set_lkg("b" * 40, eval_baseline=st.read_eval_last())
    assert gstate.read_json(st.lkg_path)["eval"]["overall"]["ndcg10"] == 0.5
    # A measurement of THIS commit reads as this commit's.
    assert gstate.read_json(st.lkg_path)["eval_for_recorded_commit"] is True


def test_the_measurement_states_which_axis_it_measured(tmp_path):
    """Clause 4 of #829, across the seam the number actually travels.

    The worker's measurement is handed to the guardian, folded into
    `last_known_good.json`'s `eval` slot, and served by `app/routers/automod.py` to
    Mission Control as the green mark beside a promotion. That slot carried seven
    query scores and nothing stating what they were scores OF, so a retrieval pass
    over pinned questions — an eval that issues no model request at all — could be
    read as evidence about behaviour. The payload is built by one function with one
    call site, so the field list is assertable without running an arm, and the
    assertion here runs the real fold into the record rather than stopping at the
    payload: a field the guardian dropped on the way in would satisfy a
    payload-only test and tell a reader nothing.
    """
    import workers.sources.automod_regression as R

    payload = R.eval_last_payload(
        commit="b" * 40, measured_at="2026-09-22T00:00:00Z", baseline_commit="a" * 40,
        stage="detached", current={"overall": {"ndcg10": 0.5}, "corpus": {}},
        pin={"queries_fingerprint": "deadbeef"}, regressed=False, reasons=[],
        latency_reading={"latency_ms_avg": 20.0}, latency_verdict=None)

    axis = payload[R.AXIS_FIELD]
    measures = axis["measures"].lower()
    assert "retrieval" in measures, axis
    assert "paired" in measures, "the paired A/B design is not stated"
    refused = " ".join(axis["does_not_measure"]).lower()
    for phrase in ("tool call", "turn count", "model decision"):
        assert phrase in refused, f"the payload never lists a {phrase} as unmeasured"
    assert "edge" in refused, "graph edge quality is not listed as uncovered"
    assert "prompt_surface" in refused, (
        "the uncovered-axis line must also say where the only loop-side check is")

    # Parity with the live gate, not just with the worker source. The worker's
    # limit block is asserted against `Gate.PROMPT_SURFACE_PATHS + PROMPT_SURFACE_
    # VAULT` in `test_automod_doc_claims`, so without this the constant shipped
    # into the record could sit on its own and drift from the trigger it describes.
    #
    # The expected list is the gate's own tuples, and the comparison is an exact
    # set equality over the names the record enumerates — never a hard-coded
    # count. #1758 is the case that proves why: the trigger gained
    # `app/prompt_surface.py`, and a `len(surfaces) == 5` written here would have
    # refused the fix from the wrong side, while a name-set read off the tuples
    # moves with the code and still refuses a name the rung does not fire on
    # (a false "we did check that surface" is the misleading direction).
    from scripts.automod.gate import Gate

    surfaces = Gate.PROMPT_SURFACE_PATHS + Gate.PROMPT_SURFACE_VAULT
    listed = [s for s in axis["does_not_measure"] if "prompt_surface" in s]
    assert len(listed) == 1, (
        f"exactly one uncovered-axis line may enumerate the trigger paths: {listed}")
    named = {tok.strip().strip("`").lower()
             for tok in listed[0].split("only for", 1)[1].split("/")
             if tok.strip().lower().endswith((".py", ".md"))}
    expected = {n.split("/")[-1].lower() for n in surfaces}
    assert named == expected, (
        f"the record's trigger list is not the gate's: omits "
        f"{sorted(expected - named)}, claims {sorted(named - expected)}")
    # Derived equality already excludes an unlisted module; these stay as the
    # named negative control — the check that fires when the *parser*, not the
    # list, is what went wrong.
    for bogus in ("run_eval.py", "loop.py", "gate.py", "messages.py"):
        assert bogus not in refused, f"the payload claims {bogus} is a prompt surface"

    st = gstate.AutomodState(tmp_path)
    st.set_lkg("b" * 40, eval_baseline=payload)
    stored = gstate.read_json(st.lkg_path)["eval"]
    assert stored[R.AXIS_FIELD]["measures"] == axis["measures"], "the fold dropped the axis"
    assert stored["pin"]["queries_fingerprint"] == "deadbeef", (
        "a test that only looked at the axis would pass while the fold dropped "
        "the measurement beside it")


class _ChangedPaths:
    """Just the one field `rung_prompt_surface` and its trigger read."""

    def __init__(self, changed):
        self.changed_paths = list(changed)


def _surface_gate(changed):
    """A Gate with only what the prompt-surface rung touches actually set.

    Same shape as `_gate` in `tests/test_gate_prompt_surface_rung.py`: the rung
    reads `report.changed_paths`, `round_id`, `item_id`, `live`, `worktree`,
    `python` and `_child_env`, and constructing the real one would shell out to
    git. `worktree` is a sibling path and not `LIVE_ROOT` for the same reason it
    is there: a gate handed one directory for both would pass any assertion about
    which tree the eval was launched from (#1790).
    """
    from scripts.automod import gate as G

    g = G.Gate.__new__(G.Gate)
    g.report = _ChangedPaths(changed)
    g.round_id = "SM_20260928_234639"
    g.item_id = 1758
    g.live = G.LIVE_ROOT
    g.worktree = (G.LIVE_ROOT.parent / "lloyd-work" / g.round_id
                  / "home" / "lloyd")
    g.python = G.LIVE_ROOT / ".venvs" / "lloyd" / "bin" / "python"
    g._child_env = lambda root=None, **_kw: {}
    return g


def test_the_invariant_module_is_itself_a_prompt_surface(monkeypatch):
    """Clause 1 of #1758: `app/prompt_surface.py` defines what the loaded
    contract may look like — `GATE_HEADS`, `LOAD_BEARING`, the three ratios,
    `MEMORY_CEILINGS` — so a round that loosened one of them changed what the
    model is told while leaving every file the model is told BY untouched. The
    `prompt_surface` rung is the only behavioural check the loop has, and this
    path was in none of the two tuples that decide it, so the rung answered
    `{"skipped": True, "reason": "not touched"}` — a quiet skip, and
    `QUIET_SKIP_RUNGS` means it wrote not even a ledger row.

    What is asserted here is the decision, on both sides: the path that defines
    the invariants now triggers, and a path that merely CONSUMES them
    (`app/memory_ceiling.py`, which reads `MEMORY_CEILINGS` through
    `app.prompt_surface`) still skips. Widening to every consumer would spend
    the live-model eval (`rung_prompt_surface`, `timeout=1800`) on six more hot
    paths, which is why the class-closure test in
    `tests/test_prompt_surface_coverage.py` closes over definition sites only.
    """
    from scripts.automod import gate as G

    # The data: the path is in the tuple that decides the rung.
    assert "app/prompt_surface.py" in G.Gate.PROMPT_SURFACE_PATHS

    # Records every command the rung issues. Asserting on the rung's reply string
    # would prove nothing: its success message is the literal `"prompt surface
    # eval: {tail(out, msg)}"`, so any text the fake returns satisfies a `"no
    # regression" in msg` assertion whether or not an eval was ever launched. The
    # behaviour clause 1 names is the eval being RUN, so the command is the thing
    # to assert on.
    calls, cwds = [], []

    def _fake_run(cmd, **kw):
        calls.append([str(c) for c in cmd])
        cwds.append(str(kw.get("cwd")))
        return types.SimpleNamespace(returncode=0, stdout="scored", stderr="")
    monkeypatch.setattr(G, "_run", _fake_run)

    # The trigger fires for the defining module…
    defining = _surface_gate(["app/prompt_surface.py"])
    assert defining._touches_prompt_surface() is True
    ok, msg, data = defining.rung_prompt_surface()
    assert ok is True
    assert data.get("skipped") is not True, (
        f"the rung still skips a diff to the invariant module: {data}")
    assert any("run_tool_choice_eval.py" in " ".join(c) for c in calls), (
        f"the rung returned a score without launching the tool-choice eval: {calls}")
    # The candidate's tree, not the live checkout (#1790): the eval imports the
    # `app/` of whichever tree its script resolved into, so a launch from
    # `LIVE_ROOT` would score the shipped prompt and call it the round's.
    assert all(cwd == str(defining.worktree) for cwd in cwds), (
        f"the eval ran outside the round's worktree, so it scored the shipped"
        f" prompt rather than this diff: {cwds}")
    assert str(G.LIVE_ROOT) not in cwds

    # …and the delta-reuse path reaches the same answer, so a round that touched
    # the file cannot be handed an earlier head's score.
    assert G.Gate._reuse_rule("prompt_surface", ["app/prompt_surface.py"]) is None

    # A consumer still skips: the trigger is the definition site, not every
    # reader of it. `calls` must not grow — a trigger that widened to consumers
    # would spend a live-model eval (`timeout=1800`) on every ordinary round.
    issued_before = len(calls)
    consuming = _surface_gate(["app/memory_ceiling.py"])
    assert consuming._touches_prompt_surface() is False
    ok, msg, data = consuming.rung_prompt_surface()
    assert ok is True and data.get("skipped") is True
    assert "not touched" in data.get("reason", "")
    assert len(calls) == issued_before, (
        f"the rung launched an eval for a consumer of the invariants: {calls[issued_before:]}")
    assert G.Gate._reuse_rule("prompt_surface",
                             ["app/memory_ceiling.py"]) == (
        "no prompt-surface path in the delta")


def test_a_carried_over_eval_says_so_in_the_record(tmp_path):
    """Clause 5 of #829: the slot must not be able to pose as this promotion's
    baseline.

    `guardian.py` folds a measurement only when it was taken for exactly the commit
    being recorded, and `set_lkg` otherwise keeps the previous slot — carrying is
    right, a promotion that has not been measured yet must not lose the measurement
    that exists. What was missing is that nothing said which of the two a reader
    was looking at. Read 2026-09-18T04:39Z the live record held commit 4a3ac776
    recorded 2026-09-17T23:51Z carrying an eval for fadbc235 measured
    2026-09-14T11:03Z: a three-day-old measurement of a different commit, in the
    slot every later "observed healthy in production" claim reads, unmarked.
    """
    st = gstate.AutomodState(tmp_path)
    st.set_lkg("a" * 40, eval_baseline={"commit": "a" * 40,
                                        "measured_at": "2026-09-14T11:03:59Z",
                                        "overall": {"ndcg10": 0.5}})
    assert gstate.read_json(st.lkg_path)["eval_for_recorded_commit"] is True

    # The next promotion settles with no measurement of its own.
    st.set_lkg("b" * 40, health={"mcp_degraded_modules": []})
    rec = gstate.read_json(st.lkg_path)
    assert rec["commit"] == "b" * 40
    assert rec["eval"]["overall"]["ndcg10"] == 0.5, "the measurement must still be carried"
    assert rec["eval_for_recorded_commit"] is False, (
        "a carried-over eval reads as this promotion's baseline")
    assert rec["eval_commit"] == "a" * 40, "the record does not say whose measurement it holds"
    assert rec["eval_measured_at"] == "2026-09-14T11:03:59Z"


def test_a_record_with_no_measurement_says_it_was_never_measured(tmp_path):
    """The third case, which a `False` would swallow.

    An empty slot and a measurement of another commit are different facts — one is
    "nobody has measured this", the other is "here is a number from somewhere else"
    — and a reader who has to infer which one happened infers wrong. `None`, not
    `False`, and the field is present either way so the question can be asked of
    every record.
    """
    st = gstate.AutomodState(tmp_path)
    st.set_lkg("a" * 40)
    rec = gstate.read_json(st.lkg_path)
    assert rec["eval"] == {}
    assert "eval_for_recorded_commit" in rec, "a fresh record must answer the question too"
    assert rec["eval_for_recorded_commit"] is None
    assert rec["eval_commit"] is None


def test_the_bless_route_stamps_the_same_attribution_the_guardian_does(isolated_state,
                                                                      monkeypatch):
    """Clause 5 on the OTHER writer of the record.

    `bless` advances the pointer by hand when settle will not, and it writes through
    `scripts/automod/state.py:write_lkg`, not `gstate.set_lkg` — two writers, one
    file. A stamp only one of them computes would make the field answer "who wrote
    this" instead of "is this measurement of this commit", and the hand route is
    exactly where it matters: bless passes no `eval_baseline`, so it carries the
    previous slot over, and an unattributed bless would sit a stale measurement
    beside a fresh commit with nothing marking it — the #829 defect reintroduced by
    the escape hatch. The bless CLI tests stub `write_lkg` out entirely, so the
    mirror was asserted by nothing.

    Driven through the real `bless` on isolated state; the only stub is the
    backend's reported commit, an outside-world read that is not the seam.
    """
    import scripts.automod.round as R

    a = "a" * 40
    measurement = {"commit": a, "measured_at": "t1", "overall": {"ndcg10": 0.4}}
    S.write_lkg(a, eval_baseline=measurement)
    assert S.read_lkg()["eval_for_recorded_commit"] is True, (
        "a promotion that settled with its own number must say so first")

    # bless verifies against the RUNNING process before it moves the pointer, so
    # the one outside-world read is `/health`'s `commit`. Answering "the service
    # reports nothing" is the honest stub: bless then blesses `git rev-parse HEAD`
    # of the live root, and the branch under test — what `write_lkg` stamps — is
    # reached either way. Left unstubbed the test would ask the running production
    # backend which commit it serves and then bless whatever fell out.
    import scripts.automod.promote as P

    monkeypatch.setattr(P, "_get", lambda url, *a, **k: (200, {"commit": None}))
    R.bless("by hand for the test")

    rec = S.read_lkg()
    assert rec["commit"] not in (a, None), "bless did not advance the pointer"
    assert rec["eval"]["overall"]["ndcg10"] == 0.4, "bless dropped the measurement"
    assert rec["eval_for_recorded_commit"] is False, (
        "a bless carrying somebody else's measurement reads as this commit's baseline")
    assert rec["eval_commit"] == a, "the carried number no longer names its own commit"
    assert rec["eval_measured_at"] == "t1"

    # Parity with the guardian's route on the same facts: two writers, one record,
    # so the stamp must not depend on which one held the pen.
    guardian_route = gstate.AutomodState(isolated_state / "guardian-parity")
    guardian_route.set_lkg(a, eval_baseline=measurement)
    guardian_route.set_lkg(rec["commit"])
    theirs = gstate.read_json(guardian_route.lkg_path)
    for field in ("eval_for_recorded_commit", "eval_commit", "eval_measured_at"):
        assert rec[field] == theirs[field], (
            f"{field}: bless says {rec[field]!r}, the guardian says {theirs[field]!r}")


@pytest.mark.parametrize("settling", ["a" * 40, "b" * 40])
def test_settling_attributes_the_eval_slot_it_hands_out(tmp_path, monkeypatch, settling):
    """The same seam end to end, through the guardian rather than around it.

    The worker leaves a measurement for commit `a…` in `eval_last.json`; the
    guardian settles a promotion and is the only writer of the record. When it
    settles `a…` the slot is its own; when it settles `b…` the compare at
    `guardian.maybe_settle` refuses the fold, the previous slot is carried, and the
    record now says which of those happened. Asserted through `maybe_settle` on
    purpose: the comparison and the stamp live in different files, and pinning the
    stamp alone would let the two disagree without a test noticing.
    """
    import guardian as G
    import probes as P

    # Arguments from the real parser, not a hand-written namespace: this is the
    # settle path that hands out the eval slot, and a constructor that starts
    # reading a new option should make this test fail loudly rather than run
    # against a fixture that quietly stops describing a real daemon. Same route
    # the tick test uses for the same reason.
    g = G.Guardian(G.build_parser().parse_args([
        "--repo", str(tmp_path),
        "--state", str(tmp_path / "state"),
        "--guardian-state", str(tmp_path / "gstate"),
        "--supervisor-sock", "/nonexistent",
        "--programs", "lloyd-mc:lloyd-backend",
        "--no-external-alerts",
    ]))
    monkeypatch.setattr(P, "probe", lambda url, t: {
        "ok": True, "status": 200,
        "body": {"status": "ok", "degraded_modules": []}, "error": None,
        "latency_ms": 1.0})
    monkeypatch.setattr(G.gstate, "append_event", lambda *a, **k: None)

    g.state.set_lkg("a" * 40, eval_baseline={"commit": "a" * 40, "measured_at": "t1",
                                             "overall": {"ndcg10": 0.4}})
    gstate.write_json_atomic(g.state.eval_last, {"commit": "a" * 40, "measured_at": "t1",
                                                 "overall": {"ndcg10": 0.4}})
    g.maybe_settle({"commit": settling, "errors_until_ts": time.time() - 1_000_000})

    rec = gstate.read_json(g.state.lkg_path)
    assert rec["commit"] == settling
    assert rec["eval"]["overall"]["ndcg10"] == 0.4, "the measurement must survive either way"
    assert rec["eval_for_recorded_commit"] is (settling == "a" * 40)
    assert rec["eval_commit"] == "a" * 40


def test_installed_units_are_compared_against_the_repo():
    """systemd reads ~/.config/systemd/user, not the repo.

    A unit edit that was never installed is a change that looks landed and
    does nothing — for a watchdog unit, the worst kind of silent no-op.
    """
    from scripts.automod.round import _unit_drift
    assert isinstance(_unit_drift(), list)


def test_protected_service_definitions_are_actually_applied():
    """spec.py calls them protected — allowed with a drill — but nothing ever
    applied one: supervisord needs reread/update, units need installing, and
    the guardian runs a pinned snapshot re-staged only on a unit restart."""
    src = (ROOT / "scripts" / "automod" / "promote.py").read_text()
    assert "_apply_service_changes" in src
    for needed in ("reread", "update", "daemon-reload", "lloyd-guardian"):
        assert needed in src, f"{needed} is never applied after landing"


# ===========================================================================
# 7. Dead knobs
# ===========================================================================

@pytest.mark.parametrize("name", [
    "ERROR_RATE_FLOOR_PER_MIN", "ERROR_RATE_MULTIPLIER", "CUSUM_P1",
    "CUSUM_THRESHOLD", "CUSUM_P0_FLOOR", "WORKERS_DB", "CHRONIC_LOOKBACK_DAYS",
    "ADVISORY",
])
def test_policy_carries_no_knob_that_nothing_reads(name):
    """An operator tunes these expecting an effect. Each of these had none."""
    assert not hasattr(policy, name), f"policy.{name} is read by nothing"


def test_the_promotion_record_carries_no_field_nothing_reads():
    src = (ROOT / "scripts" / "automod" / "promote.py").read_text()
    guardian = (GUARDIAN_DIR / "guardian.py").read_text()
    for field in ("err_offset", "liveness_until_ts"):
        assert f'"{field}"' not in src, f"{field} is written and never read"
        assert field not in guardian


# ===========================================================================
# 8. The guardian must actually complete a tick
# ===========================================================================

def test_a_real_tick_completes_against_the_live_state(tmp_path):
    """The regression test for shipping an AttributeError into the loop.

    `tick()` catches every exception and logs "tick error (continuing)", which
    is the right shape for a watchdog — it must not die on a transient — but
    it means a plain typo degrades it to a process that runs forever and
    watches nothing. Exactly that happened when `intentional_stop` started
    calling `state.is_halted()`, which gstate did not have: the unit stayed
    `active`, the heartbeat kept updating, and no unit test noticed because
    they all exercise the predicates rather than the loop.

    So: build a real Guardian against scratch state and a supervisord that
    cannot be reached, and require a clean tick with nothing swallowed.
    """
    import guardian as G

    args = G.build_parser().parse_args([
        "--repo", str(ROOT),
        "--state", str(tmp_path / "automod"),
        "--guardian-state", str(tmp_path / "guardian"),
        "--supervisor-sock", str(tmp_path / "no-such.sock"),
        "--no-external-alerts",
    ])
    g = G.Guardian(args)

    raised = []
    real_tick = g.tick
    try:
        state = real_tick()
    except Exception as exc:            # noqa: BLE001 - that is the point
        raised.append(exc)
        state = None
    assert not raised, f"tick raised instead of completing: {raised}"
    # Unreachable supervisord is invariant 2: infrastructure, never a code trigger.
    assert state == "infra_down", state


def test_every_state_object_attribute_the_guardian_calls_exists(tmp_path):
    """A cheap structural guard against the same class of typo."""
    st = gstate.AutomodState(tmp_path)
    for name in ("lkg", "current", "floor", "rollback_target", "set_lkg",
                 "clear_current", "write_last_settled", "read_eval_last",
                 "read_rollback_request", "clear_rollback_request",
                 "is_broken", "is_halted", "set_broken", "set_halted",
                 "deny", "recent_rollbacks", "unfinished_rollback",
                 "pause_remaining"):
        assert hasattr(st, name), f"AutomodState.{name} is called but does not exist"


# ===========================================================================
# 9. The caller must stop talking after landing
# ===========================================================================

def test_landing_tells_the_caller_to_end_its_turn():
    """Found by driving the loop end to end as the agent, not from a terminal.

    The idle gate counts the CALLING turn too. An agent that lands and then
    polls `automod_status` in a loop is itself the reason the backend never
    goes idle, so the landing waits its full 15 minutes and gives up. The
    landing restarts the backend and ends that turn regardless, so the only
    correct move after `automod_land` returns is to stop.

    This is only reachable on the path that had never been exercised, which is
    the whole reason the loop was driven by the agent before being trusted.
    """
    src = (ROOT / "agent_mcp" / "automod.py").read_text()
    assert "END YOUR TURN" in src
    # ...and the tool description must not still say to poll, or the two
    # halves of the contract contradict each other.
    assert "Poll automod_status to follow it" not in src


def test_the_skill_says_to_stop_after_landing():
    skill = Path.home() / "obsidian" / "skills" / "automod-change-own-code" / "SKILL.md"
    if not skill.exists():
        pytest.skip("vault skill not present")
    text = skill.read_text()
    assert "End your turn" in text or "end your turn" in text


# ===========================================================================
# 10. The promoter's refusals, exercised rather than grepped
# ===========================================================================

@pytest.fixture()
def candidate(tmp_path):
    """A throwaway repo standing in for a round worktree."""
    r = tmp_path / "wt"
    r.mkdir()
    git(r.parent, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    (r / "f.py").write_text("A = 1\n", encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "base")
    base = git(r, "rev-parse", "HEAD").stdout.strip()
    (r / "f.py").write_text("A = 2\n", encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "gated")
    gated = git(r, "rev-parse", "HEAD").stdout.strip()
    return {"path": r, "base": base, "gated": gated}


def test_promote_refuses_a_commit_made_after_the_gate_passed(isolated_state, candidate,
                                                             monkeypatch):
    """`land` passed the base along, but the candidate HEAD was re-read from
    the worktree — so a commit made after a passing gate landed ungated."""
    from scripts.automod import promote as P
    r = candidate["path"]
    (r / "f.py").write_text("A = 3  # snuck in after the gate\n", encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "ungated")

    monkeypatch.setattr(P.S, "read_current", lambda: None)
    with pytest.raises(P.PromoteError) as exc:
        P.promote("SM_TEST", r, candidate["base"],
                  gate_report={"head": candidate["gated"]}, dry_run=True)
    assert "re-gate before landing" in str(exc.value)


def test_promote_allows_exactly_the_gated_commit(isolated_state, candidate, monkeypatch):
    """The same guard must not block the normal case.

    Asserted narrowly: the promotion still fails here, because the live tree in
    a unit test is not this scratch repo. What matters is that it does not fail
    on the gate-head check — over-mocking `subprocess` to get further patches
    the module for `worktree.git` too, which makes `W.head` return the wrong
    commit and the test pass for the wrong reason.
    """
    from scripts.automod import promote as P
    monkeypatch.setattr(P.S, "read_current", lambda: None)
    try:
        P.promote("SM_TEST", candidate["path"], candidate["base"],
                  gate_report={"head": candidate["gated"]}, dry_run=True)
    except P.PromoteError as exc:
        assert "re-gate before landing" not in str(exc), (
            "the gated commit itself was rejected as ungated")


def test_promote_refuses_while_another_promotion_is_observed(isolated_state, candidate,
                                                             monkeypatch):
    """A second landing overwrote current.json: the first never settled, and
    the new rollback target had never survived a window."""
    from scripts.automod import promote as P
    monkeypatch.setattr(P.S, "read_current", lambda: {
        "commit": "c" * 40, "state": "observing",
        "errors_until_ts": time.time() + 600})
    with pytest.raises(P.PromoteError) as exc:
        P.promote("SM_TEST", candidate["path"], candidate["base"],
                  gate_report={"head": candidate["gated"]}, dry_run=True)
    msg = str(exc.value)
    assert "under observation" in msg and "min left" in msg


def test_promote_refuses_a_change_denied_by_content(isolated_state, candidate, monkeypatch):
    """Re-deriving a reverted change under a new SHA must not walk past."""
    from scripts.automod import promote as P
    monkeypatch.setattr(P.S, "read_current", lambda: None)
    tree_hash = S.changed_tree_hash(candidate["path"], candidate["gated"], ["f.py"])
    S.deny("does-not-matter", tree_hash=tree_hash)
    with pytest.raises(P.PromoteError) as exc:
        P.promote("SM_TEST", candidate["path"], candidate["base"],
                  gate_report={"head": candidate["gated"]}, dry_run=True)
    assert "denylist" in str(exc.value)


# ===========================================================================
# 11. Applying changed service definitions
# ===========================================================================

def test_service_definition_changes_are_applied_by_kind(monkeypatch, tmp_path):
    """Each kind needs a different action, and none of them happened before.

    supervisord includes conf.d straight out of the repo and needs
    reread/update; systemd reads ~/.config/systemd/user, so a unit edited in
    the repo reached nothing at all; and the guardian runs a pinned snapshot
    re-staged only when its unit restarts. A round could pass the drill, land,
    look healthy, and leave the running system on the old definition.
    """
    from scripts.automod import promote as P
    calls = []
    monkeypatch.setattr(P, "_run", lambda argv, timeout=60.0: calls.append(
        [str(a) for a in argv]) or type("R", (), {"returncode": 0, "stdout": "",
                                                  "stderr": ""})())
    monkeypatch.setattr(P, "SYSTEMD_USER_DIR", tmp_path / "systemd")

    notes = P._apply_service_changes([
        "agent-services/supervisor/conf.d/lloyd-backend.conf",
        "agent-services/systemd/lloyd-guardian.service",
        "agent-services/guardian/policy.py",
    ])
    flat = [" ".join(c) for c in calls]
    assert any("reread" in c for c in flat), "supervisord never re-read conf.d"
    assert any("update" in c for c in flat), "supervisord never applied the change"
    assert any("daemon-reload" in c for c in flat), "systemd never reloaded"
    assert any("restart lloyd-guardian" in c for c in flat), \
        "a landed guardian change stays inert until its unit restarts"
    # The unit must actually be copied to where systemd reads it.
    assert (tmp_path / "systemd" / "lloyd-guardian.service").exists()
    assert any("installed lloyd-guardian.service" in n for n in notes)


def test_a_code_only_change_touches_no_service_machinery(monkeypatch, tmp_path):
    """The common case must not restart the watchdog for nothing."""
    from scripts.automod import promote as P
    calls = []
    monkeypatch.setattr(P, "_run", lambda argv, timeout=60.0: calls.append(argv)
                        or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    monkeypatch.setattr(P, "SYSTEMD_USER_DIR", tmp_path / "systemd")
    notes = P._apply_service_changes(["app/inner_voice/guards.py", "tests/test_x.py"])
    assert calls == [] and notes == []


# ── #2898: promoting a unit must LINK it, not write one ───────────────────────
#
# `_apply_service_changes` deployed a changed unit by writing a copy of the repo
# file into ~/.config/systemd/user. Ten units on this box are already links into
# the repo — put there by the canonical installer, `ln -sf` at
# `agent-services/setup/install-services.sh:95`, and two of the shapes it makes
# (`lloyd-guardian.service`, `lloyd-vault-backup.timer`) are `active` — so the
# copy path met its own output: a write onto a link that points at the source
# raises `shutil.SameFileError`, which is an `OSError` subclass and so was
# swallowed into a `FAILED to install` note that said the install failed when
# nothing was wrong; and a write onto a link that points ELSEWHERE followed the
# link and rewrote that foreign file, leaving the unit still linked to it. Both
# modes were reproduced with a /tmp sandbox on the shipped line before it was
# changed. These nodes pin the replacement.

#: A real unit in the repo, so `src = LIVE_ROOT / rel` finds a file. Deliberately
#: not `lloyd-guardian.service`: that name also fires the guardian restart, and these
#: nodes count what systemd is asked to do for the unit itself.
_DEPLOY_UNIT = "agent-services/systemd/lloyd-graph-backup.service"


def _stub_the_deploy_seam(P, monkeypatch, systemd_dir, calls):
    """Route the subprocess and filesystem seams of one `_apply_service_changes` call.

    `_run` must be stubbed for the suite's own guard
    (`tests/test_conftest_subprocess_guard.py:243`): an unstubbed `_run` here would
    `daemon-reload` the real session manager mid-test.
    """
    monkeypatch.setattr(P, "_run", lambda argv, timeout=60.0: calls.append(
        [str(a) for a in argv]) or type("R", (), {"returncode": 0, "stdout": "",
                                                  "stderr": ""})())
    monkeypatch.setattr(P, "SYSTEMD_USER_DIR", systemd_dir)


@pytest.mark.parametrize("deployed_before", ["absent", "an old plain file"])
def test_a_landed_unit_is_deployed_as_a_link_into_the_repo(monkeypatch, tmp_path,
                                                           deployed_before):
    """Clause 1: after a landing the deployed unit is a symlink to the tracked file.

    The two starting states are the ones a landing can meet on a box where the unit
    was never linked: absent (a new unit), or a plain file left by an earlier
    landing's copy. Both end as a link, because a copy is stale the moment the repo
    moves again while a link cannot disagree with the tracked bytes.
    """
    from scripts.automod import promote as P
    calls = []
    systemd = tmp_path / "systemd"
    _stub_the_deploy_seam(P, monkeypatch, systemd, calls)
    dst = systemd / "lloyd-graph-backup.service"
    tracked = P.LIVE_ROOT / _DEPLOY_UNIT
    if deployed_before == "an old plain file":
        dst.parent.mkdir(parents=True)
        dst.write_text("[Unit]\nDescription=the stale copy this replaces\n")

    notes = P._apply_service_changes([_DEPLOY_UNIT])

    assert dst.is_symlink(), (
        f"{deployed_before}: the deployed unit is not a symlink — a copy is a second "
        f"source of truth that goes stale on the next edit")
    assert dst.resolve() == tracked.resolve(), (
        f"the link points at {os.readlink(dst)}, not at the tracked unit")
    assert f"installed {dst.name}" in notes, (
        f"a fresh deploy must still say it installed the unit; notes were {notes}")
    assert not any("FAILED" in n for n in notes), notes
    assert any("daemon-reload" in " ".join(c) for c in calls), calls


def test_relanding_an_already_linked_unit_writes_nothing(monkeypatch, tmp_path):
    """Clause 2: the second landing is a no-op, and says so instead of failing.

    This is the state the old line could not survive: writing a copy onto a link
    that resolves to the source raises `shutil.SameFileError`, an `OSError`, which
    the `except OSError` turned into `FAILED to install` — a false alarm on every
    landing after the first, with nothing wrong and nothing delivered. The fix is
    idempotent by checking what the link RESOLVES to: a weaker test ("does the path
    exist?") would fall through to the replacing branch and write through a link
    that names a different file, which is the next node.
    """
    from scripts.automod import promote as P
    calls = []
    systemd = tmp_path / "systemd"
    _stub_the_deploy_seam(P, monkeypatch, systemd, calls)
    dst = systemd / "lloyd-graph-backup.service"
    assert "installed lloyd-graph-backup.service" in P._apply_service_changes(
        [_DEPLOY_UNIT]), "the first landing must create the link"
    target_before, link_mtime = os.readlink(dst), dst.lstat().st_mtime_ns
    unit_mtime = dst.stat().st_mtime_ns          # through the link: the repo's file

    notes = P._apply_service_changes([_DEPLOY_UNIT])

    assert os.readlink(dst) == target_before, "the link was re-created, not kept"
    assert dst.lstat().st_mtime_ns == link_mtime, (
        "the link itself was rewritten: an already-correct deploy must touch nothing")
    assert dst.stat().st_mtime_ns == unit_mtime, "bytes were written through the link"
    assert any("already linked" in n for n in notes), (
        f"the note must say the unit is already linked; notes were {notes}")
    assert not any("installed" in n or "FAILED" in n for n in notes), (
        f"a no-op must not claim to have installed anything, and must not repeat the "
        f"SameFileError alarm the copy path raised here; notes were {notes}")


def test_a_link_to_a_foreign_file_is_replaced_not_written_through(monkeypatch, tmp_path):
    """Clause 3: a deployed link naming some other file is swapped, and that file is
    left alone.

    The old copy path silently SUCCEEDED in this state: it followed the link, put
    the repo's bytes into the foreign file, and left the unit pointing at it — the
    `wrongtarget:` shape `scripts/service_health_check.py:1371` exists to report,
    made worse by an unrelated file having been overwritten by a promotion.
    """
    from scripts.automod import promote as P
    calls = []
    systemd = tmp_path / "systemd"
    _stub_the_deploy_seam(P, monkeypatch, systemd, calls)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    foreign = elsewhere / "lloyd-graph-backup.service"
    foreign.write_text("[Unit]\nDescription=a unit that lives somewhere else\n")
    bytes_before, mtime_before = foreign.read_bytes(), foreign.stat().st_mtime_ns
    systemd.mkdir()
    os.symlink(foreign, systemd / "lloyd-graph-backup.service")
    dst = systemd / "lloyd-graph-backup.service"

    notes = P._apply_service_changes([_DEPLOY_UNIT])

    assert dst.is_symlink() and os.path.realpath(dst) == os.path.realpath(
        P.LIVE_ROOT / _DEPLOY_UNIT), (
        f"the wrong-target link survived; it now names {os.readlink(dst)}")
    assert foreign.read_bytes() == bytes_before, (
        "the foreign file was written through the link — the promotion overwrote a "
        "file it was never asked to touch")
    assert foreign.stat().st_mtime_ns == mtime_before, (
        "the foreign file was opened for writing even though its bytes match")
    assert f"installed {dst.name}" in notes, notes
    assert not any("FAILED" in n for n in notes), notes


def test_a_link_that_cannot_be_made_notes_the_failure_and_still_reloads_once(
        monkeypatch, tmp_path):
    """Clause 4: an `OSError` from linking is a note, never an exception, and the
    one `daemon-reload` a touched-unit run owes systemd still happens — exactly once,
    whether one unit failed or two did.

    The reload is what makes the OTHER units' changes take effect, so a failure on
    one unit must not skip it; and it must not run per unit either, which is why
    two units are touched here and the count is asserted.
    """
    from scripts.automod import promote as P
    calls = []
    systemd = tmp_path / "systemd"
    _stub_the_deploy_seam(P, monkeypatch, systemd, calls)

    def _no_space(target, link_path, *args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(P.os, "symlink", _no_space)
    units = ["agent-services/systemd/lloyd-graph-backup.service",
             "agent-services/systemd/lloyd-graph-backup.timer"]

    notes = P._apply_service_changes(units)      # must not raise

    reloads = [c for c in calls if "daemon-reload" in " ".join(c)]
    assert len(reloads) == 1, (
        f"a touched-unit run owes systemd exactly one daemon-reload, got {reloads}")
    for rel in units:
        name = rel.rsplit("/", 1)[-1]
        assert any(n.startswith(f"FAILED to install {name}") for n in notes), (
            f"{name} failed to link and nothing says so; notes were {notes}")
    assert any("No space left on device" in n for n in notes), (
        f"the note must carry the exception, not just the unit name; notes were {notes}")


def test_the_unit_deployer_holds_no_copy_path_and_no_dead_import():
    """Clause 5: the copy is gone from the module, and removing it left no import
    behind.

    Asserted over the module text rather than by behaviour because the hazard is
    the residue: `shutil.copy2` on a unit path is exactly the line that produced
    `unitlink:… — copy:` health rows, and `import shutil` with its one use gone is
    an F401 the gate's pyflakes delta rung would catch but no test here would. The
    sweep below is that rung's check, run on the file the behaviour tests cannot
    see inside.
    """
    import ast
    src = (ROOT / "scripts/automod/promote.py").read_text(encoding="utf-8")
    assert "copy2" not in src, (
        "a copy of a unit onto a link is what raised SameFileError into a false "
        "'FAILED to install', or wrote through a link into a foreign file")
    assert "shutil" not in src, (
        "`shutil` survived only for the unit copy; an unused import is F401")
    tree = ast.parse(src)
    imported: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported[alias.asname or alias.name.split(".")[0]] = node.lineno
        elif isinstance(node, ast.ImportFrom) and node.col_offset == 0:
            for alias in node.names:
                if alias.name != "*":
                    imported[alias.asname or alias.name] = node.lineno
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    # A module bound only inside a function's `import os`-style local is still
    # "used"; the sweep only reports a name no part of the file binds.
    dead = {name: line for name, line in imported.items()
            if name not in used and name != "annotations"}
    assert not dead, (
        f"module-level imports nothing binds: {dead} — pyflakes calls this F401 and "
        f"the gate's delta rung flags findings new to the diff")


# ── #3450: a SYSTEM-scope unit must never reach the user manager ────────────────
#
# `agent-services/setup/install-services.sh` declares `SYSTEM_SCOPE_UNITS=(nvidia-power-limit.service)`
# at :60, skips each name in it at :105-107, and globs the unit directory one level
# deep at :102. The skip exists because a user-scope copy of a root-scope unit is a
# decoy: `systemctl --user restart nvidia-power-limit.service` looks like the right
# command in the middle of an Xid-79 investigation, while the thing that actually
# clamps the GPU is the hand install under `/etc/systemd/system/`.
#
# `_apply_service_changes` never read that list. It collected every changed path
# under `agent-services/systemd/` and symlinked each one at `SYSTEMD_USER_DIR /
# src.name`, so the landing of SM_20261025_103401 recorded `installed
# nvidia-power-limit.service` and put the decoy back on disk. These nodes run the
# deployer against a synthetic repo tree, because against the real tree a name the
# deployer had hardcoded and a name it parsed out of the installer are
# indistinguishable — and only the second one is what the fix promises.

#: Body for a synthetic unit file. The deployer never reads a unit's content, only
#: its path, so this is filler.
_SYNTH_UNIT = "[Unit]\nDescription=synthetic\n\n[Service]\nType=oneshot\n"

#: The installer text the deployer's scope read is graded against: the same
#: `SYSTEM_SCOPE_UNITS=(...)` shape as the real `install-services.sh:60`, which is the
#: shape `SYSTEM_SCOPE_RE` matches (`^` anchored, MULTILINE, up to the close paren).
_SYNTH_INSTALLER = """#!/usr/bin/env bash
SYSTEMD_SRC="$PROJECT_DIR/systemd"
SYSTEMD_DST="$HOME/.config/systemd/user"
SYSTEM_SCOPE_UNITS=({names})
"""


class _SynthDeploy:
    """A synthetic repo tree, installer and user unit dir for one deployer call.

    `LIVE_ROOT`, `SYSTEMD_UNIT_TREE`, `SYSTEMD_USER_DIR` and `INSTALL_SERVICES` are
    all re-bound, so the deployer's `LIVE_ROOT / rel` finds a real file it is allowed
    to link while no node here reads or writes this box's unit state — which matters,
    because this box HAS a decoy link right now, and a test that could see it could
    not tell the fix's work from the residue of the old landing.

    `_run` is stubbed for the suite's own guard
    (`tests/test_conftest_subprocess_guard.py:243`): an unstubbed `_run` would
    `daemon-reload` the real session manager mid-test.
    """

    def __init__(self, P, monkeypatch, tmp_path, scope, units):
        self.P = P
        self.repo = tmp_path / "repo"
        self.unit_dir = self.repo / "agent-services" / "systemd"
        self.unit_dir.mkdir(parents=True)
        for name in units:
            (self.unit_dir / name).write_text(_SYNTH_UNIT, encoding="utf-8")
        self.user = tmp_path / "user-units"
        self.installer = tmp_path / "install-services.sh"
        self.set_scope(*scope)
        self.calls = []
        monkeypatch.setattr(P, "LIVE_ROOT", self.repo)
        monkeypatch.setattr(P, "SYSTEMD_UNIT_TREE", self.unit_dir)
        monkeypatch.setattr(P, "SYSTEMD_USER_DIR", self.user)
        monkeypatch.setattr(P, "INSTALL_SERVICES", self.installer)
        monkeypatch.setattr(P, "_run", lambda argv, timeout=60.0: self.calls.append(
            [str(a) for a in argv]) or type("R", (), {"returncode": 0, "stdout": "",
                                                      "stderr": ""})())

    def set_scope(self, *names):
        """Rewrite the installer's `SYSTEM_SCOPE_UNITS` array — the one lever a
        deployer that restated the list instead of parsing it would ignore."""
        self.installer.write_text(_SYNTH_INSTALLER.format(names=" ".join(names)),
                                  encoding="utf-8")

    def apply(self, *rels):
        return self.P._apply_service_changes(list(rels))

    def entries(self):
        """Every path the deployer placed anywhere under the user unit dir."""
        if not self.user.is_dir():
            return []
        return sorted(p.relative_to(self.user).as_posix()
                      for p in self.user.rglob("*"))

    def reloads(self):
        return [c for c in self.calls if "daemon-reload" in " ".join(c)]


def test_a_system_scope_unit_is_skipped_while_its_user_unit_sibling_links(
        monkeypatch, tmp_path):
    """Clauses 1 and 2 together: the system-scope name is not placed, and the
    user-scope name passed in the same call still is, with exactly one reload.

    Both halves in one call is the point. A deployer that skipped everything — or that
    raised its way out of the loop — would satisfy "no `nvidia-power-limit.service` in
    the user unit dir" while leaving every real unit's change undeployed, and clause 2
    is what makes that read as a failure. The target check is the repo file the link
    must resolve to, so the control also proves the user unit went through the normal
    link-not-copy path rather than being placed some other way.
    """
    from scripts.automod import promote as P
    d = _SynthDeploy(P, monkeypatch, tmp_path,
                     scope=["nvidia-power-limit.service"],
                     units=["nvidia-power-limit.service",
                            "lloyd-graph-backup.service"])

    notes = d.apply("agent-services/systemd/nvidia-power-limit.service",
                    "agent-services/systemd/lloyd-graph-backup.service")

    assert "nvidia-power-limit.service" not in d.entries(), (
        "a unit the installer refuses to place was linked into the user manager, "
        "which is the decoy a `systemctl --user restart` under an Xid-79 finds")
    assert not any("installed nvidia-power-limit.service" in n for n in notes), notes
    skip = [n for n in notes if "nvidia-power-limit.service" in n]
    assert skip, f"the skip has to be reported, not silently done; notes were {notes}"
    assert any("system scope" in n for n in skip), (
        f"a reader of the landing row must learn WHY nothing was installed; "
        f"notes were {skip}")

    link = d.user / "lloyd-graph-backup.service"
    assert link.is_symlink(), (
        "clause 2: the user-scope unit co-changed in the same call was not linked — "
        f"the user unit dir holds {d.entries()}")
    assert os.path.realpath(link) == os.path.realpath(
        d.unit_dir / "lloyd-graph-backup.service"), os.readlink(link)
    assert "installed lloyd-graph-backup.service" in notes, notes
    assert len(d.reloads()) == 1, (
        f"systemd is owed exactly one daemon-reload per touched-unit run, got "
        f"{d.reloads()}")


def test_which_unit_is_skipped_is_what_the_installers_array_says(monkeypatch, tmp_path):
    """Clause 1's control: the skip set is the installer's array, read at call time.

    `synth-root.service` has never existed on this box, so its being skipped can only
    come from the array written here; and `nvidia-power-limit.service`, this box's one
    real system-scope unit, is LINKED in the same call once its name leaves that
    array. A deployer with the name baked in gets both halves wrong. The last block is
    the blind direction: with no array to read, the deployer cannot tell a deliberate
    gap from an ordinary unit, so it links (as it must, for the user units that depend
    on it) and says so loudly — the same "say you graded nothing" precedent as
    `check_unit_file_links`' unknown row.
    """
    from scripts.automod import promote as P
    d = _SynthDeploy(P, monkeypatch, tmp_path, scope=["synth-root.service"],
                     units=["nvidia-power-limit.service", "synth-root.service"])

    notes = d.apply("agent-services/systemd/synth-root.service",
                    "agent-services/systemd/nvidia-power-limit.service")

    assert "synth-root.service" not in d.entries(), (
        "a name only this node's installer declares was still linked, so the filter "
        "is not reading the installer")
    assert (d.user / "nvidia-power-limit.service").is_symlink(), (
        "nvidia-power-limit.service is not in the array any more, and a deployer that "
        f"hardcoded it still skipped it; entries were {d.entries()}")
    assert any("system scope" in n for n in notes), notes

    for blind in ("installer absent", "installer has no scope array"):
        if blind == "installer absent":
            d.installer.unlink()
        else:
            d.installer.write_text("#!/usr/bin/env bash\necho nothing\n",
                                   encoding="utf-8")
        notes = d.apply("agent-services/systemd/synth-root.service")
        assert (d.user / "synth-root.service").is_symlink(), (
            f"{blind}: a deployer that cannot read the list must not start skipping "
            "units it has no evidence about — the user units depend on this link")
        loud = [n for n in notes if "could not be read" in n]
        assert loud, (
            f"{blind}: it linked blind and said nothing; notes were {notes}")


def test_a_unit_below_the_system_subdirectory_is_not_flattened_into_the_user_dir(
        monkeypatch, tmp_path):
    """Clause 3: `agent-services/systemd/system/` is not a user unit directory.

    That subtree holds the root-scope units installed by hand
    (`lloyd-data-snapshot-prune.*`), and the installer's globs at
    `install-services.sh:102` are one level deep precisely so those never reach the
    user manager. The deployer matched on the `agent-services/systemd/` prefix and then
    named the destination `src.name`, which flattened the subtree into the top of the
    user unit dir — a second decoy shape, and one the health check cannot see from
    either side because its own globs are one level deep too. The user-scope sibling is
    passed in the same call so this cannot pass by placing nothing.
    """
    from scripts.automod import promote as P
    d = _SynthDeploy(P, monkeypatch, tmp_path, scope=[],
                     units=["lloyd-graph-backup.service"])
    (d.unit_dir / "system").mkdir()
    (d.unit_dir / "system" / "lloyd-data-snapshot-prune.service").write_text(
        _SYNTH_UNIT, encoding="utf-8")

    notes = d.apply("agent-services/systemd/system/lloyd-data-snapshot-prune.service",
                    "agent-services/systemd/lloyd-graph-backup.service")

    assert not (d.user / "lloyd-data-snapshot-prune.service").exists(), (
        "the loop flattened a nested path onto `src.name`, so a root-scope unit "
        "appeared at the top level of the user unit dir")
    assert "system/lloyd-data-snapshot-prune.service" not in d.entries(), (
        f"nothing under the user unit dir may hold a unit the installer never puts "
        f"there; entries were {d.entries()}")
    assert (d.user / "lloyd-graph-backup.service").is_symlink(), (
        "clause 2's shape applies here too: the nested unit is skipped, the user unit "
        "is deployed")
    assert not any(n.startswith("installed lloyd-data-snapshot-prune")
                   for n in notes), notes
    assert len(d.reloads()) == 1, d.reloads()


def test_a_decoy_link_left_by_an_earlier_landing_is_pruned_at_apply_time(
        monkeypatch, tmp_path):
    """Clause 4: the residue of an earlier landing clears itself on the next one.

    The link planted here is exactly what SM_20261025_103401 left behind: a user-unit
    entry whose target is the tracked file of a `SYSTEM_SCOPE_UNITS` unit. The call
    touches a DIFFERENT unit, because that is the real case — the decoy outlived the
    landing that made it, and the fix has to clear it whenever the loop applies unit
    changes at all. Three things are asserted beside the removal: the user unit's own
    link survives, so this is a scope prune and not a wipe; the tracked unit file is
    still on disk, so a prune that followed the link did not delete the repo's copy,
    which is the failure mode a `dst.unlink()` sitting beside `os.symlink` invites; and
    the removal is noted, so the landing row says the decoy went away.
    """
    from scripts.automod import promote as P
    d = _SynthDeploy(P, monkeypatch, tmp_path,
                     scope=["nvidia-power-limit.service"],
                     units=["nvidia-power-limit.service",
                            "lloyd-graph-backup.service"])
    d.user.mkdir(parents=True)
    decoy = d.user / "nvidia-power-limit.service"
    os.symlink(d.unit_dir / "nvidia-power-limit.service", decoy)
    keep = d.user / "lloyd-graph-backup.service"
    os.symlink(d.unit_dir / "lloyd-graph-backup.service", keep)

    notes = d.apply("agent-services/systemd/lloyd-graph-backup.service")

    assert not decoy.is_symlink() and not decoy.exists(), (
        "the decoy survived the next landing, so the user manager still offers "
        "`systemctl --user restart nvidia-power-limit.service`")
    assert keep.is_symlink() and os.path.realpath(keep) == os.path.realpath(
        d.unit_dir / "lloyd-graph-backup.service"), (
        f"a prune that also removed the user unit is not a scope prune; "
        f"entries were {d.entries()}")
    assert (d.unit_dir / "nvidia-power-limit.service").is_file(), (
        "the prune destroyed the tracked unit by acting on the target instead of the "
        "link")
    removal = [n for n in notes if "nvidia-power-limit.service" in n]
    assert removal and any("removed" in n and "system scope" in n for n in removal), (
        f"the landing row has to record that the decoy was cleared; notes were {notes}")
    assert any("already linked" in n for n in notes), notes
    assert len(d.reloads()) == 1, d.reloads()


# ── #3765: the decoy sweep is not gated on a unit-touching landing ─────────────
#
# #3450 put `_prune_system_scope_decoys` and the `daemon-reload` that follows it inside
# `if touched_units:`, so the sweep ran only on a landing that itself changed a unit
# file. The only producer of the artifact is a unit-file landing and the sweep was the
# only cleaner — on this box those two events are about a month apart: 146 promoted
# landings from 2026-10-30T22:07:11Z to 2026-11-04T15:31:28Z named no file under
# `agent-services/systemd/`, so the `nvidia-power-limit.service` link SM_20261025_103401
# left stayed `linked` and `check_unit_file_links` carried a red `decoy:` row across all
# 146, with no route to clearing it but a hand. These nodes pin the de-gated sweep: the
# installer's scope list is read on every call, the prune runs whenever that read
# succeeded, and the reload follows what actually changed under the manager.


def test_a_landing_that_changed_no_unit_still_prunes_the_decoy(monkeypatch, tmp_path):
    """#3765 clause 1: a call whose changed paths name no unit file clears a stale decoy.

    The changed path is a Python module, which is the shape of nearly every landing this
    box takes — a diff with nothing to do with units, and an entry to clear that some
    earlier landing put there. Three things are pinned beside the removal, because
    "the decoy is gone after a call that touched no unit" is equally satisfied by a
    deployer that wiped the user unit directory: the co-resident user-scope link
    survives, so this is a scope prune and not a sweep of everything; the tracked unit
    file the decoy resolved to is still on disk, so the unlink acted on the link; and
    the removal is noted, which is how a reader of the landing ledger learns the decoy
    went away rather than having never existed.
    """
    from scripts.automod import promote as P
    d = _SynthDeploy(P, monkeypatch, tmp_path,
                     scope=["nvidia-power-limit.service"],
                     units=["nvidia-power-limit.service",
                            "lloyd-graph-backup.service"])
    d.user.mkdir(parents=True)
    decoy = d.user / "nvidia-power-limit.service"
    os.symlink(d.unit_dir / "nvidia-power-limit.service", decoy)
    keep = d.user / "lloyd-graph-backup.service"
    os.symlink(d.unit_dir / "lloyd-graph-backup.service", keep)

    notes = d.apply("app/inner_voice/guards.py")

    assert not decoy.is_symlink() and not decoy.exists(), (
        "a landing that changed no unit file left the system-scope decoy in place, so "
        "the user manager still lists it — which is the state #3450's prune could only "
        f"reach on a unit-touching landing; entries were {d.entries()}")
    assert keep.is_symlink() and os.path.realpath(keep) == os.path.realpath(
        d.unit_dir / "lloyd-graph-backup.service"), (
        f"a prune that also removed the user-scope link is not a scope prune; entries "
        f"were {d.entries()}")
    assert (d.unit_dir / "nvidia-power-limit.service").is_file(), (
        "the prune destroyed the tracked unit by acting on the target instead of the "
        "link")
    removal = [n for n in notes if "nvidia-power-limit.service" in n]
    assert removal and any("removed" in n and "system scope" in n for n in removal), (
        "the landing row has to record that the decoy was cleared on a call with no "
        f"unit in its diff; notes were {notes}")


def test_the_reload_follows_what_changed_under_the_manager(monkeypatch, tmp_path):
    """#3765 clause 2: `daemon-reload` is issued when units were touched OR when the
    prune removed an entry, and when neither happened it is not issued at all.

    The three arms are the whole accounting table, and the middle one is the new edge:
    a call with no unit in its diff now owes systemd a reload, because the prune just
    deleted something the manager has cached. The first arm is the one that keeps this
    from being "reload on every landing" — a code-only landing whose scope read came
    back with nothing to remove asks systemd for nothing, which is what leaves
    `test_a_code_only_change_touches_no_service_machinery` green. Its decoy is a symlink
    to a FOREIGN file, the shape the target-safe match refuses to delete, so this arm
    pins the match still holds on the newly de-gated path as well as the count.
    """
    from scripts.automod import promote as P

    # Arm 1: nothing touched, nothing prunable (the entry points elsewhere) → no reload.
    nothing = _SynthDeploy(P, monkeypatch, tmp_path / "nothing-to-prune",
                           scope=["nvidia-power-limit.service"],
                           units=["nvidia-power-limit.service"])
    nothing.user.mkdir(parents=True)
    foreign = tmp_path / "someone-elses-deploy.service"
    foreign.write_text(_SYNTH_UNIT, encoding="utf-8")
    alien = nothing.user / "nvidia-power-limit.service"
    os.symlink(foreign, alien)

    notes = nothing.apply("app/inner_voice/guards.py")

    assert alien.is_symlink() and os.readlink(alien) == str(foreign), (
        "the de-gated prune deleted an entry that resolves to something other than the "
        "tracked copy, which is somebody else's deploy and `wrongtarget:`'s to report")
    assert not any("removed" in n for n in notes), notes
    assert nothing.reloads() == [], (
        f"a landing that touched no unit and removed nothing still asked systemd for a "
        f"daemon-reload; calls were {nothing.calls}")

    # Arm 2: no unit touched, one entry pruned → exactly one reload.
    pruned = _SynthDeploy(P, monkeypatch, tmp_path / "one-pruned",
                          scope=["nvidia-power-limit.service"],
                          units=["nvidia-power-limit.service"])
    pruned.user.mkdir(parents=True)
    decoy = pruned.user / "nvidia-power-limit.service"
    os.symlink(pruned.unit_dir / "nvidia-power-limit.service", decoy)

    pruned.apply("app/inner_voice/guards.py")

    assert not decoy.exists(), "arm 2's premise: the prune had to remove something"
    assert len(pruned.reloads()) == 1, (
        f"the prune removed an entry and systemd was not told exactly once; got "
        f"{pruned.reloads()}")

    # Arm 3: a unit touched, nothing pruned → still exactly one reload.
    touched = _SynthDeploy(P, monkeypatch, tmp_path / "unit-touched",
                           scope=["nvidia-power-limit.service"],
                           units=["lloyd-graph-backup.service"])

    touched.apply("agent-services/systemd/lloyd-graph-backup.service")

    assert len(touched.reloads()) == 1, (
        f"a unit-touching landing still owes exactly one reload even with nothing to "
        f"prune; got {touched.reloads()}")


def test_a_blind_scope_read_prunes_nothing_and_asks_for_no_reload(monkeypatch, tmp_path):
    """#3765 clause 3: with no scope list to match against, the de-gated sweep is inert.

    De-gating the read means the blind answer now arrives on calls that were never
    affected by it, so both halves have to hold at zero touched units. Nothing is
    pruned — deleting an entry whose scope this call cannot establish is how a deployer
    removes a real user unit — and no reload is issued for a change that did not happen.
    The note still fires, because the read failing is a finding in its own right and
    `check_unit_file_links`' unknown row is the precedent for reporting it.

    The note's wording is asserted as an absence: the sentence #3450 shipped read
    "every touched unit was linked, so a system-scope decoy may have been placed", which
    on a call that touched no unit is a false statement about work that was not done,
    and after this change would be printed on every landing of the commonest kind. A
    note that names linking at all cannot be true at zero touched units, so the check is
    that the blind note says nothing about placing or linking.
    """
    from scripts.automod import promote as P
    for why in ("installer absent", "installer has no scope array"):
        d = _SynthDeploy(P, monkeypatch, tmp_path / why.replace(" ", "-"),
                         scope=["nvidia-power-limit.service"],
                         units=["nvidia-power-limit.service"])
        d.user.mkdir(parents=True)
        decoy = d.user / "nvidia-power-limit.service"
        os.symlink(d.unit_dir / "nvidia-power-limit.service", decoy)
        if why == "installer absent":
            d.installer.unlink()
        else:
            d.installer.write_text("#!/usr/bin/env bash\necho nothing\n",
                                   encoding="utf-8")

        notes = d.apply("app/inner_voice/guards.py")

        assert decoy.is_symlink(), (
            f"{why}: a deployer that cannot read the list deleted an entry it has no "
            "evidence about — the blind answer is to prune nothing, not to guess")
        assert d.reloads() == [], (
            f"{why}: nothing was removed, so systemd was asked for a reload anyway; "
            f"calls were {d.calls}")
        loud = [n for n in notes if "unit scope unknown:" in n]
        assert loud, f"{why}: it went blind and said nothing; notes were {notes}"
        note = loud[0]
        assert "could not be read" in note, note
        assert str(d.installer) in note, note
        assert "linked" not in note and "placed units" not in note, (
            f"{why}: the blind note claims a unit was linked on a call that touched no "
            f"unit, which is the false sentence #3765 clause 3 retires; note was {note}")


def test_an_aggregator_verdict_is_confirmed_across_ticks(tmp_path):
    """`mcp_degraded_is_fatal` fires on a body reporting zero tools.

    An aggregator answering 500 mid-restart parses to exactly that, so without
    a streak one bad response reverts a promotion on its own. Every other
    detector here confirms across ticks; this one was reached only via a 503,
    which hid how sharp it was.
    """
    import guardian as G

    args = G.build_parser().parse_args([
        "--repo", str(ROOT),
        "--state", str(tmp_path / "automod"),
        "--guardian-state", str(tmp_path / "guardian"),
        "--supervisor-sock", str(tmp_path / "no-such.sock"),
        "--no-external-alerts",
    ])
    g = G.Guardian(args)
    mcp = "lloyd-mc:lloyd-mcp"
    g.programs = (mcp,)
    g.probe_fail = {mcp: 0}
    g.probe_timeout = {mcp: 0}
    g.probe_http = {mcp: 0}

    snap = {
        "now": time.time(),
        "procs": {mcp: {"statename": "RUNNING", "start": 1}},
        "probes": {mcp: {"ok": False, "status": 500, "kind": "http_error",
                         "body": None, "error": None}},
    }
    seen = [g.evaluate_liveness(snap)[0] for _ in range(policy.MCP_FATAL_STREAK)]
    assert seen[:-1] == [False] * (policy.MCP_FATAL_STREAK - 1), \
        "a single bad response must not revert code"
    assert seen[-1] is True, "a persistent zero-tool aggregator must still fire"

    # ...and one good answer clears it.
    snap["probes"][mcp] = {"ok": True, "status": 200, "kind": "ok",
                           "body": {"tools": 130, "degraded_modules": []}}
    assert g.evaluate_liveness(snap)[0] is False
    assert g.mcp_fatal_streak == 0


# ===========================================================================
# 12. The pinned document corpus
# ===========================================================================

def test_the_grep_corpus_can_be_repointed(monkeypatch, tmp_path):
    """The retriever greps the repository it ships in.

    So in a paired comparison the code under test is also part of the corpus,
    and each arm searched its own source. Measured 2026-09-07: the query
    `lloyd-vllm-rel` returned six different files per arm, and ndcg10 and
    mrr_doc each moved 0.0060 with the qmd corpus already pinned and no
    retrieval code changed at all.
    """
    import importlib
    (tmp_path / "agent_mcp").mkdir()
    (tmp_path / "app").mkdir()
    before = os.environ.get("LLOYD_CODE_ROOT")
    monkeypatch.setenv("LLOYD_CODE_ROOT", str(tmp_path))
    import agent_mcp.vault as V
    importlib.reload(V)
    try:
        assert V.LLOYD_CODE_ROOTS[0] == tmp_path / "agent_mcp"
        assert V.LLOYD_CODE_PREFIX == str(tmp_path) + "/"
    finally:
        # Restore, never delete: a reload re-reads the environment, and a
        # caller that set this for the whole run (an eval arm does) would
        # otherwise lose it for every test after this one. Same shape as
        # `isolated_state` above.
        if before is None:
            monkeypatch.delenv("LLOYD_CODE_ROOT", raising=False)
        else:
            monkeypatch.setenv("LLOYD_CODE_ROOT", before)
        importlib.reload(V)


def test_the_grep_corpus_defaults_to_this_checkout():
    """Unset, behaviour must be exactly as before."""
    import agent_mcp.vault as V
    assert V.LLOYD_CODE_ROOTS[0] == V.LLOYD_HOME / "agent_mcp"


def test_the_pin_refuses_a_port_it_did_not_start(tmp_path):
    """Comparing against somebody else's daemon is comparing against unknown
    data, which is the failure the pin exists to remove."""
    import socket
    from scripts.automod import evalpin

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        busy = s.getsockname()[1]
        assert evalpin.port_free(busy) is False
        with pytest.raises(evalpin.PinError) as exc:
            with evalpin.PinnedCorpus(tmp_path, port=busy):
                pass
    assert "already in use" in str(exc.value)


def test_the_overlay_repoints_only_the_qmd_service(tmp_path):
    """It rides the same mechanism as the gate's canary, so it must not carry
    anything else that could change how an arm behaves."""
    import yaml
    from scripts.automod import evalpin

    path = evalpin.write_overlay(tmp_path / "o.yaml", port=18999)
    doc = yaml.safe_load(path.read_text())
    assert doc == {"services": {"qmd": "http://localhost:18999/query"}}


def test_env_for_pins_both_halves_of_the_corpus(tmp_path):
    from scripts.automod import evalpin
    pin = evalpin.PinnedCorpus(tmp_path)
    pin.overlay = tmp_path / "o.yaml"
    env = pin.env_for({}, code_root="/some/tree")
    assert env["LLOYD_CONFIG_OVERLAY"] == str(pin.overlay)
    assert env["LLOYD_CODE_ROOT"] == "/some/tree"


def test_env_for_names_the_pinned_index_file(tmp_path, monkeypatch):
    """The THIRD half of a pinned arm's corpus, and the one #1374 found unclaimed.

    A pinned arm reaches its daemon over HTTP and cannot tell which file that daemon
    was served (`evalpin.py:183-196` passes `--index <name>`; `pin_index_path` at
    `:133` puts the pin at `~/.cache/qmd/<name>.sqlite`). Without this key the arm's
    artifact records the LIVE index's path, mtime and row count as the identity of a
    frozen snapshot — a provenance field that reads as precise and is wrong, which is
    the defect #1374 was filed under rather than one it repairs. `app.doc_corpus`
    refuses the live default under an overlay and writes null plus a reason instead;
    this is what makes the null not happen.

    The key is asserted against `doc_corpus.INDEX_PATH_ENV` rather than as a literal,
    because the two sides sit across a process boundary and a renamed constant on one
    side would otherwise silently disable the whole mechanism.
    """
    from app import doc_corpus
    from scripts.automod import evalpin

    # Redirect the pin's home into the fixture dir: `pin_index_path` resolves through
    # the module's QMD_CACHE, and this test must not create a file beside the real
    # ~/.cache/qmd/index.sqlite that a concurrent evalpin could then serve.
    monkeypatch.setattr(evalpin, "QMD_CACHE", tmp_path)
    pin = evalpin.PinnedCorpus(tmp_path, name="evalpin-smoke")
    pin.overlay = tmp_path / "o.yaml"
    env = pin.env_for({}, code_root="/some/tree")
    assert env[doc_corpus.INDEX_PATH_ENV] == str(evalpin.pin_index_path("evalpin-smoke"))
    assert env[doc_corpus.INDEX_PATH_ENV].endswith("evalpin-smoke.sqlite")

    # And the consumer agrees: the env this produces is exactly the one under which
    # `index_identity` stops refusing the path, so the arm's artifact carries the
    # pin's identity instead of `PIN_UNNAMED_REASON`.
    monkeypatch.setenv(doc_corpus.CONFIG_OVERLAY_ENV, str(pin.overlay))
    monkeypatch.delenv(doc_corpus.INDEX_PATH_ENV, raising=False)
    refused = doc_corpus.index_identity()
    assert refused["index_path"] is None and refused["content_vectors"] is None
    monkeypatch.setenv(doc_corpus.INDEX_PATH_ENV, env[doc_corpus.INDEX_PATH_ENV])
    # The named snapshot has to exist for its identity to be readable — a missing
    # file is the OTHER refusal reason, asserted separately above.
    Path(env[doc_corpus.INDEX_PATH_ENV]).write_bytes(b"VACUUM INTO copy")
    named = doc_corpus.index_identity()
    assert named["index_path"] == env[doc_corpus.INDEX_PATH_ENV]
    assert named["index_reason"] is None, named


def test_the_retargeted_eval_query_is_satisfiable():
    """The old `qwen35-users` expected files from ~/lloyd while qmd indexes
    ~/obsidian, so no retrieval quality could satisfy it."""
    import yaml
    spec = yaml.safe_load((ROOT / "eval" / "vault_recall_queries.yaml").read_text())
    ids = {q["id"] for q in spec["queries"]}
    assert "qwen35-users" not in ids, "the unsatisfiable query is still armed"

    q = next(q for q in spec["queries"] if q["id"] == "qwen38-local-serving")
    vault = Path.home() / "obsidian"
    for fragment in q["expect_docs"]:
        hits = list(vault.rglob(f"*{fragment}*"))
        assert hits, f"{fragment} matches nothing in the indexed vault"


def test_the_pin_does_not_outlive_its_owner():
    """`start_new_session=True` is the PROMOTER's requirement, and the exact
    opposite of this one's.

    A pinned corpus exists only for one comparison and holds an embedding
    model. Orphaned, it keeps answering on :8182 and the next run refuses the
    port it cannot verify.
    """
    import ast

    src = (ROOT / "scripts" / "automod" / "evalpin.py").read_text()
    popens = [n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Attribute) and n.func.attr == "Popen"]
    assert popens, "no subprocess.Popen found in evalpin"
    kwargs = {k.arg for call in popens for k in call.keywords}
    assert "start_new_session" not in kwargs, "the pin would survive its owner"
    assert "process_group" in kwargs, "stop() could not reach the whole tree"
    # Neither of those makes the title true, and on 2026-09-18 both held while
    # an orphaned pin kept :8182 for five and a half hours: its own process
    # group is exactly what a group signal to its owner cannot reach, and a
    # child whose parent dies is re-parented, not killed. What makes it true is
    # asking the kernel; `test_regression_runner` kills a real owner to see.
    assert "preexec_fn" in kwargs, "nothing ends the pin when its owner dies"


def test_the_pin_frees_its_snapshot_even_when_interrupted():
    """The snapshot is 1 GB. `discard` on the happy path only meant an
    interrupted run leaked it, which is what happened on 2026-09-07."""
    import inspect
    from scripts.automod import evalpin
    body = inspect.getsource(evalpin.PinnedCorpus.__exit__)
    assert "self.stop()" in body and "self.discard()" in body


def test_a_noise_floor_records_the_questions_it_was_measured_against():
    """A floor describes one experiment; retargeting a query changes it.

    And since #1352 the mismatch IS a gate: `check_promotion` compares the
    artifact's fingerprint with the live one before spending an arm on a second
    look, and a mismatched artifact reports its deltas without asking for a
    rollback. The old ruling — "not a gate, because a pinned corpus is
    deterministic so the floor falls back to MIN_SIGMA either way" — held only
    while the doc leg was a cross-encoder. djev took over the ranking on
    2026-09-21, one settled commit measured itself at Δ-0.0090 and Δ+0.0010 on
    `ndcg10` inside a single check, and two promotions were reverted on a floor
    that every check that day had already flagged stale.
    """
    from workers.sources import automod_regression as R
    fp = R.queries_fingerprint()
    assert fp and len(fp) == 12
    src = (ROOT / "workers" / "sources" / "automod_regression.py").read_text()
    assert '"queries_fingerprint": queries_fingerprint()' in src
    assert "noise_floor_stale" in src


# ===========================================================================
# 13. A round must be observed
# ===========================================================================

def _iv_gate(monkeypatch, tmp_path, session_id, session_data=None, require=True,
             turn_id=None):
    """Drive `_inner_voice_gate` with a scratch sessions dir.

    `turn_id` is the turn this call belongs to. Left as None the context var is
    not touched at all, which is what a CLI, a detached promoter or a direct
    `run_query` caller looks like to the gate; `""` and a real id are the two
    harness shapes. It is a separate control from `session_id` on purpose: the
    refused-turn marker is keyed on the turn, so a test has to be able to move
    the turn under one session file. `_restore_turn_id` puts the var back.
    """
    import json

    import agent_mcp.automod as M
    if session_data is not None:
        (tmp_path / f"{session_id}.json").write_text(json.dumps(session_data),
                                                     encoding="utf-8")
    monkeypatch.setattr(M, "get_bound_session", lambda: session_id)
    monkeypatch.setattr(M, "_require_inner_voice", lambda: require)
    if turn_id is not None:
        import agent_mcp._task_registry as TR
        TR.current_turn_id.set(turn_id)
    import app.paths
    monkeypatch.setattr(app.paths, "SESSIONS_DIR", tmp_path)
    return M._inner_voice_gate("open a round")


@pytest.fixture(autouse=True)
def _restore_turn_id():
    """`current_turn_id` is a context var and tests here bind it, so hand the
    next test the value it started with — a leaked id would otherwise make a
    later test's second call look sticky."""
    import agent_mcp._task_registry as TR
    tok = TR.current_turn_id.set(TR.current_turn_id.get())
    try:
        yield
    finally:
        TR.current_turn_id.reset(tok)


def test_a_worker_session_opens_a_round_without_the_observer(monkeypatch, tmp_path):
    """Cut 1 of senses-not-supervision: `inner_voice: false` on the autocode
    source. The gate's two reasons were written for a chat turn and neither
    holds unattended — the observer's measured effect on rounds was negative,
    and every background run is recorded and listed in the Background tab.
    Without this exemption the config switch would have stopped every round
    from opening, which is the opposite of a switch.
    """
    for platform in ("worker", "autonomy"):
        gate = _iv_gate(monkeypatch, tmp_path, f"s-{platform}",
                        {"id": f"s-{platform}", "inner_voice": False,
                         "platform": platform})
        assert gate is None, platform


def test_a_chat_session_is_still_refused_without_the_observer(monkeypatch, tmp_path):
    """The exemption is by platform, not a loosening of the chat rule."""
    gate = _iv_gate(monkeypatch, tmp_path, "s-chat",
                    {"id": "s-chat", "inner_voice": False, "platform": "mission-control"})
    assert gate is not None


def test_the_unattended_sources_ship_with_the_observer_where_it_was_decided():
    """The switch itself, pinned: a config change can be reverted by a UI
    toggle without anyone noticing. Off for every unattended source from cut
    1 (2026-09-12); back on for autocode and autotriage on 2026-09-25 once its
    harms there were fixed in Inner Voice itself (the worker note and the
    report-ask rail in `app/inner_voice/observer.py`)."""
    from app.config import CONFIG
    src = CONFIG["workers"]["sources"]
    for name in ("autocode", "autotriage"):
        assert src[name].get("inner_voice") is True, name
    for name in ("arch-review", "youtube-digest"):
        assert src[name].get("inner_voice") is False, name


def test_a_round_is_refused_from_an_unobserved_turn(monkeypatch, tmp_path):
    """The observer attaches at turn START, so enabling the flag mid-call
    cannot cover the turn that enabled it.

    A round driven in a single turn would otherwise report itself observed
    while running blind, which is worse than being plainly unobserved.
    """
    gate = _iv_gate(monkeypatch, tmp_path, "s1", {"id": "s1", "inner_voice": False})
    assert gate is not None
    assert "refusing to open a round" in gate["error"]
    assert gate["inner_voice_enabled_for_next_turn"] is True

    # ...and it enabled it, so the retry is observed rather than refused again.
    import json as _json
    written = _json.loads((tmp_path / "s1.json").read_text())
    assert written["inner_voice"] is True
    assert written["inner_voice_evaluate_user_turns"] is True


def test_an_observed_turn_proceeds(monkeypatch, tmp_path):
    assert _iv_gate(monkeypatch, tmp_path, "s2", {"id": "s2", "inner_voice": True}) is None


def test_the_cli_is_exempt(monkeypatch, tmp_path):
    """No bound session means the CLI or the detached promoter. A human at a
    terminal is their own observer, and blocking that path would make the
    documented recovery commands unusable."""
    assert _iv_gate(monkeypatch, tmp_path, "") is None


def test_an_unreadable_session_does_not_block_self_modification(monkeypatch, tmp_path):
    """Fail closed on the observer, not on the round. A missing session file
    should not be able to disable self-modification entirely."""
    assert _iv_gate(monkeypatch, tmp_path, "gone") is None


def test_the_requirement_is_switchable(monkeypatch, tmp_path):
    assert _iv_gate(monkeypatch, tmp_path, "s3", {"id": "s3", "inner_voice": False},
                    require=False) is None


def _iv_session(tmp_path, session_id):
    import json
    return json.loads((tmp_path / f"{session_id}.json").read_text(encoding="utf-8"))


CHAT = {"id": "s", "inner_voice": False, "platform": "mission-control"}


def test_a_refusal_is_sticky_for_the_turn_that_issued_it(monkeypatch, tmp_path):
    """#1226: a second call inside the refused turn must not get a pass.

    The refusing call writes `inner_voice: true` into the session file, and the
    flag was the first thing every later call read — so one retry, with no turn
    boundary and therefore no observer, walked straight through. This happened
    on 2026-09-17: refused at msg39, `round_id SM_20260917_174742` returned 71
    seconds later at msg76 of the same turn
    (`sessions/20260917_104306_autocode_f9fe.json`, 366 messages, exactly one
    `role:"user"`), and the round it opened ran four gates and two land attempts
    with nothing attached to any of them.

    The first call in this test is the one `test_a_round_is_refused_from_an_
    unobserved_turn` already pins; the second and third are the bug. Asserting
    them against the file that call 1 rewrote is the point — a marker that only
    lived in the refusing call's own memory would pass a test like this one and
    still leak in production, where the retry is a fresh call and can even be a
    restarted process.
    """
    for call in (1, 2, 3):
        gate = _iv_gate(monkeypatch, tmp_path, "s-sticky",
                        dict(CHAT, id="s-sticky") if call == 1 else None,
                        turn_id="turn-a")
        assert gate is not None, f"call {call} opened a round after a refusal"
        assert "refusing to open a round" in gate["error"]
        assert gate["next"].startswith("End your turn"), (
            "the retry copy must still send the caller to the next turn, not "
            "invite another call in this one")

    written = _iv_session(tmp_path, "s-sticky")
    assert "turn-a" in written["inner_voice_refused_turns"]
    # Refusing the rest of the turn does not undo the enabling: the two flags the
    # first call wrote are what make the NEXT turn observed — `inner_voice`
    # attaches the observer and `inner_voice_evaluate_user_turns` is what lets it
    # judge a turn that arrives without the human typing. Staying silent for the
    # rest of the turn must not cost the session the enabling it was promised.
    assert written["inner_voice"] is True
    assert written["inner_voice_evaluate_user_turns"] is True


def test_a_later_turn_under_the_same_session_file_is_not_locked_out(monkeypatch,
                                                                    tmp_path):
    """The marker is turn-scoped. Refusing every later call too would be the
    safer-looking patch and would stop the session ever opening a round: the
    flag the refusal writes is exactly what makes the next turn observed, so
    the next turn has to pass. That is the whole design — refuse once, and the
    retry that crosses a turn boundary runs with an observer."""
    first = _iv_gate(monkeypatch, tmp_path, "s-next",
                     dict(CHAT, id="s-next"), turn_id="turn-a")
    assert first is not None
    assert _iv_gate(monkeypatch, tmp_path, "s-next", turn_id="turn-b") is None


def test_a_turn_id_that_was_never_refused_proceeds_once_the_flag_is_on(monkeypatch,
                                                                       tmp_path):
    """A marker left by an earlier turn must not act as a session-wide ban.

    Same file, marker present, different turn id, flag true: the observer is
    attached by definition (the flag was set for that turn), so proceeding is
    correct — and the marker list having a stale entry is normal, not a state
    to honour.
    """
    assert _iv_gate(monkeypatch, tmp_path, "s-stale",
                    dict(CHAT, id="s-stale", inner_voice=True,
                         inner_voice_refused_turns=["turn-a"]),
                    turn_id="turn-z") is None


def test_a_call_with_no_turn_id_keeps_todays_behaviour(monkeypatch, tmp_path):
    """Nothing keys the marker, so nothing is sticky — deliberately.

    The turn id defaults to `""` for the CLI, the detached promoter and a
    direct `run_query` caller (`app/harness/options.py:110`), and the marker
    lives in the *session* file: a refusal recorded against `""` would refuse
    every later turn of that session and lock a real operator out of the loop.
    So the no-turn-id path is exactly what it was before #1226 — refused once,
    then proceeds because the flag is on.
    """
    assert _iv_gate(monkeypatch, tmp_path, "s-empty",
                    dict(CHAT, id="s-empty"), turn_id="") is not None
    assert _iv_gate(monkeypatch, tmp_path, "s-empty", turn_id="") is None
    # The other no-turn-id shape: the context var never set (its default).
    assert _iv_gate(monkeypatch, tmp_path, "s-plain",
                    dict(CHAT, id="s-plain")) is not None
    assert _iv_gate(monkeypatch, tmp_path, "s-plain") is None
    assert "inner_voice_refused_turns" not in _iv_session(tmp_path, "s-empty"), (
        "a marker keyed on nothing is a ban, not a turn marker")


def test_an_exempt_session_with_a_stale_marker_is_still_exempt(monkeypatch, tmp_path):
    """The platform exemption is read before the marker, so a session that
    changed platform (or an autonomy session minted a file by #1064's
    hard-coded default and later rewritten) cannot be refused by a marker the
    exempt platform never needed. The exemption is a statement that no observer
    is required, which a refusal cannot answer."""
    for platform in ("worker", "autonomy"):
        gate = _iv_gate(monkeypatch, tmp_path, f"s-{platform}",
                        {"id": f"s-{platform}", "inner_voice": False,
                         "platform": platform,
                         "inner_voice_refused_turns": ["turn-a"]},
                        turn_id="turn-a")
        assert gate is None, platform


def test_the_refused_turn_list_stays_bounded(monkeypatch, tmp_path):
    """One marker per refused turn is unbounded on its own: a session whose
    `inner_voice` is cleared and re-refused accumulates forever. The marker only
    has to outlive the turn that wrote it, so the kept list is capped and keeps
    the most recent ids — the only ones a live turn can carry."""
    old = [f"turn-{i}" for i in range(12)]
    gate = _iv_gate(monkeypatch, tmp_path, "s-bound",
                    dict(CHAT, id="s-bound", inner_voice_refused_turns=old),
                    turn_id="turn-new")
    assert gate is not None
    kept = _iv_session(tmp_path, "s-bound")["inner_voice_refused_turns"]
    assert len(kept) == 8
    assert kept[-1] == "turn-new"
    assert kept[0] == "turn-5", kept


def _dispatch_automod(monkeypatch, tmp_path, session_id):
    """Send automod calls the way the harness sends them, through the aggregator.

    `agent_mcp.main.call_tool` is the only place a turn id crosses from the
    client's `_meta` into `current_turn_id`, so the sticky marker has to be
    proven there: the gate reads a context var that only that dispatch sets, and
    `automod.call_tool` runs its body in `asyncio.to_thread`, so the seam is
    invisible from the gate side. The returned helper takes
    `(tool, arguments, turn_id)` and answers with the payload plus `isError`.

    The effect ledger is stubbed out. It is not the seam under test, and its
    duplicate-call guard answers a repeat with the same arguments before the
    module handler is ever reached — which would refuse the retry for the wrong
    reason and write a test row into the live ledger.
    """
    import json

    import agent_mcp.main as M
    import app.paths

    (tmp_path / f"{session_id}.json").write_text(
        json.dumps(dict(CHAT, id=session_id)), encoding="utf-8")
    monkeypatch.setattr(app.paths, "SESSIONS_DIR", tmp_path)

    async def _claim(*a, **k):
        # An unledgered claim: dispatch proceeds, and with no key the dispatcher
        # never writes a result row, so the suite stays out of the live ledger.
        return M._tool_effects.Claim()

    monkeypatch.setattr(M._tool_effects, "claim", _claim)
    # The refusal under test exists behind `automod.require_inner_voice`,
    # which defaults off since 2026-09-24 (IV plan R5); these pin the gate's
    # behaviour when it is on.
    import agent_mcp.automod as _AM
    monkeypatch.setattr(_AM, "_require_inner_voice", lambda: True)

    async def _call(tool, args, turn_id):
        res = await M.call_tool(tool, args, {
            M.META_SESSION_ID: session_id, M.META_TURN_ID: turn_id})
        return json.loads(res.content[0].text), res.is_error

    return _call


async def test_a_same_turn_retry_is_refused_across_the_mcp_dispatch_seam(
        monkeypatch, tmp_path):
    """Clause 1 where it actually bites: two real dispatches, one turn id.

    Each dispatch is its own request whose body runs in its own thread, which is
    the shape the 2026-09-17 retry had 71 seconds after the refusal. A marker
    held in the refusing call's memory would pass the in-process tests above and
    still leak here; the payload has to come back from the *file*.

    `automod_start` is never allowed through the gate in this test — the round
    it would open is a real worktree off the live tree — so the next-turn half
    of the property is proven on the vault route, below.
    """
    call = _dispatch_automod(monkeypatch, tmp_path, "s-seam")

    first, is_error = await call("automod_start", {"goal": "x"}, "turn-1")
    assert is_error
    assert "inner voice is not attached" in first["error"]
    assert "already_refused_this_turn" not in first

    retry, is_error = await call("automod_start", {"goal": "x"}, "turn-1")
    assert is_error, "a same-turn retry opened a round"
    assert "inner voice is not attached" in retry["error"]
    assert retry["already_refused_this_turn"] is True
    assert "round_id" not in retry


async def test_a_same_turn_retry_of_the_vault_route_is_refused_and_writes_nothing(
        monkeypatch, tmp_path):
    """Clause 5. `automod_vault_land` commits straight to the live vault, so a
    bypass there is an unobserved commit rather than a worktree — and all ten
    refusals counted before the autonomy exemption happened on this route.

    The lander is replaced with a recorder, so the retry reaching it fails here
    on the spot and no real vault is in reach. The last leg is clause 2 across
    the same seam: a different turn id on that same session file, marker still
    present, proceeds — the refusal must not become a ban.
    """
    import agent_mcp.automod as AM
    from scripts.automod import vault_round as VR

    landed = []
    monkeypatch.setattr(VR, "land",
                        lambda *a, **k: landed.append(a) or {"sha": "not-landed"})
    args = {"paths": ["knowledge/x.md"], "message": "m"}
    call = _dispatch_automod(monkeypatch, tmp_path, "s-vault")

    first, is_error = await call("automod_vault_land", args, "turn-1")
    assert is_error and "land a vault change" in first["error"]

    retry, is_error = await call("automod_vault_land", args, "turn-1")
    assert is_error, "a same-turn retry landed a vault commit unobserved"
    assert "land a vault change" in retry["error"]
    assert retry["already_refused_this_turn"] is True
    assert not landed, "the refusal still reached the vault lander"

    out, is_error = await call("automod_vault_land", args, "turn-2")
    assert not is_error, out
    assert landed, "the next turn never reached the vault route"
    assert AM.IV_REFUSAL_KEY in _iv_session(tmp_path, "s-vault")


async def test_a_vault_land_answer_shows_the_agent_the_heavy_rung_ran_nothing(
        monkeypatch, tmp_path):
    """#3718 clause 4, on the hop `land()`'s own dict does not cross.

    The vault-round nodes prove the producer and the row: a zero-test draw puts
    `heavy_rung_verdict` on the probe report, `_guards_row` copies it, and `land()` hands
    the same projection back in its return. What no node crossed is the last hop — the
    answer an agent reads is `text_result(json.dumps(out, indent=2))`
    (`agent_mcp/automod.py:257-261`), so a key that survives a Python dict but not the
    serialised text, or one the handler rebuilds without, never reaches the caller clause
    4 names. Hence the aggregator dispatch with a real session `_meta`, and assertions on
    the JSON that comes back out, not on the dict on its way in.

    The lander is stood in and the projection is not: the stub returns
    `VR._guards_row(report)` over a report shaped as `vault_guards.agreement` builds one
    when the proposed-vault draw answers nothing — 301 files, `ran: 0`, a 296.2 s timeout
    inside the 300 s fallback budget, the live shape of 85 committed rows. And the gate
    still has to be satisfied the way the loop satisfies it: refused on the first turn,
    retried on a later one.
    """
    from scripts.automod import vault_round as VR

    def fake_land(paths, message, **kw):
        return {"ok": True, "commit": "a15aa2ebf", "paths": list(paths),
                "guards": VR._guards_row({
                    "state": "skipped", "refuse": False, "seconds": 296.9,
                    "budget": 300.0,
                    "candidate": {"ran": 0, "failed": [], "workers": 8,
                                  "seconds": 296.2, "files": 301,
                                  "note": "timed out after 296.2s"},
                    "heavy_rung_verdict": (
                        "no heavy-rung verdict: the proposed-vault draw ran 0 tests, so "
                        "the code-agreement rung judged nothing about this land beyond "
                        "the cheap validators")})}

    monkeypatch.setattr(VR, "land", fake_land)
    call = _dispatch_automod(monkeypatch, tmp_path, "s-noverdict")
    args = {"paths": ["skills/kg-mention-classifier/SKILL.md"], "message": "m"}

    refused, is_error = await call("automod_vault_land", args, "turn-1")
    assert is_error, "the unobserved turn landed a vault commit"

    out, is_error = await call("automod_vault_land", args, "turn-2")
    assert not is_error, out
    g = out["guards"]
    assert g["state"] == "skipped" and g["refuse"] is False, g
    assert g["candidate"]["ran"] == 0, g
    assert g["heavy_rung_verdict"].startswith("no heavy-rung verdict"), g
    assert "ran 0 tests" in g["heavy_rung_verdict"], g["heavy_rung_verdict"]


async def test_a_vault_land_answer_shows_the_agent_the_grant_and_the_re_ask_scope(
        monkeypatch, tmp_path):
    """#5013 clauses 1-4 on the last hop: the four new keys inside the text an agent reads.

    The vault-round and hardening nodes above prove the producer writes `budget_origin`,
    `budget_clamped`, `retry_scope` and each draw's `targets`/`files`, and that `_guards_row`
    copies them onto the row. A row and an answer are two surfaces: the answer is
    `text_result(json.dumps(out, indent=2))` (`agent_mcp/automod.py:257-261`), so a key that
    rides the dict but not the serialised text — or one the handler rebuilds without — is
    on the ledger and invisible to the caller who is asking "what was this land's budget,
    and was it cut down?". Hence the same aggregator dispatch as the node above, with a
    session `_meta`, and assertions on `json.loads` of the returned text.

    The figures are the live ones this item measured, not invented — the day is not quoted
    because two rounds read slightly different rows: the derivation asked for
    1176.7 s (parallel 724.7 s + 4 serial draws x 113.0 s) against the
    900.0 s `PROBE_BUDGET_CEILING_S` grants, so 276.7 s of measured need is discarded on
    every land; and an 84-node re-ask over 22 files is the pair clause 4 exists to
    distinguish from a 22-argument one. Clause 2's other half is here too: the ~300-char
    derivation prose, ledger path included, must NOT be in the answer.
    """
    from scripts.automod import vault_round as VR

    def fake_land(paths, message, **kw):
        return {"ok": True, "commit": "9f4c1b7ad", "paths": list(paths),
                "guards": VR._guards_row({
                    "state": "skipped", "refuse": False, "seconds": 899.8,
                    "budget": 900.0, "budget_origin": "derived",
                    "budget_clamped": True,
                    "budget_source": "derived from ~/.local/state/lloyd-automod/"
                                     "promotions.jsonl: parallel draw 724.7s + 4 serial "
                                     "draws x 113.0s = 1176.7s, capped at 900s",
                    "retry_scope": "node",
                    "parallel_retry": {"ran": 84, "failed": ["t::a", "t::b", "t::c"],
                                       "workers": 1, "seconds": 113.0, "files": 22,
                                       "targets": 84,
                                       "note": "timed out after 113.0s"}})}

    monkeypatch.setattr(VR, "land", fake_land)
    call = _dispatch_automod(monkeypatch, tmp_path, "s-grant-scope")
    args = {"paths": ["knowledge/x.md"], "message": "m"}

    refused, is_error = await call("automod_vault_land", args, "turn-1")
    assert is_error, "the unobserved turn landed a vault commit"

    out, is_error = await call("automod_vault_land", args, "turn-2")
    assert not is_error, out
    g = out["guards"]
    assert g["budget"] == 900.0 and g["budget_clamped"] is True, g
    assert g["budget_origin"] == "derived", g
    assert "budget_source" not in g, (
        f"the derivation prose reached the answer, which is the bloat the one-word "
        f"origin replaced: {g.get('budget_source')!r}")
    assert g["retry_scope"] == "node", g
    assert (g["parallel_retry"]["targets"], g["parallel_retry"]["files"]) == (84, 22), g
    assert "note" not in g["parallel_retry"], g["parallel_retry"]


async def test_a_second_vault_land_while_one_is_still_running_is_refused_across_the_seam(
        monkeypatch, tmp_path):
    """#4628 clause 5, on the hop the early answer makes newly possible.

    Before #4628 a second call during a live land could only be the caller whose own
    call had timed out; after it the first call answers in fractions of a second while
    its land is still validating and committing, so "call it again" becomes a thing an
    agent can actually do. The refusal is therefore proven through the aggregator
    dispatch with a real session `_meta`, and the proof is the call count on `_land`:
    the second call is answered from the first one's marker state and runs nothing.
    """
    import threading

    import agent_mcp.automod as AM
    from scripts.automod import vault_round as VR

    monkeypatch.setattr(S, "VAULT_LAND_DIR", tmp_path / "vault_lands")
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "GATE_TESTS_LOCK_PATH", tmp_path / "gate-tests.lock")
    monkeypatch.setattr(AM, "VAULT_LAND_HANDBACK_SECONDS", 0.4)

    started, release, calls = threading.Event(), threading.Event(), []

    def slow_land(paths, message, **kw):
        calls.append(list(paths))
        started.set()
        release.wait(30)
        return {"ok": True, "commit": "deadbeef", "paths": list(paths)}

    monkeypatch.setattr(VR, "_land", slow_land)
    call = _dispatch_automod(monkeypatch, tmp_path, "s-4628")
    args = {"paths": ["knowledge/4628.md"], "message": "m"}

    refused, is_error = await call("automod_vault_land", args, "turn-1")
    assert is_error, "the unobserved turn reached the lander"

    out, is_error = await call("automod_vault_land", args, "turn-2")
    assert not is_error and out["vault_land_in_flight"] is True, out
    assert started.wait(10), "the detached land never started"

    second, is_error = await call("automod_vault_land", args, "turn-3")
    assert is_error, f"a second call ran the land again: {second}"
    assert "already in flight" in second["error"], second
    assert "session s-4628" in second["error"], second
    assert "knowledge/4628.md" in second["error"], second

    release.set()
    deadline = time.time() + 30
    while time.time() < deadline and S.read_vault_land_marker(session_id="s-4628"):
        time.sleep(0.02)
    assert S.read_vault_land_marker(session_id="s-4628") is None, \
        "the land never finished, so the marker check below proves nothing"
    assert calls == [["knowledge/4628.md"]], \
        f"three tool calls ran the land {len(calls)} times: {calls}"


def test_the_gate_is_actually_wired_into_automod_start():
    """A gate nothing calls is the failure this whole review keeps finding."""
    src = (ROOT / "agent_mcp" / "automod.py").read_text()
    start = src.index('if name == "automod_start"')
    body = src[start:start + 500]
    assert "_inner_voice_gate(" in body, "automod_start does not consult the gate"


def test_the_two_unobserved_paths_are_deliberate_and_say_so():
    """The canary smoke turn and worker turns both run without an observer.
    Neither is an oversight, and both must explain themselves where someone
    would otherwise 'fix' them."""
    smoke = (ROOT / "scripts" / "automod" / "canary_smoke.py").read_text()
    assert "not an automod job" in smoke.lower() or "gate rung, not an automod job" in smoke

    common = (ROOT / "workers" / "sources" / "_common.py").read_text()
    # The phrasing moved on 2026-09-10, when `run_prompt_on_primary` gained a
    # session and a transcript: it is now *recorded* and still not *observed*,
    # which is a sharper claim than "no session" and the one worth pinning.
    # Observation stays wired in `app/routers/messages.py` and nowhere else.
    assert "Recorded, not observed" in common
    assert "no Inner Voice" in common


def test_the_state_route_hands_out_the_axis_and_the_attribution(isolated_state):
    """The record's new fields have to survive the route a person actually reads.

    `GET /api/automod/status` is Mission Control's banner feed and it passes
    `S.read_lkg()` through inside a hand-built response dict
    (`app/routers/automod.py`, `get_status`). A passthrough that picked keys — or a
    later refactor that re-projected the record — would leave the axis claim and the
    attribution on disk and off the screen, which is the half of the gap a reader
    can see. So this drives the real route over an in-process ASGI transport and
    asserts the served JSON, not the file: `isolated_state` repoints `LKG_PATH`, and
    the suite-wide `LLOYD_AUTOMOD_STATE` isolation (`tests/conftest.py:63-81`) keeps
    the route off the real state directory regardless.

    The file-writing tests in `tests/test_landing_without_restart.py` drive a route
    by POSTing to the live backend, which is exactly what a gated change must not
    do — the restart it triggers is what the round is waiting for. In-process is the
    only honest way to reach a GET here.
    """
    import asyncio

    import httpx

    import server  # the root ASGI app; `tests/test_api_contracts.py:22` imports it the same way
    import scripts.automod.state as S

    measurement = {
        "commit": "b" * 40, "measured_at": "2026-09-22T00:00:00Z",
        "axis": {"measures": "retrieval quality, paired A/B",
                 "does_not_measure": ["agent-loop behaviour"]},
        "overall": {"ndcg10": 0.4},
    }
    S.write_lkg("b" * 40, eval_baseline=measurement)

    transport = httpx.ASGITransport(app=server.app, client=("127.0.0.1", 9999))

    async def call():
        async with httpx.AsyncClient(transport=transport, timeout=30) as client:
            return await client.get("http://127.0.0.1:8096/api/automod/status")

    resp = asyncio.run(call())
    assert resp.status_code == 200, resp.text[:200]
    served = resp.json()["last_known_good"]
    assert served["eval"]["axis"]["measures"] == "retrieval quality, paired A/B", (
        "the axis claim does not reach the surface a human reads")
    assert served["eval_for_recorded_commit"] is True, (
        "the attribution does not reach the surface a human reads")
    assert served["eval_commit"] == "b" * 40


def test_the_production_write_carries_the_axis_into_the_record(monkeypatch, tmp_path):
    """The axis has to be in the payload the REAL write path emits.

    `test_the_measurement_states_which_axis_it_measured` builds the payload through
    `eval_last_payload`, which would still pass if `check_promotion` had kept its own
    inline literal and never called the function — a field declared on one side of a
    seam and never handed over, the bug shape this file keeps writing tests for. So
    here the worker's own blocking run executes, with only the two arms, the noise
    floor, the pin and the worktree stubbed, and the payload captured from
    `write_eval_last` is what gets asserted.

    The fakes are imported from `tests/test_automod_regression.py` rather than
    re-implemented: they encode what a well-formed arm looks like to `check_promotion`
    (81 answered questions, a corpus that is fine, a fingerprint matching the live
    query file), and a second copy would drift from the harness that already pins
    those preconditions.
    """
    import json

    import scripts.automod.state as S
    import test_automod_regression as T
    import workers.sources.automod_regression as R

    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps(T.ZERO_NOISE), encoding="utf-8")
    monkeypatch.setattr(R, "NOISE_PATH", noise)
    monkeypatch.setattr(R, "_run_arm", lambda *a, **k: T._arm(20, []))
    monkeypatch.setattr(R, "PinnedCorpus", lambda *a, **k: T._FakePin())
    monkeypatch.setattr(R, "_baseline_worktree", T._fake_worktree)
    monkeypatch.setattr(S, "read_current", lambda: T._observing())
    monkeypatch.setattr(S, "read_events", lambda **k: [])
    monkeypatch.setattr(S, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(S, "request_rollback", lambda **k: k)
    captured: dict = {}
    monkeypatch.setattr(S, "write_eval_last", lambda p: captured.update(p))

    out = R._execute_blocking()
    assert out.get("status") == "success", out
    assert captured, "the run wrote no measurement at all"
    assert captured[R.AXIS_FIELD]["measures"], (
        "the production write emitted no axis, so the LKG eval slot still states "
        "numbers with no stated coverage")
    refused = " ".join(captured[R.AXIS_FIELD]["does_not_measure"]).lower()
    assert "tool call" in refused and "turn count" in refused and "model decision" in refused
    assert captured["commit"] == "b" * 40 and captured["baseline_commit"] == "a" * 40, (
        "the axis arrived but the measurement it describes lost its subject")


# ── the acknowledgement reaches the surfaces that land vault changes (#2050) ──
#
# #2049 built the ack INSIDE `scripts/automod/vault_round.land()`: the one
# acknowledged excuse the code-agreement probe accepts, recorded loudly on the
# `vault_land` row as `guards.ack.accepted` and `guards.excused`. It left the door
# unreachable, though — the route has exactly two callers, the MCP handler and the
# CLI, and neither could name the keyword. So the refresh that motivated the ack
# (the rolling promotions mirror, whose row-count the agreement probe pins) stayed
# impossible through the loop and possible only by hand outside it. The four nodes
# below pin the two callers and the two ways each could be decorative.

#: A rolling witness extract — the real case the ack was built for. Just a string
#: here: every node below replaces the lander, so no vault is in reach.
ACK_MIRROR = "backlog/data/promotions.jsonl"


def _vault_land_input_schema():
    """The `automod_vault_land` inputSchema as an MCP client receives it."""
    import asyncio

    import agent_mcp.automod as AM
    tool = next(t for t in asyncio.run(AM.list_tools())
                if t.name == "automod_vault_land")
    return getattr(tool, "inputSchema", None) or tool.input_schema


def test_the_vault_land_schema_offers_the_ack_without_moving_what_is_required():
    """Clause 1. An `ack` the caller can never type is the same as no ack at all.

    `required` staying exactly `["paths", "message"]` is the other half of the
    clause: an ack promoted to required would make every ack-less land in the
    ledger's history malformed, and the whole point of the door is that the
    ordinary land does not use it.
    """
    schema = _vault_land_input_schema()
    assert schema["required"] == ["paths", "message"], schema["required"]
    ack = schema["properties"]["ack"]
    assert ack["type"] == "array" and ack["items"]["type"] == "string", ack
    # And nothing else crossed with it: the handler is not quietly given a way to
    # point the probe at a tree, which is the hole #2036 closed.
    assert set(schema["properties"]) == {"paths", "message", "item_id", "ack"}, (
        sorted(schema["properties"]))


async def test_an_acked_vault_land_crosses_the_mcp_dispatch_seam_to_the_lander(
        monkeypatch, tmp_path):
    """Clause 2 across the boundary that actually matters: the client's argument
    dict, through `agent_mcp.main.call_tool`, into `land()`'s `ack` keyword.

    `land()`'s own handling of the keyword is pinned elsewhere
    (`test_automod_vault_round.py::
     test_land_asks_the_probe_about_its_paths_and_the_ack_and_nothing_that_moves_it`,
    which asserts the probe receives it), and nothing between the two existed. A
    handler that read `arguments["paths"]` and forgot `arguments["ack"]` passed
    every test written before this item, which is how #2049 shipped a parameter no
    caller could reach.

    The IV gate refuses the first turn of the session, so the first dispatch below
    is the refusal and the second is the observed turn that reaches the handler —
    the same shape as the sticky-refusal node above.
    """
    import inspect

    from scripts.automod import vault_round as VR

    bind = inspect.signature(VR.land).bind
    seen: list = []
    monkeypatch.setattr(VR, "land",
                        lambda *a, **k: seen.append(bind(*a, **k).arguments)
                        or {"sha": "not-landed"})
    call = _dispatch_automod(monkeypatch, tmp_path, "s-ack-on")
    args = {"paths": [ACK_MIRROR], "message": "refresh the witness", "ack": [ACK_MIRROR]}

    first, is_error = await call("automod_vault_land", args, "turn-1")
    assert is_error and "land a vault change" in first["error"], first
    assert not seen, "the unobserved refusal still reached the lander"

    out, is_error = await call("automod_vault_land", args, "turn-2")
    assert not is_error, out
    assert len(seen) == 1, seen
    assert seen[0]["paths"] == [ACK_MIRROR], dict(seen[0])
    assert seen[0]["message"] == "refresh the witness", dict(seen[0])
    assert seen[0].get("ack") == [ACK_MIRROR], (
        f"the ack never crossed the handler: {dict(seen[0])}")


async def test_a_vault_land_with_no_ack_in_its_arguments_fabricates_nothing(
        monkeypatch, tmp_path):
    """Clause 3. No `ack` in the arguments means `land()` gets no `ack` keyword.

    Asserted at the handler rather than at the probe, and the reason is that the
    probe-side pin cannot see this bug: `land()` expands the ack as
    `**({"ack": …} if ack else {})` (`scripts/automod/vault_round.py:2281`), so a
    handler that fabricated `ack=[]` still produces the pinned exactly-`{"paths"}`
    probe call and reads as correct while putting an empty acknowledgement on the
    route's ledger row. The keyword's ABSENCE is the property; the node named in the
    docstring above keeps the downstream half, that a real ack reaches the probe.
    """
    import inspect

    from scripts.automod import vault_round as VR

    bind = inspect.signature(VR.land).bind
    seen: list = []
    monkeypatch.setattr(VR, "land",
                        lambda *a, **k: seen.append(bind(*a, **k).arguments)
                        or {"sha": "not-landed"})
    call = _dispatch_automod(monkeypatch, tmp_path, "s-ack-off")
    args = {"paths": [ACK_MIRROR], "message": "an ordinary land"}

    await call("automod_vault_land", args, "turn-1")      # the refusal
    out, is_error = await call("automod_vault_land", args, "turn-2")
    assert not is_error, out
    assert len(seen) == 1, seen
    assert seen[0]["paths"] == [ACK_MIRROR], dict(seen[0])
    assert "ack" not in seen[0], (
        f"the handler invented an ack of {seen[0]['ack']!r}; an unacknowledged land "
        "must make the call it made before the parameter existed")


# ===========================================================================
# 9. #2670: the vault-landing exception is one name wide, and the ban holds
# ===========================================================================
#
# Wiring `autonomy.run_task` to the declared `scheduled-task` ceiling would have
# stripped `automod_vault_land` from the nightly vault-landing jobs, because the
# tool is a standing worker ban and a ban enters neither a declared capability set
# nor a grant widening. `capabilities.SCOPE_BAN_EXCEPTIONS` is the crack that
# makes the wiring possible: one ban name, one scope family, only under a live
# grant row for exactly that scope. These nodes are what keeps the crack from
# becoming the door — the other eight names in the ban are the loop itself.

#: The eight banned names the exception does NOT cover: everything in the ban
#: except `automod_vault_land`. Named in full rather than computed from the tuple,
#: so a ninth name added to `WORKER_AUTOMOD_BAN` shows up here as an omission in
#: the set-difference node below instead of quietly joining the exception list.
LOOP_CONTROL_TOOLS = (
    "automod_start", "automod_gate", "automod_gate_wait", "automod_land",
    "automod_abort", "automod_amend_clause", "automod_rollback",
    "automod_vault_revert",
)


def _grant_store(tmp_path):
    """A real grant store on a real file, pointed at by the env var every grant
    suite uses. Unset, `default_store()` resolves to the production `workers.db`,
    and a test that mints a row there writes live authority."""
    from app.harness.policy import GrantStore
    store = GrantStore(tmp_path / "grants.db")
    return store


def test_an_autonomy_task_scope_is_refused_every_loop_tool_it_is_not_the_exception_of(
        tmp_path, monkeypatch):
    """Clause 5: a live grant row is not a skeleton key, not even for the banned
    names a human mints on purpose.

    The worst case is drawn deliberately: rows minted for ALL EIGHT loop tools for
    one `autonomy-task:<id>` scope, and the ceiling compiled from those rows. One
    name gets in — the exception's — and the eight that drive the self-modification
    loop stay out of the envelope, which is the only thing a scheduled turn will
    ever be dispatched under once enforcement starts.

    Read the mode boundary honestly: in shadow mode (the shipped default) the turn
    is dispatched under today's deny floor, which has never named these eight, so
    nothing here refuses them ON THIS TURN YET — that is #2670's clause 2 and the
    reason the shadow ledger exists. What this node pins is that the exception
    added no route in: at flip, the ceiling refuses all eight for this scope, and
    `automod_vault_land` is the only banned name it will not.
    """
    from app.harness import capabilities as caps
    from app.harness.capabilities import UnknownCapability, live_grant_names
    grants = _grant_store(tmp_path)
    monkeypatch.setenv("LLOYD_GRANT_DB", str(grants.db_path))
    scope = "autonomy-task:77"
    for tool in LOOP_CONTROL_TOOLS + ("automod_vault_land",):
        grants.mint(scope=scope, tool_pattern=tool, issued_by="Alan",
                    expires_at="2099-01-01T00:00:00+00:00", note="fixture")
    widening = live_grant_names(grants, scope)
    assert set(widening) == set(LOOP_CONTROL_TOOLS) | {"automod_vault_land"}, (
        "the rows did not all read back live, so the compile below would be "
        "widening nothing and every assertion in here would pass vacuously")
    env = set(caps.envelope_for("scheduled-task", grant_widening=widening,
                                scope=scope))
    assert "automod_vault_land" in env, "the exception itself stopped working"
    leaked = sorted(set(LOOP_CONTROL_TOOLS) & env)
    assert leaked == [], (
        f"a live grant row admitted loop-control tools to a scheduled task's "
        f"ceiling: {leaked} — the ban's whole purpose is that no scheduled turn "
        f"can open, gate, land or roll back a self-modification round")
    # And a SOURCE may not declare any of them either, exception scope or not:
    # `expand` is the fleet-wide rule and this crack is deliberately not in it.
    for tool in LOOP_CONTROL_TOOLS + ("automod_vault_land",):
        with pytest.raises(UnknownCapability):
            caps.expand((tool,))


def test_the_envelope_refuses_the_loop_tools_on_the_turn_that_holds_the_exception(
        tmp_path, monkeypatch):
    """The same property at the dispatch gate, under enforcement.

    An envelope is only a policy until `_pre_dispatch` reads it, and every
    dispatch claim in this file's own house style runs the real function. Under
    `enforce` a scheduled turn that holds the vault-landing exception is refused
    `automod_start` and `automod_land` by the ceiling, with the ceiling's own
    message — the exception buys the one tool, never the loop.
    """
    import asyncio
    from app.harness import capabilities as caps
    from app.harness.capabilities import live_grant_names
    from app.harness.hooks import HookRegistry
    from app.harness.loop import _pre_dispatch
    from app.harness.options import RunOptions
    from app.harness.tool_search import LoadedToolSet
    grants = _grant_store(tmp_path)
    monkeypatch.setenv("LLOYD_GRANT_DB", str(grants.db_path))
    scope = "autonomy-task:77"
    grants.mint(scope=scope, tool_pattern="automod_vault_land",
                issued_by="Alan", expires_at="2099-01-01T00:00:00+00:00",
                note="fixture")
    allowed = caps.envelope_for("scheduled-task",
                                grant_widening=live_grant_names(grants, scope),
                                scope=scope)
    opts = RunOptions(model="primary", allowed_tools=allowed,
                      hooks=HookRegistry())

    def _dispatch(name: str):
        return asyncio.run(_pre_dispatch(
            tc={"id": "call_1", "function": {"name": name}, "_args_dict": {}},
            options=opts, session_id="s",
            loaded_set=LoadedToolSet(enabled=False, catalog=[], loaded=set())))

    assert _dispatch("automod_vault_land") is None, (
        "the exception's own tool must dispatch, or the nightly vault lander "
        "breaks the moment enforcement starts")
    for tool in LOOP_CONTROL_TOOLS:
        refusal = _dispatch(tool)
        assert refusal is not None, f"{tool} dispatched under the ceiling"
        assert "not available on this turn" in str(refusal), (
            f"{tool} was refused by something other than the envelope")


def test_the_worker_automod_ban_tuple_itself_is_untouched_by_the_exception():
    """Clause 5's second half: the crack is in the ceiling, not in the ban.

    `automod_vault_land` stays banned where the ban is defined and read — the
    worker pool's deny compile, the chat router's arm for non-user sessions, and a
    `Task` child's inheritance all still see all nine names. Parsing the tuple out
    of the file rather than trusting the import is the point: the claim is about
    what the shipped list says, and an exception that migrated INTO the ban file
    would be exactly the drift this catches.
    """
    import ast
    import app.tool_bans as TB
    src = (ROOT / "app" / "tool_bans.py").read_text()
    tree = ast.parse(src)
    banned: dict[str, list[str]] = {}
    for node in tree.body:
        if (isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and isinstance(node.value, ast.Tuple)):
            banned[node.target.id] = [ast.literal_eval(e)
                                      for e in node.value.elts]
    assert "WORKER_AUTOMOD_BAN" in banned, "the ban is no longer a literal tuple"
    assert sorted(banned["WORKER_AUTOMOD_BAN"]) == sorted(
        TB.WORKER_AUTOMOD_BAN), "the file and the import disagree"
    assert set(banned["WORKER_AUTOMOD_BAN"]) == set(LOOP_CONTROL_TOOLS) | {
        "automod_vault_land"}, "the ban's nine names changed"
    assert "autonomy-task" not in src and "SCOPE_BAN_EXCEPTIONS" not in src, (
        "the scope exception leaked into the ban file — it belongs in "
        "capabilities, where the widening that consults it lives")
    # The ban's other readers still get the same object, not a copy: the worker
    # pool's deny compile (`workers/sources/_common.py`), the chat router's arm
    # for non-user sessions, and a `Task` child's inheritance — pinned by name in
    # `test_worker_turns_cannot_drive_the_loop` and `test_subagents_cannot_drive_the_loop`.
    import workers.sources._common as C
    assert C.WORKER_AUTOMOD_BAN is TB.WORKER_AUTOMOD_BAN
    for tool in LOOP_CONTROL_TOOLS + ("automod_vault_land",):
        assert tool in TB.WORKER_AUTOMOD_BAN


def test_a_capped_probe_budget_names_the_grant_and_the_clamp_on_the_row(tmp_path):
    """#5013 clause 1, across the seam where the ceiling is applied and where it is read.

    Two functions are involved and neither alone can answer the clause:
    `vault_guards.probe_budget_detail` is the only place that knows a derivation was cut
    down at `PROBE_BUDGET_CEILING_S`, and `vault_round._guards_row` is the only writer of
    the ledger row. So the fixture here is a LEDGER — the same rows the derivation reads
    in production — and both halves run for real: the figure is derived off the ledger,
    then the report that derivation feeds `agreement` is projected, and the row is what
    gets read.

    The three cases are the ledger's own live numbers as at 2026-12-08 and the two shapes
    that must not be confused with it. A parallel draw of 724.7 s plus 4 serial draws of
    111.1 s derives 1169.1 s and is granted 900.0 s: 269.1 s of measured need discarded on
    every land. That is the shape the live ledger is in — all 24 guards-bearing
    `vault_land` rows in its trailing 4 MB read `budget: 900.0` and none carries a
    `budget_source` (re-read 2026-12-08), where the derivation measured 1176.7 s and the
    ceiling refused 276.7 s of it. A 400 s parallel draw with 20 s
    re-asks derives 480 s and is simply granted that, with no marker. And a derivation that
    lands EXACTLY on the 1200.0 s ceiling — 1120 s + 4 x 20 s — is granted 1200.0 with no
    marker either, because the ceiling did not bind it; without that case the marker
    degenerates into "the number is the ceiling", the very reading this item made impossible.
    """
    import json

    from scripts.automod import vault_guards as VG
    from scripts.automod import vault_round as VR

    def drawn(parallel_s: float, serial_s: float) -> dict:
        """A `vault_land` row of the shape this code writes, to derive a budget FROM."""
        return {"event": "vault_land", "created_at": "2026-12-08T00:00:00Z", "ok": True,
                "guards": {"state": "checked", "refuse": False, "seconds": parallel_s,
                           "candidate": {"ran": 1, "failed": 0, "seconds": parallel_s},
                           "parallel_retry": {"ran": 1, "failed": 0,
                                              "seconds": serial_s}}}

    def ledger(rows: list[dict], name: str):
        path = tmp_path / name
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return path

    def row_for(detail: dict) -> dict:
        """The row a report built from THIS derivation projects to, keys and all."""
        return VR._guards_row({"state": "skipped", "refuse": False, "seconds": 903.4,
                               "budget": round(detail["budget"], 1),
                               "budget_source": detail["source"],
                               "budget_origin": detail["origin"],
                               "budget_clamped": detail["clamped"],
                               "reason": "the serial re-ask could not start",
                               # The probe's report carries the ask whenever a derivation
                               # happened, so the report this projects has to carry it too —
                               # a hand-written dict without the key tests the projection
                               # against a report the code cannot produce.
                               **({"budget_derived": round(detail["derived_s"], 1)}
                                  if "derived_s" in detail else {})})

    # The widest parallel draw ever recorded, 724.7 s. With the live 2026-12-08 re-ask
    # mean of 111.1 s it derived 1169.1 s, which the 900.0 s ceiling then in force
    # truncated to 900.0; the ceiling is 1200.0 s since #5121, so THAT row is now the
    # `under` case. The fatter re-ask mean here (205.55 s, deriving 1546.9 s) is what
    # keeps this the capped case it is here to test.
    over = VG.probe_budget_detail(ledger=ledger([drawn(724.7, 205.55)], "over.jsonl"))
    assert over["origin"] == "derived" and over["clamped"] is True, over
    assert over["budget"] == VG.PROBE_BUDGET_CEILING_S, over
    assert over["derived_s"] == pytest.approx(724.7 + 4 * 205.55), over
    over_row = row_for(over)
    assert over_row["budget"] == VG.PROBE_BUDGET_CEILING_S, over_row
    assert over_row["budget_derived"] == pytest.approx(724.7 + 4 * 205.55), over_row
    assert over_row["budget_derived"] > over_row["budget"], over_row
    assert over_row["budget_clamped"] is True, (
        "the seconds the ceiling refused have to be named on the row beside the grant")
    assert over_row["budget_origin"] == "derived", over_row
    assert "budget_source" not in over_row, (
        "the grant and the clamp are the row's; the derivation sentence — the ledger "
        "path, the per-draw figures, the arithmetic — stays prose and stays off")

    under = VG.probe_budget_detail(ledger=ledger([drawn(300.0, 20.0)], "under.jsonl"))
    assert under["budget"] == 380.0 and under["clamped"] is False, under
    assert under["derived_s"] == pytest.approx(380.0), (
        "an unclamped derivation still reports its ask, and there the ask and the grant "
        "agree — which is the reading that tells a reader the ceiling was not involved")
    under_row = row_for(under)
    assert under_row["budget"] == 380.0 and under_row["budget_origin"] == "derived"
    assert "budget_clamped" not in under_row, (
        "a grant under the ceiling must not read as a cap that happened to miss")

    exact = VG.probe_budget_detail(ledger=ledger([drawn(1120.0, 20.0)], "exact.jsonl"))
    assert exact["budget"] == VG.PROBE_BUDGET_CEILING_S and exact["clamped"] is False, (
        "a derivation that lands exactly on the ceiling was not cut down by it")
    assert exact["derived_s"] == pytest.approx(VG.PROBE_BUDGET_CEILING_S), (
        "the fixture derives the ceiling to the last tenth of a second — 1120 s + 4 x 20 s "
        "— so this is the case where the ask and the grant are the same number and only the "
        "absent marker distinguishes it from a truncation")
    exact_row = row_for(exact)
    assert exact_row["budget"] == VG.PROBE_BUDGET_CEILING_S \
        and "budget_clamped" not in exact_row, exact_row

    # The fallback keeps the one prose the row has always carried, and now says in a word
    # what that prose used to be the only trace of.
    cold = VG.probe_budget_detail(ledger=ledger(
        [{"event": "vault_land", "created_at": "2026-12-08T00:00:00Z", "ok": True,
          "guards": {"state": "skipped", "refuse": False}}], "cold.jsonl"))
    assert cold["origin"] == "fallback" and cold["budget"] == VG.PROBE_TIMEOUT_SECONDS
    assert cold["clamped"] is False
    assert "derived_s" not in cold, (
        "#5121 clause 3: nothing was derived, so there is no uncapped ask to carry — a "
        "placeholder here would read as an unclamped derivation on a box that measured "
        "nothing at all")
    # The third branch, named for the same reason as the other two: `agreement` can be
    # handed a budget, and that is neither a measurement nor a default.
    caller = VG.probe_budget_detail(123.0)
    assert caller["origin"] == "caller" and caller["budget"] == 123.0
    assert caller["clamped"] is False
    assert "derived_s" not in caller, (
        "a caller named the number; no derivation happened and no ask preceded it")
    caller_row = row_for(caller)
    cold_row = row_for(cold)
    assert cold_row["budget_origin"] == "fallback"
    assert caller_row["budget_origin"] == "caller", (
        "the third branch is named too: a caller-supplied budget is neither a measurement "
        "nor a default, and on the row those three readings used to be one absence")
    assert "budget_clamped" not in caller_row, caller_row
    assert "budget_derived" not in caller_row and "budget_derived" not in cold_row, (
        "the projection invents nothing: a report with no derivation has no ask to put on "
        "the row, and a `budget_derived: null` would be exactly the placeholder this row "
        "has kept out since #5013")
    assert cold_row["budget_source"].startswith("fallback"), (
        "#2383's key is untouched: the origin is added beside it, not instead of it")
    assert "budget_clamped" not in cold_row, (
        "the standing constant is never a clamp — the ceiling did not bind it")
    # Why a NEW key rather than widening `budget_source` to carry the branch: both
    # derivations are sentences that name a ledger path, so their length moves with the
    # path and is bounded below here rather than pinned exactly. The row's origin is one
    # word whatever the sentence costs, which is the difference between a field a reader
    # (or a tally) can key on and a paragraph they have to read.
    assert len(cold["source"]) > 100 and len(over["source"]) > 100, (
        f"fallback {len(cold['source'])} chars, derived {len(over['source'])} chars")
    assert len(over_row["budget_origin"]) <= 16, over_row


def test_a_row_that_committed_over_seen_failures_carries_both_keys_together():
    """#5009 clause 4, on the projection that writes `promotions.jsonl`.

    `_guards_row` is the one place the probe report becomes a ledger row (and the dict
    `land()` returns, which the MCP tool serialises whole), so the clause "a skipped that
    committed over seen failures is legible on the row without reading source" is a claim
    about THIS function, not about `vault_guards`.

    The report below is the store-37 shape as the code builds it — the row that reddened
    main, `created_at 2026-12-08T15:25:55Z`, item 5006, vault commit `d4494057c`: 84
    failing nodes over a candidate draw that ran 16,563 tests in 627.5 s of a 900.0 s
    budget, and a probe that committed anyway with `ok: true`. Two things are asserted:
    the loud key rides on the row BESIDE the count (a reader needs no source read to see
    that a green land went over failures it watched), and the count survives the 10-id
    cap, because 10 ids and 84 failures are different statements.

    The contrast block is the shape that stays marker-free: a skip on the PRE-LAND side,
    where the proposed draws completed and attributed their failures and only the
    comparison to the old vault could not run.
    """
    from scripts.automod import vault_round as VR

    mark = ("no heavy-rung verdict on 84 failure(s) it SAW: the draw against the vault "
            "as proposed ran 16563 test(s), these node(s) failed, and the re-ask that "
            "would attribute them did not answer — this land commits over failures the "
            "probe watched")
    seen = [f"tests/test_retention_sweep.py::test_node_{i}" for i in range(84)]
    # `_guards_row` returns the projected guards dict itself; `land()` is what wraps it
    # under a `guards` key for the ledger row and the tool result.
    g = VR._guards_row({
        "state": "skipped", "refuse": False, "seconds": 1716.9, "budget": 900.0,
        "lock_wait_s": 816.9,
        # `failed` is the LIST of node ids in the report and a COUNT on the row:
        # `_guards_row` is what collapses it, and this is the row's shape, so the
        # fixture feeds the report's shape.
        "candidate": {"ran": 16563, "failed": seen, "seconds": 627.5, "files": 370,
                      "workers": 8, "note": "collected 16563 items"},
        "proposed_runs": 0,
        "unadjudicated": seen[:10], "unadjudicated_count": 84,
        "heavy_rung_verdict": mark})
    assert g["state"] == "skipped" and g["refuse"] is False, g
    assert g["unadjudicated_count"] == 84, g
    assert g["candidate"]["failed"] == 84, (
        "`failed` is the node COUNT on the row, the list is in the report")
    assert len(g["unadjudicated"]) == 10, "the cap is what keeps the row a row"
    assert g["heavy_rung_verdict"] == mark, (
        "the loud key has to sit beside the count, not replace it")
    assert "it SAW" in g["heavy_rung_verdict"], g["heavy_rung_verdict"]

    pre_land = VR._guards_row({
        "state": "skipped", "refuse": False, "seconds": 300.0, "budget": 300.0,
        "candidate": {"ran": 16563, "failed": ["tests/test_guard.py::a"],
                      "seconds": 289.0, "files": 370,
                      "workers": 8, "note": "collected 16563 items"},
        "proposed_runs": 2, "baseline_runs": 0})
    assert "heavy_rung_verdict" not in pre_land, (
        "a proposed side that completed and attributed its failures is not a heavy rung "
        "that judged nothing")
    assert "unadjudicated" not in pre_land, pre_land


# --------------------------------------------------------------------------- #
# #5138: the two ways a vault-agreement probe can lose to its own environment.
#
# Every land draws the whole vault-reading selection into a mirrored copy of the
# vault and adjudicates what loses. That draw is a pytest run inside a pytest run,
# in an environment this module builds — a farm `HOME`, a scratch `LLOYD_DATA`, and
# the vault itself named twice, once as `<home>/obsidian` and once as
# `LLOYD_VAULT_ROOT`. Two failures are possible, and the tree has suffered both:
#
#   * the draw manufactures failures by handing its child a vault name that
#     outranks the mechanism the failing tests are written against — the #5138
#     family, 34 nodes of the six files the item names, 74 across the whole
#     selection, every one of them green on the gate's own `tests` rung; and
#   * the residue that survives the fix gets silently dropped, which looks exactly
#     like a clean candidate.
#
# The first is answered by `vault_guards._draw_knob` (pinned end-to-end in
# `tests/test_automod_vault_round.py`, which runs a real draw). The second is what
# these nodes pin: `KNOWN_ENV_FAILURES` is the only sanctioned place a node leaves a
# figure, it cannot grow, and it says on the row what it took.
# --------------------------------------------------------------------------- #


def test_the_known_env_list_is_pinned_exact_and_documented():
    """Clause 5: a known-env-failure list is exact, cited, and capped.

    Exact node ids rather than file names or substrings, because the whole defect is
    that whole *files* were being treated as one unit — both re-asks of every
    probe-bearing land drew 21 files and adjudicated none of them. A prefix or a
    file entry would let a green node hide behind a red one in the same file, which
    is the trade #5138 refuses.
    """
    from scripts.automod import vault_guards as VG
    assert isinstance(VG.KNOWN_ENV_FAILURES, tuple)
    assert len(VG.KNOWN_ENV_FAILURES) <= VG.KNOWN_ENV_FAILURES_MAX, (
        f"{len(VG.KNOWN_ENV_FAILURES)} entries is more than the probe will report "
        "against: past the ceiling `_known_env_split` refuses the list, so carrying "
        "more is carrying a rule that is not in force")
    for nid in VG.KNOWN_ENV_FAILURES:
        assert nid.count("::") == 1, (
            f"{nid!r} is not an exact node id: the list takes `file::node` only, so "
            "a file entry cannot stand in for the nodes it holds (#5138)")
        assert nid.startswith("tests/") and nid.endswith(".py::" + nid.split("::", 1)[1]), (
            f"{nid!r} does not name a test file of this repo and a node inside it")
    assert len(set(VG.KNOWN_ENV_FAILURES)) == len(VG.KNOWN_ENV_FAILURES)

    # The comment that owns the list: from the #5138 section banner down to the
    # ceiling constant. Checked as text because the list's whole safety is who is
    # allowed to add to it, and a future reader has to be able to see that rule
    # where the list is, not in a backlog item.
    src = Path(VG.__file__).read_text(encoding="utf-8")
    anchor = src.index("KNOWN_ENV_FAILURES: tuple[str, ...]")
    doc = src[src.rindex("#: \u2500\u2500 #5138", 0, anchor):src.index("KNOWN_ENV_FAILURES_MAX", anchor)]
    assert doc.count("5138") >= 2, (
        "the block that owns KNOWN_ENV_FAILURES names #5138 fewer than twice, so a "
        "reader at the list cannot see what family it is the residue of")
    assert "rung" in doc, (
        "the block states no rule for earning an entry: an entry has to cite the rung "
        "that runs the node green, or the list becomes a place to park a red")
    assert "Nothing is taken OUT" in doc, (
        "the block no longer states that the list moves a node between report fields "
        "rather than out of the draw, which is the claim "
        "test_nothing_leaves_a_draw_except_a_listed_node pins")


def test_nothing_leaves_a_draw_except_a_listed_node(monkeypatch):
    """Clause 5's second half: no node is excluded from a draw without being on the list.

    The rule is not "fewer nodes are deselected", it is "nothing is deselected":
    `_known_env_split` post-processes what pytest reported and never touches the
    command line, so a pinned node still runs and its result is still read. A future
    author who adds a `--deselect` to the draw would get a faster probe and no
    witness at all, which is the failure this pins shut.
    """
    from scripts.automod import vault_guards as VG
    drawn = ["tests/test_dashboard_sections.py::test_overdue_tasks_are_not_reported_as_upcoming",
             "tests/test_prefetch.py::test_backlog_index_reparses_only_changed_files",
             "tests/test_intel_pipeline_scorer.py::test_cli_run_writes_a_graded_item_it_liked"]
    monkeypatch.setattr(VG, "KNOWN_ENV_FAILURES", tuple(drawn[:2]))
    out = VG._known_env_split(drawn)
    assert out["failed"] == drawn[2:], out
    assert out["known_env_failed"] == drawn[:2], out
    assert sorted(out["failed"] + out["known_env_failed"]) == sorted(drawn), (
        "a node was neither adjudicated nor reported: every id pytest named has to "
        "appear in exactly one of the two fields (#5138)")

    # Sweep the draw's command construction, comment lines excluded: the function's
    # prose names `--collect-only` and `-p no:cacheprovider` to explain why they are
    # NOT used, and a flag appearing in that sentence is not the flag being passed.
    src = Path(VG.__file__).read_text(encoding="utf-8")
    start = src.index("def _run_selection(")
    body = src[start:src.index("\ndef ", start + 10)]
    cmd = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
    assert '"--continue-on-collection-errors"' in cmd, (
        "the slice above is no longer the draw's command construction, so the sweep "
        "below proves nothing")
    for banned in ("--deselect", "--ignore", "--co ", "-k ", "--ignore-glob"):
        assert banned not in cmd, (
            f"the draw's command line now carries {banned!r}: nothing may leave a "
            "draw except through KNOWN_ENV_FAILURES, and deselection leaves no "
            "witness that it happened (#5138)")


def test_the_pinned_nodes_are_named_by_id(monkeypatch):
    """The row carries the figure AND the ids, because a count nobody can check is noise.

    74 was carried as a figure for six weeks and the item's own findings record that
    the file histogram read off `unadjudicated` — the only ids the row published —
    named 9 files of the 21 the draw actually drew. So the pinned nodes are named
    beside their count, capped at `KNOWN_ENV_NODES_ON_ROW` in the same shape
    `unadjudicated` already caps to.
    """
    from scripts.automod import vault_guards as VG
    drawn = [f"tests/test_fam{i}.py::test_node" for i in range(VG.KNOWN_ENV_NODES_ON_ROW + 4)]
    monkeypatch.setattr(VG, "KNOWN_ENV_FAILURES", tuple(drawn))
    monkeypatch.setattr(VG, "KNOWN_ENV_FAILURES_MAX", len(drawn))
    out = VG._known_env_split(drawn)
    assert out["known_env_failed"] == drawn, "every pinned node must be reported, capped or not"
    assert out["known_env_failed_nodes"] == drawn[:VG.KNOWN_ENV_NODES_ON_ROW], (
        "the ids on the row must be capped by the named constant, not by a second "
        "copy of the number")
    assert VG.KNOWN_ENV_NODES_ON_ROW <= 10, (
        f"a cap of {VG.KNOWN_ENV_NODES_ON_ROW} ids would outdraw `unadjudicated`'s own "
        "cap of 10, and the row's byte budget is what capped that one")

    # And the probe's own report carries the figure and the ids apart, so whatever
    # the row can carry is a display decision, never a loss of the measurement:
    # `vault_round._guards_row` is frozen byte-for-byte above the old CLI dispatch by
    # `tests/test_skill_lint_size.py::
    # test_moving_the_cli_dispatch_to_the_foot_left_the_cited_region_byte_for_byte_alone`,
    # which is #5138's filed blocker for the row-side field.
    assert out["known_env_failed"] == drawn, out
    assert out["known_env_failed_nodes"] == drawn[:VG.KNOWN_ENV_NODES_ON_ROW], out
    assert len(out["known_env_failed_nodes"]) == VG.KNOWN_ENV_NODES_ON_ROW, (
        "the cap must be the cap: a row that carries 10 of 14 pinned ids and says "
        "`known_env_failed: 14` is the truncated histogram this item was filed over")


def test_a_pinned_node_is_reported_apart_and_never_re_asked(monkeypatch):
    """A pinned node stops costing the thing the 74-node family cost every land.

    The cost #5138 names is not the failure itself, it is what the probe did with it:
    the first draw burned the budget on 74 nodes it could not clear, so both re-ask
    draws ran out of their sub-budget before starting and reported `ran: 0` — the
    row then read `state=skipped` over 74 unadjudicated failures with the verdict
    "this land commits over failures the probe watched". A pinned node is answered at
    the cost of the draw that found it, and is not re-asked.
    """
    from scripts.automod import vault_guards as VG
    pinned = "tests/test_dashboard_sections.py::test_overdue_tasks_are_not_reported_as_upcoming"
    monkeypatch.setattr(VG, "KNOWN_ENV_FAILURES", (pinned,))
    out = VG._known_env_split([pinned])
    assert out["failed"] == [], (
        "a node the probe cannot adjudicate for an environmental reason must not stand "
        "in the way of a land as a refusal the land cannot fix")
    assert out["known_env_failed"] == [pinned], out

    # And it is not re-asked: the re-ask's command line is built from the failures,
    # so a field that no longer holds the node cannot spend the sub-budget on it.
    targets = VG._node_targets(out["failed"]) + VG._failing_files(out["failed"])
    assert pinned not in targets, (
        "a pinned node came back into the re-ask's targets: the re-ask is what every "
        "probe-bearing land spent its sub-budget on and then timed out of (#5138)")


def test_the_known_env_split_refuses_a_list_that_outgrew_its_ceiling(monkeypatch):
    """The list may not become the way a draw looks clean.

    Past `KNOWN_ENV_FAILURES_MAX` the split raises rather than quietly reporting
    fewer failures: the loud outcome is a probe that cannot run, and the quiet one is
    a probe that reports `candidate.failed` in single figures because it agreed not to
    look. That quiet outcome is the shape of the incident #5138 is fixing, so the
    ceiling is what makes the list safe to keep.
    """
    from scripts.automod import vault_guards as VG
    drawn = [f"tests/test_fam{i}.py::test_node" for i in range(VG.KNOWN_ENV_FAILURES_MAX + 1)]
    monkeypatch.setattr(VG, "KNOWN_ENV_FAILURES", tuple(drawn))
    with pytest.raises(AssertionError) as exc:
        VG._known_env_split(drawn)
    assert "KNOWN_ENV_FAILURES_MAX" in str(exc.value), str(exc.value)


def test_the_probed_file_still_loads_after_the_guards_move():
    """The probe's own file has to answer, not just its rules.

    Every caller imports `scripts.automod.vault_guards` at module import, so a
    `NameError` in the #5138 additions to that module goes red at *collection* and
    the suite's own import sweep catches it only on the tree it runs on. This node
    asks a fresh process, across the import boundary, that the module loads and
    exports the five names #5138 added, and that the environment a draw is built
    from still names the vault down both routes the architecture page cites.
    """
    from scripts.automod import vault_guards as VG
    src_file = Path(VG.__file__)
    out = subprocess.run(
        [sys.executable, "-c",
         "import scripts.automod.vault_guards as m;"
         "print(sorted(n for n in dir(m) if n.startswith('KNOWN_ENV')"
         " or n in ('_draw_knob', '_known_env_split')))"],
        cwd=str(src_file.parents[2]), capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, f"the probe's own module no longer imports: {out.stderr[-800:]}"
    loaded = out.stdout.strip()
    for name in ("KNOWN_ENV_FAILURES", "KNOWN_ENV_FAILURES_MAX", "KNOWN_ENV_NODES_ON_ROW",
                 "_draw_knob", "_known_env_split"):
        assert repr(name) in loaded, f"{name} is gone from the shipped module: {loaded}"

    # And the identity dict a draw is built from still names both routes — the knob
    # and HOME — or the architecture page's citation and the 33 guards that read the
    # home route both go dark.
    src = src_file.read_text(encoding="utf-8")
    block = src[src.index('"LLOYD_VAULT_ROOT"'):]
    block = block[:block.index("NESTING_ENV")]
    assert "_draw_knob" in block and '"HOME"' in block, (
        "the draw's environment no longer names the vault down both routes the "
        "architecture page says it does (#5138's clause 4)")
