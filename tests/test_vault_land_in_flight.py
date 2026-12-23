"""A vault land announces itself while it runs, and a second call is told so (#4583).

`automod_vault_land` is synchronous inside lloyd-mcp and can outlast the 660 s
tool-call ceiling: #4429's land measured `seconds: 1529` against `budget: 900`, with
`lock_wait_s: 629` queued behind a running gate's tests lock. Its caller saw a
transport timeout on a healthy land, and nothing it could read said "in flight".

Pinned here, against a scratch state dir:

* `vault_round.land` writes a marker before any work and removes it whatever the
  outcome (returned or raised);
* the marker names item, session, paths and start, and its reader derives the stage
  (`review` until a `vault_review` row for the item lands after the start, then
  `committing`) and the live holder of the gate's tests lock;
* a second call for the same item while the first is live is refused with that state
  and says not to call again — never run twice;
* a marker whose pid is gone (lloyd-mcp restarted under the land) is not in flight;
* the marker lives beside the ledger, so isolating `LEDGER_PATH` isolates it;
* and, from #4628 below, that a caller is not made to wait for the land at all: past
  `agent_mcp.automod.VAULT_LAND_HANDBACK_SECONDS` the handler answers with this
  marker and the land runs on to its own ledger row;
* and, from #4763 at the end, that that answer tells the caller how long a land
  actually takes — derived from the ledger's `guards.seconds` at the instant the
  answer is built, the same figure in its `land_duration` key, its in-progress
  sentence and the refusal text, so a below-maximum elapsed on a live pid reads as a
  land in progress and only a gone pid or an elapsed past that maximum says stalled;
* and, from #5202 at the very end, that the OTHER consumer of these markers — the
  whole-vault sweep in `scripts/util/vault-commit.sh`, which now leaves a live land's
  paths dirty instead of committing them under its own subject — decides liveness by
  asking this module's own function, so one marker cannot read live to the retry
  refusal and dead to the sweep.

The finalizer's half is in `tests/test_automod_review.py` (#4583 section), and the
second-call refusal across the MCP dispatch seam is in `tests/test_automod_hardening.py`.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import pytest

from scripts.automod import state as S
from scripts.automod import vault_round as V


@pytest.fixture(autouse=True)
def _scratch_state(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "VAULT_LAND_DIR", tmp_path / "vault_lands")
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(S, "GATE_TESTS_LOCK_PATH", tmp_path / "gate-tests.lock")
    return tmp_path


def _dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def test_land_holds_a_marker_while_it_runs_and_drops_it_after(monkeypatch):
    seen = {}

    def fake_land(paths, message, **kw):
        seen["rec"] = S.vault_land_in_progress(item_id=4429)
        return {"ok": True}

    monkeypatch.setattr(V, "_land", fake_land)
    assert V.land(["backlog/a.md"], "msg", item_id=4429, session_id="s1") == {"ok": True}
    rec = seen["rec"]
    assert rec is not None, "no marker was live while the land ran"
    assert rec["item_id"] == 4429 and rec["paths"] == ["backlog/a.md"]
    assert rec["session_id"] == "s1" and rec["pid"] == os.getpid()
    assert rec["stage"] == "review"
    assert S.read_vault_land_marker(item_id=4429) is None, "the marker outlived the land"


def test_a_land_that_raises_drops_its_marker_too(monkeypatch):
    def boom(paths, message, **kw):
        raise V.VaultRoundError("validation failed")

    monkeypatch.setattr(V, "_land", boom)
    with pytest.raises(V.VaultRoundError):
        V.land(["backlog/a.md"], "msg", item_id=7)
    assert S.read_vault_land_marker(item_id=7) is None


def test_a_second_call_while_the_first_is_live_is_refused_with_its_state(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow_land(paths, message, **kw):
        calls.append(paths)
        started.set()
        release.wait(10)
        return {"ok": True}

    monkeypatch.setattr(V, "_land", slow_land)
    t = threading.Thread(target=V.land, args=(["backlog/a.md"], "m"),
                         kwargs={"item_id": 4429, "session_id": "s1"})
    t.start()
    try:
        assert started.wait(10)
        with pytest.raises(V.VaultRoundError) as exc:
            V.land(["backlog/a.md"], "m", item_id=4429, session_id="s2")
    finally:
        release.set()
        t.join(10)
    msg = str(exc.value)
    assert "already in flight" in msg and "item #4429" in msg, msg
    assert "Do not call it again" in msg and "backlog/a.md" in msg, msg
    assert calls == [["backlog/a.md"]], "the second call ran the land again"
    # Once the first returns, a call for the item proceeds normally.
    assert V.land(["backlog/a.md"], "m", item_id=4429) == {"ok": True}


def test_a_marker_whose_process_is_gone_is_not_in_flight(monkeypatch):
    S.write_vault_land_marker(item_id=11, paths=["a.md"], pid=_dead_pid())
    assert S.read_vault_land_marker(item_id=11) is not None
    assert S.vault_land_in_progress(item_id=11) is None
    calls = []
    monkeypatch.setattr(V, "_land", lambda paths, message, **kw: calls.append(1) or {})
    V.land(["a.md"], "m", item_id=11)
    assert calls == [1], "a dead marker blocked a fresh land"


def test_the_stage_moves_to_committing_once_the_review_row_lands():
    rec = S.write_vault_land_marker(item_id=4599, paths=["autonomy/97-x.md"])
    assert S.vault_land_in_progress(item_id=4599)["stage"] == "review"
    S.append_event({"event": "vault_review", "item_id": 4598, "kind": "pass"})
    assert S.vault_land_in_progress(item_id=4599)["stage"] == "review", \
        "another item's review moved this land's stage"
    S.append_event({"event": "vault_review", "item_id": 4599, "kind": "pass"})
    live = S.vault_land_in_progress(item_id=4599)
    assert live["stage"] == "committing (review pass)", live
    assert live["started_at"] == rec["started_at"]
    assert live["elapsed_s"] >= 0


def test_a_live_tests_lock_holder_is_named_and_a_stale_payload_is_not(_scratch_state):
    S.write_vault_land_marker(item_id=5, paths=["a.md"])
    lock = S.GATE_TESTS_LOCK_PATH
    lock.write_text(json.dumps({"pid": _dead_pid(), "owner": "gate-SM_old",
                                "since": time.time()}))
    assert "tests_lock_holder" not in S.vault_land_in_progress(item_id=5)
    # A live automod-shaped holder: this process, made to read as one.
    lock.write_text(json.dumps({"pid": os.getpid(), "owner": "gate-SM_live",
                                "since": time.time()}))
    import scripts.automod.state as ST
    orig = ST.marker_pid_is_live
    try:
        ST.marker_pid_is_live = lambda pid, since=None: pid == os.getpid()
        live = S.vault_land_in_progress(item_id=5)
    finally:
        ST.marker_pid_is_live = orig
    assert live["tests_lock_holder"]["owner"] == "gate-SM_live", live
    assert "gate-SM_live" in S.vault_land_in_flight_text(live)


def test_an_item_less_land_is_keyed_by_session_and_one_without_either_writes_nothing(
        monkeypatch):
    seen = {}

    def fake(paths, message, **kw):
        seen["by_session"] = S.vault_land_in_progress(session_id="s9")
        return {}

    monkeypatch.setattr(V, "_land", fake)
    V.land(["a.md"], "m", session_id="s9")
    assert seen["by_session"] is not None
    assert S.vault_land_marker_path() is None  # neither item nor session: no key
    S.VAULT_LAND_DIR.mkdir(parents=True, exist_ok=True)
    V.land(["a.md"], "m")
    assert not list((S.VAULT_LAND_DIR).glob("*.json"))


def test_the_marker_lives_beside_the_ledger_unless_pinned(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "VAULT_LAND_DIR", None)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "elsewhere" / "promotions.jsonl")
    assert S.vault_land_marker_path(item_id=3) == tmp_path / "elsewhere" / "vault_lands" / "item-3.json"


# ─── #4628: the land is handed back, not waited out ───────────────────────────
#
# `automod_vault_land` used to hold its caller's turn for the whole land, and the land
# costs far more than any caller may wait: of the 165 `vault_land` rows in
# `~/.local/state/lloyd-automod/promotions.jsonl` dated November 2026, the median
# `guards.seconds` is 900.0 and the maximum 2389.3, and 12 of the 17 autonomy runs that
# month died at their `timeout_seconds` with this one call in flight (`idle_seconds`
# 133.1-659.8, so idle, never busy). Past the wait the handler now answers with the
# marker this file already pins, and the land continues to its own ledger row in
# lloyd-mcp.
#
# The nodes cross the seam the fix lives on — `agent_mcp.automod.call_tool`, which
# dispatches its body through `asyncio.to_thread` and now spawns the land's own thread —
# and hold the REAL `vault_round.land` and the real vault writer: the land is slowed
# inside `validate()`, the leg that runs before any `git add`, so the handback is
# observed while the land is genuinely still in flight rather than against a stand-in
# that could not have committed anything anyway.
#
# Every node releases the held land and waits for its thread before returning. pytest's
# `monkeypatch` puts `V.VAULT` back at the LIVE vault at teardown, and a land still
# running at that instant would finish its commit against the real vault.

BOUND = 0.4
LAND_ARGS = {"paths": ["backlog/4628-item.md"], "message": "item: promote #4628"}
# The bytes the land is asked to commit: a status flip `validate()` accepts…
GOOD_BODY = "---\nstatus: done\n---\n# item\n"
# …and one it refuses for real, by YAML. A `backlog/*.md` carries no loader, so
# `validate()` reaches `loader_errors` only for files it can load and never for these:
# the check that actually fires on this path is the front-matter parse, so the refusal
# node breaks that rather than stubbing a rail that would not have run.
BAD_BODY = "---\nstatus: done\nreview: [unclosed\n---\n# item\n"


def _wait_for(pred, timeout=30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _git(vault, *args) -> str:
    return subprocess.run(["git", *args], cwd=str(vault),
                          capture_output=True, text=True).stdout.strip()


def _scratch_vault(dir_, monkeypatch, *, body=GOOD_BODY):
    """A git vault holding one tracked backlog item, modified but not committed: the
    smallest thing a real `land()` can be asked to commit, and the same shape
    `test_a_vault_landing_with_no_item_id_is_attributed_to_the_turn_that_made_it` uses."""
    vault = dir_ / "obsidian"
    (vault / "backlog").mkdir(parents=True)
    _git(vault, "init", "-q", "-b", "main")
    _git(vault, "config", "user.email", "t@e.com")
    _git(vault, "config", "user.name", "t")
    (vault / "backlog" / "4628-item.md").write_text("---\nstatus: draft\n---\n# item\n")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-q", "-m", "base")
    base = _git(vault, "rev-parse", "HEAD")
    (vault / "backlog" / "4628-item.md").write_text(body)
    monkeypatch.setattr(V, "VAULT", vault)
    monkeypatch.setattr(V, "loader_errors", lambda paths: [])
    return vault, base


async def _hand_back_a_blocked_land(dir_, monkeypatch, *, body=GOOD_BODY):
    """Ask the real handler for a land and hold that land inside `validate()`.

    Returns `(payload, waited_s, is_error, vault, base_sha, release)`. `release` is
    unset on return, so the land is still in flight when the handler answers and the
    node decides when, and how, it is allowed to finish.
    """
    import agent_mcp.automod as AM
    from agent_mcp import _task_registry

    vault, base = _scratch_vault(dir_, monkeypatch, body=body)
    monkeypatch.setattr(AM, "VAULT_LAND_HANDBACK_SECONDS", BOUND)
    release = threading.Event()
    real_validate = V.validate

    def held_validate(paths, session_id=None):
        release.wait(30)
        return real_validate(paths, session_id=session_id)

    monkeypatch.setattr(V, "validate", held_validate)
    token = _task_registry.current_session_id.set("s4628")
    try:
        began = time.monotonic()
        res = await AM.call_tool("automod_vault_land", LAND_ARGS)
        waited = time.monotonic() - began
    finally:
        _task_registry.current_session_id.reset(token)
    return json.loads(res.content[0].text), waited, res.is_error, vault, base, release


def _finish_the_land(release):
    """Let the held land run to its own end and wait for it — see the section note."""
    release.set()
    assert _wait_for(lambda: S.read_vault_land_marker(session_id="s4628") is None), \
        "the land's thread never reached its finally"


def _land_rows():
    return [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "vault_land"]


def test_the_handback_bound_is_under_the_ceiling_it_exists_to_beat():
    """#4628 clause 1's number, pinned where it is written.

    The bound exists to precede `CALL_TIMEOUT_SECONDS` (660.0, `app/harness/mcp_pool.py`),
    past which the pool reclaims the call, the run sits with no harness event, and the
    autonomy cap reads as the cause of a death the land caused. 120 s sits under that
    ceiling and under the tightest `timeout_seconds` of the tasks that still call the
    tool (#78's 1200 s, since #4563 took the land off #86), while the November median
    land cost 900 s — so an ordinary land is always the one handed back, never the
    caller.
    """
    import agent_mcp.automod as AM
    from app.harness.mcp_pool import CALL_TIMEOUT_SECONDS

    assert 0 < AM.VAULT_LAND_HANDBACK_SECONDS <= 120.0, AM.VAULT_LAND_HANDBACK_SECONDS
    assert AM.VAULT_LAND_HANDBACK_SECONDS < CALL_TIMEOUT_SECONDS


async def test_a_land_still_running_when_the_bound_expires_hands_the_caller_back(
        _scratch_state, monkeypatch):
    """Clause 1, across the seam the fix lives on: `agent_mcp.automod.call_tool`.

    The land is held before any `git add`, so at the instant the handler answers nothing
    is committed and the marker is live: the answer has to say all of that, name the
    marker's own fields, and tell the caller not to call again.
    """
    out, waited, is_error, vault, base, release = await _hand_back_a_blocked_land(
        _scratch_state, monkeypatch)
    try:
        assert not is_error, out
        assert waited < BOUND + 2, \
            f"the caller waited {waited:.1f} s for a land that was still blocked"
        assert out["vault_land_in_flight"] is True and out["landed"] is False, out
        assert out["commit"] is None, "an in-flight land answered with a commit sha"
        assert out["session_id"] == "s4628" and out["item_id"] is None, out
        assert out["stage"] == "review" and out["elapsed_s"] >= 0, out
        assert out["paths"] == ["backlog/4628-item.md"], out
        assert "no vault commit has happened yet" in out["no_commit_yet"], out
        assert "Do not call automod_vault_land again" in out["next"], out
        assert _git(vault, "rev-parse", "HEAD") == base, \
            "the land committed on its way to handing the caller back"
        assert S.vault_land_in_progress(session_id="s4628") is not None
    finally:
        _finish_the_land(release)


async def test_the_handed_back_land_still_writes_its_row_and_clears_its_marker(
        _scratch_state, monkeypatch):
    """Clause 3: the early answer is not an early exit.

    Once released, the detached land runs the real writer: exactly one `vault_land`
    row, carrying the commit sha and the paths a synchronous call would have written,
    and then the marker is gone so a later land is not refused.
    """
    out, waited, is_error, vault, base, release = await _hand_back_a_blocked_land(
        _scratch_state, monkeypatch)
    assert out["vault_land_in_flight"] is True, out
    assert _land_rows() == [], "the land ledgered a row before its caller was handed back"
    _finish_the_land(release)

    rows = _land_rows()
    assert len(rows) == 1, f"expected exactly one vault_land row, got {rows}"
    head = _git(vault, "rev-parse", "HEAD")
    assert head != base, "the detached land never committed"
    assert rows[0]["ok"] is True and rows[0]["commit"] == head, rows[0]
    assert rows[0]["paths"] == ["backlog/4628-item.md"], rows[0]
    assert rows[0]["session_id"] == "s4628", rows[0]
    assert S.vault_land_in_progress(session_id="s4628") is None, \
        "the marker outlived the land, so the next call would be refused"


async def test_a_land_that_fails_validation_after_the_handback_commits_nothing(
        _scratch_state, monkeypatch):
    """Clause 4: handing the caller back must not launder a failure.

    The refusal arrives after the early answer, in the land's own thread. Nothing may
    be committed, the vault tree has to be back as it was, and the ledger still has to
    carry the refusal naming the paths it refused — the record is the only thing the
    caller is still connected to.
    """
    out, waited, is_error, vault, base, release = await _hand_back_a_blocked_land(
        _scratch_state, monkeypatch, body=BAD_BODY)
    assert out["vault_land_in_flight"] is True, out
    _finish_the_land(release)

    rows = _land_rows()
    assert len(rows) == 1, f"expected exactly one vault_land row, got {rows}"
    assert rows[0]["ok"] is False, rows[0]
    assert rows[0]["paths"] == ["backlog/4628-item.md"], rows[0]
    assert rows[0]["errors"] == [
        "backlog/4628-item.md: front matter is not valid YAML: while parsing a flow sequence"], \
        rows[0]
    assert _git(vault, "rev-parse", "HEAD") == base, "a refused land committed a vault change"
    assert _git(vault, "status", "--porcelain") == "", "the vault tree was left changed"
    assert "status: draft" in (vault / "backlog" / "4628-item.md").read_text()
    assert S.vault_land_in_progress(session_id="s4628") is None


async def test_a_land_that_finishes_inside_the_bound_answers_exactly_as_the_lander_dict(
        _scratch_state, monkeypatch):
    """Clause 2, on the hop the lander's own dict does not cross by itself.

    A land that comes back within the bound is not re-projected: the caller's JSON is
    `land()`'s return plus `note`, keys and all. `commit`, `paths` and `guards` are what
    the attribution and seam guards read, so a fast path that grew a wrapper shape
    would break them while still looking green here.
    """
    import agent_mcp.automod as AM
    from agent_mcp import _task_registry

    monkeypatch.setattr(AM, "VAULT_LAND_HANDBACK_SECONDS", 30.0)
    returned = {"ok": True, "commit": "a15aa2ebf", "paths": ["backlog/4628-item.md"],
                "guards": {"state": "skipped", "refuse": False}}
    monkeypatch.setattr(V, "_land", lambda paths, message, **kw: dict(returned))
    token = _task_registry.current_session_id.set("s-fast")
    try:
        began = time.monotonic()
        res = await AM.call_tool("automod_vault_land", LAND_ARGS)
    finally:
        _task_registry.current_session_id.reset(token)
    out = json.loads(res.content[0].text)
    assert not res.is_error, out
    assert time.monotonic() - began < BOUND, "a land that finished fast was not fast"
    assert {k: v for k, v in out.items() if k != "note"} == returned, out
    assert "vault_land_in_flight" not in out, out


async def test_a_land_with_no_marker_key_is_not_detached(_scratch_state, monkeypatch):
    """The bound pays for itself only while a marker proves the land is single.

    `state.vault_land_marker_path` has no key when neither an item nor a session is
    present, so a detached call there could be followed by a second one that commits
    the same paths twice — the failure #4583's refusal exists to stop. Such a caller is
    handed the synchronous land it always had, and the wait is its own witness.
    """
    import agent_mcp.automod as AM

    monkeypatch.setattr(AM, "VAULT_LAND_HANDBACK_SECONDS", BOUND)
    S.VAULT_LAND_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(V, "_land", lambda paths, message, **kw: time.sleep(1.0)
                        or {"ok": True, "commit": "deadbeef"})
    began = time.monotonic()
    res = await AM.call_tool("automod_vault_land", LAND_ARGS)   # no session, no item
    waited = time.monotonic() - began
    out = json.loads(res.content[0].text)
    assert waited > BOUND, "a land with no marker key was detached from its caller"
    assert out["ok"] is True and out["commit"] == "deadbeef", out
    assert not list(S.VAULT_LAND_DIR.glob("*.json")), "a keyless land wrote a marker"


# ─── #4763: the handback names how long a land actually takes ──────────────────
#
# The bound hands the caller back at 120 s and tells it `elapsed_s`; until #4763 it said
# nothing about what a land costs, so the only duration in the answer was
# `handback_bound_s` — the WAIT bound, a fraction of an ordinary land. A run holding
# `elapsed_s: 499` therefore read "over the bound" where the ledger said "well under the
# slowest land", and #4762 is the result: filed high-priority with "13+ min later" in its
# body and "Cycle complete; land stalled." in its activity log, over a land that wrote its
# `vault_land` row 900 s after it opened.
#
# So the reference is DERIVED at answer time off the ledger's own `guards.seconds`, in
# `state.vault_land_duration_stats`, and appears as one shared clause in the payload key,
# the in-progress sentence and the refusal text. No node below asserts a duration that is
# written into the code, and one of them edits a seeded ledger row to prove it: the answer
# moves with the row, which no hardcoded figure could do.
#
# `_live_marker` monkeypatches `state._proc_start_epoch` to None. That is the module's own
# fail-open arm — `_vault_land_marker_live` returns True when a process start time cannot
# be read — and it stands in for nothing under test: liveness still rests on a real, live
# pid, and without it a marker could not be back-dated past the age of the pytest process
# itself, which is exactly the elapsed these nodes have to set.

MEDIAN_LABEL = re.compile(r"median of ([\d.]+) s")
AT_MOST_LABEL = re.compile(r"at most ([\d.]+) s")
#: The words that tell a caller to go and file a defect. None of them belongs in an answer
#: about a land inside its measured maximum with a live pid — that is the sentence #4762
#: wrote about a healthy land, and the payload is where it decided to write it.
STALL_WORDS = ("stall", "stuck", "hung")
#: The three durations every answer node below seeds: median 300.0, p90 and max 900.0.
SEED_SECONDS = (100.0, 300.0, 900.0)


def _seed_lands(*seconds):
    """Ledger `vault_land` rows with these `guards.seconds`, oldest first."""
    for s in seconds:
        S.append_event({"event": "vault_land", "ok": True, "item_id": 4763,
                        "guards": {"seconds": s}})


def _live_marker(item_id, monkeypatch, *, age_s=0.0):
    """A marker this process owns, back-dated by `age_s`: a land genuinely in flight."""
    monkeypatch.setattr(S, "_proc_start_epoch", lambda pid: None)
    S.write_vault_land_marker(item_id=item_id, paths=["backlog/4763-item.md"])
    path = S.vault_land_marker_path(item_id=item_id)
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec["started_at"] = time.time() - age_s
    path.write_text(json.dumps(rec), encoding="utf-8")
    live = S.vault_land_in_progress(item_id=item_id)
    assert live is not None, "the fixture's own marker did not read as a live land"
    return live


def _answer(item_id, *, waited_s=120.4):
    """The answer a run is holding at the moment it decides, from the real builder."""
    import agent_mcp.automod as AM
    return AM._handback_answer(S, paths=["backlog/4763-item.md"], item_id=item_id,
                               session_id="s4763", waited_s=waited_s)


def _said(out, *keys) -> str:
    """Every sentence the answer writes for the caller to read, joined for word checks."""
    return " ".join(str(out[k]) for k in keys)


def test_the_duration_reference_is_derived_from_the_ledger_and_n_zero_safe():
    """Clause 1: `{n, median_s, p90_s, max_s}` off `guards.seconds`, or `{"n": 0}`.

    The n=0 arm is the one that matters: #4763's rule is that a stall needs a measured
    maximum to be past, so a ledger with no history must yield no reference at all rather
    than a zero, which would make every land past its maximum.
    """
    assert S.vault_land_duration_stats() == {"n": 0}, \
        "an empty ledger must report no reference, not a zero median to be exceeded"
    # A row that is not a land, and lands whose duration cannot be read, are no numbers.
    S.append_event({"event": "gate", "rung": "tests", "guards": {"seconds": 5.0}})
    S.append_event({"event": "vault_land", "ok": False})
    S.append_event({"event": "vault_land", "ok": True, "guards": {"seconds": None}})
    S.append_event({"event": "vault_land", "ok": True, "guards": "not a dict"})
    S.append_event({"event": "vault_land", "ok": True, "guards": {"seconds": True}})
    S.append_event({"event": "vault_land", "ok": True, "guards": {"seconds": "900"}})
    _seed_lands(*SEED_SECONDS)
    assert S.vault_land_duration_stats() == {"n": 3, "median_s": 300.0, "p90_s": 900.0,
                                             "max_s": 900.0}


def test_the_reference_reads_the_newest_twenty_lands_and_no_further(tmp_path):
    """The window is the newest 20 rows, so a land that stopped being slow stops counting.

    The 9999.0 s row is the oldest in the file: if the window were "everything", or the
    rows were taken in the wrong order, `max_s` would be 9999.0 and a caller would be told
    no land is ever past its maximum.
    """
    ledger = tmp_path / "promotions.jsonl"
    rows = [{"event": "vault_land", "ok": True, "guards": {"seconds": 9999.0}}]
    rows += [{"event": "vault_land", "ok": True, "guards": {"seconds": float(i)}}
             for i in range(1, 26)]
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert S.vault_land_duration_stats(ledger) == {"n": 20, "median_s": 15.5,
                                                   "p90_s": 23.0, "max_s": 25.0}


# ─── #5211: the rationale behind that conclusion, and the number that rotted ─────
#
# The docstring explained the median's skew as a cap: "900.0 s is
# `vault_guards.PROBE_BUDGET_CEILING_S`, and a large band of rows clamp there". A constant
# copied into prose, so the ceiling going 900.0 to 1200.0 in 135e49652 invalidated it while
# the conclusion it supported stayed right. Measured on the live ledger 2026-12-14, the
# newest 20 lands run 227.7 s to 3510.7 s with a median of 1726.7 s — ABOVE both ceilings, so
# no clamp at either value can be what puts the median there — while `lock_wait_s` over the
# 89 rows carrying it has a mean of 803.3 s and a max of 2401.0 s, and no row anywhere in the
# 138 measured lands sits at 1200.0. The fix names the queue and states no ceiling figure,
# because writing today's value in its place is exactly how the next bump re-stales it. These
# nodes fail if the reason reverts to a cap, if a fresh literal is written in its place, or if
# the dated #4762 instance the helper exists because of goes out with the wrong claim.

#: The #4762 instance, verbatim, as the docstring records it. Clause 3's object: the fix
#: deletes a causal claim, not the dated measurement that made this helper necessary. The
#: comparison below is whitespace-flattened so a reflow of the prose cannot fail it — what
#: has to survive is the sentence's content, not its wrapping.
HISTORICAL_4762_SENTENCE = (
    '#4762 was filed 499 s into a land that committed at 900 s, its body claiming '
    '"13+ min later", because the one figure the run could see was the 120 s wait bound.')

#: A ceiling value, in either spelling the code uses, that must not reappear in prose.
CEILING_FIGURES = ("900", "1200")


def _duration_rationale() -> str:
    """The `vault_land_duration_stats` docstring, wrapping flattened.

    This docstring is the only prose that says why the median is not the stall threshold, so
    it is what a future reader trusts — and nothing but a test like this one re-reads it.
    """
    doc = S.vault_land_duration_stats.__doc__
    assert doc, "the helper lost the docstring that carries its rationale"
    return re.sub(r"\s+", " ", doc).strip()


def test_the_duration_rationale_blames_the_queue_and_names_no_ceiling_value():
    """Clauses 1 and 2: no probe-ceiling claim anywhere, and `lock_wait_s` named instead.

    Two halves, both load-bearing. Removing the wrong cause must not leave the sentence with
    no cause at all, so it asks for the token `lock_wait_s` and for the conclusion verbatim
    ("judged against `max_s` and never against the median"). And it asks for the ceiling
    figures NOWHERE but the dated #4762 sentence, which clause 3 pins — a rationale that
    states a budget value is a rationale the next `PROBE_BUDGET_CEILING_S` bump invalidates,
    which is the defect this item exists to close.
    """
    doc = _duration_rationale()
    assert "PROBE_BUDGET_CEILING_S" not in doc, \
        "the rationale names the probe budget ceiling constant again"
    assert "clamp" not in doc.lower(), \
        f"the rationale still blames a cap artefact: {doc}"
    assert "lock_wait_s" in doc, \
        "the rationale states no cause for the skew now the cap claim is gone"
    assert re.search(r"judged against `max_s` and never against the median", doc), \
        f"the conclusion the whole helper exists for is gone from its own rationale: {doc}"
    everywhere_but_4762 = doc.replace(HISTORICAL_4762_SENTENCE, " ")
    for figure in CEILING_FIGURES:
        assert figure not in everywhere_but_4762, \
            f"a figure {figure} is in the prose again, where the next bump will stale it"


def test_the_duration_rationale_keeps_the_dated_4762_measurement():
    """Clause 3: the sentence that says why this reference exists stays in the file.

    `guards.seconds: 900` on #4762's land is a dated observation, not a standing claim about
    a ceiling, and it is the reason a caller of this helper was ever handed a duration at all.
    Deleting it with the wrong causal sentence would remove the evidence, so this node pins
    the sentence and the next one pins what the reference still has to be without it.
    """
    doc = _duration_rationale()
    assert HISTORICAL_4762_SENTENCE in doc, (
        "the dated #4762 instance went out with the cap claim: "
        f"expected {HISTORICAL_4762_SENTENCE!r} in {doc!r}")


def test_the_duration_reference_is_still_derived_after_the_rationale_change():
    """Clause 4, re-pinned from this side: only prose moved.

    The same three facts the rationale describes, read off a seeded ledger and an empty one:
    the derived quartiles, `vault_land_duration_note`'s load-bearing `median of` / `at most`
    labels, and a stall verdict that needs a measured maximum before it can say stalled. A
    docstring edit that touched behaviour would fail here while the answer nodes above,
    reaching the same helpers through `agent_mcp.automod._handback_answer`, stayed green.
    """
    assert S.vault_land_duration_stats() == {"n": 0}
    assert S.vault_land_over_measured_maximum({"elapsed_s": 5000.0}) is False, \
        "with no history an enormous elapsed is not evidence of a stall"
    assert "no measured duration" in S.vault_land_duration_note(), \
        "the n=0 note stopped saying it has nothing to compare against"
    _seed_lands(*SEED_SECONDS)
    st = S.vault_land_duration_stats()
    assert st == {"n": 3, "median_s": 300.0, "p90_s": 900.0, "max_s": 900.0}, st
    note = S.vault_land_duration_note(st)
    assert float(MEDIAN_LABEL.search(note).group(1)) == st["median_s"], note
    assert float(AT_MOST_LABEL.search(note).group(1)) == st["max_s"], note
    assert S.vault_land_over_measured_maximum({"elapsed_s": 900.0}, st) is False
    assert S.vault_land_over_measured_maximum({"elapsed_s": 900.1}, st) is True, \
        "the stall verdict stopped being a comparison against the derived max_s"


def test_the_handback_key_and_the_in_progress_sentence_both_carry_the_derived_median(
        monkeypatch):
    """Clause 2: the figure is in the payload AND the sentence, and moves with the ledger.

    499 s is #4762's own elapsed against a 900.0 s maximum: the state that was filed as a
    defect. The second half of this node rewrites the seeded 300.0 s row to 700.0 s and
    re-reads the answer — the only check that the 300.0 asserted in the first half came
    from the ledger rather than from a literal in the code.
    """
    _seed_lands(*SEED_SECONDS)
    _live_marker(4763, monkeypatch, age_s=499.0)
    out = _answer(4763)
    assert out["land_duration"] == {"n": 3, "median_s": 300.0, "p90_s": 900.0,
                                    "max_s": 900.0}, out["land_duration"]
    assert MEDIAN_LABEL.search(out["no_commit_yet"]), out["no_commit_yet"]
    assert float(MEDIAN_LABEL.search(out["no_commit_yet"]).group(1)) == 300.0
    assert AT_MOST_LABEL.search(out["no_commit_yet"]), out["no_commit_yet"]

    ledger = S.LEDGER_PATH
    ledger.write_text(ledger.read_text(encoding="utf-8").replace('"seconds": 300.0',
                                                                 '"seconds": 700.0'),
                      encoding="utf-8")
    moved = _answer(4763)
    assert moved["land_duration"]["median_s"] == 700.0, moved["land_duration"]
    assert float(MEDIAN_LABEL.search(moved["no_commit_yet"]).group(1)) == 700.0, \
        "the sentence kept the old median after the ledger moved"


def test_the_handback_and_the_refusal_text_carry_the_same_figure_as_the_key(monkeypatch):
    """Clause 3: one number, three surfaces — the key, `in_flight`, and the refusal.

    `in_flight` is `state.vault_land_in_flight_text` verbatim and that function is also
    what `vault_round.land()` raises at a second caller, so reading the figure out of both
    is what shows the two surfaces cannot drift: a run that saw one and re-read the other
    would have two answers to the same question.
    """
    _seed_lands(*SEED_SECONDS)
    live = _live_marker(4763, monkeypatch, age_s=499.0)
    out = _answer(4763)
    refusal = S.vault_land_in_flight_text(live)
    for label, key in ((MEDIAN_LABEL, "median_s"), (AT_MOST_LABEL, "max_s")):
        in_answer = float(label.search(out["in_flight"]).group(1))
        in_refusal = float(label.search(refusal).group(1))
        assert in_answer == out["land_duration"][key] == in_refusal, (
            key, in_answer, in_refusal, out["land_duration"], refusal)


def test_a_live_marker_under_the_measured_maximum_reads_as_a_land_in_progress(monkeypatch):
    """Clause 4: 499 s on a live marker under a 900.0 s maximum earns no stall wording.

    This is the exact state #4762 decided about, and the answer it earned said the land was
    still running — which it was, for another 400 s.
    """
    _seed_lands(*SEED_SECONDS)
    _live_marker(4763, monkeypatch, age_s=499.0)
    out = _answer(4763)
    assert out["land_status"] == "in_progress", out
    assert 499.0 <= out["elapsed_s"] < out["land_duration"]["max_s"], out
    assert out["commit"] is None and out["landed"] is False, out
    words = [w for w in STALL_WORDS if w in _said(out, "no_commit_yet", "next", "in_flight")]
    assert not words, f"stall wording {words} on a live land inside its maximum: {_said(out)}"
    assert "no vault commit has happened yet" in out["no_commit_yet"], out
    assert "Do not call automod_vault_land again" in out["next"], out


def test_a_live_marker_reads_as_in_progress_with_no_land_history_at_all(monkeypatch):
    """Clause 4's n=0 arm: no reference is not a reference that has been exceeded.

    1800 s is over the historical median and over the wait bound by 15x, and with no land
    yet in the ledger there is nothing measured for it to be past — so the answer still
    reads as a land in progress, and says plainly that it has no duration to judge by.
    """
    live = _live_marker(4763, monkeypatch, age_s=1800.0)
    assert S.vault_land_over_measured_maximum(live) is False
    out = _answer(4763)
    assert out["land_duration"] == {"n": 0, "median_s": None, "p90_s": None, "max_s": None}
    assert out["land_status"] == "in_progress", out
    words = [w for w in STALL_WORDS if w in _said(out, "no_commit_yet", "next", "in_flight")]
    assert not words, f"stall wording {words} with no measured maximum to be past"
    assert MEDIAN_LABEL.search(out["no_commit_yet"]) is None, \
        "an n=0 answer invented a median"
    assert "no measured duration" in out["no_commit_yet"], out["no_commit_yet"]
    assert "Do not call automod_vault_land again" in out["next"], out


def test_a_live_marker_past_the_measured_maximum_is_the_one_elapsed_that_says_stalled(
        monkeypatch):
    """Clauses 4 and 5: past 900.0 s on a live pid, the word and the refusal both stand.

    2800 s is past the maximum the ledger records, so this is the elapsed that earns the
    word — and the marker is live, so the paths are still owned and a retry is still
    refused. The two stalls in this file differ in exactly that second half.
    """
    _seed_lands(*SEED_SECONDS)
    _live_marker(4763, monkeypatch, age_s=2800.0)
    out = _answer(4763)
    assert out["land_status"] == "over_measured_maximum", out
    assert out["elapsed_s"] > out["land_duration"]["max_s"], out
    assert "stalled" in out["no_commit_yet"], out["no_commit_yet"]
    assert "stall" in out["in_flight"], \
        "the refusal a second caller gets stayed polite while the answer called it stalled"
    assert "Do not call automod_vault_land again" in out["next"], \
        "a live marker still owns these paths, so a retry must stay refused"


def test_a_dead_marker_promises_no_row_and_says_a_fresh_land_is_not_refused(monkeypatch):
    """Clause 5: the other stall asks the opposite thing of the caller.

    #4762 asserted a stalled land "holds the per-item in-flight marker, so a later run
    cannot land these paths either". The code refutes it — `vault_land_in_progress` answers
    None once the pid is gone — so this answer must not promise a `vault_land` row a dead
    thread cannot write, and must send the caller to make the call again.
    """
    _seed_lands(*SEED_SECONDS)
    dead = _dead_pid()
    S.write_vault_land_marker(item_id=4763, paths=["backlog/4763-item.md"], pid=dead)
    assert S.vault_land_in_progress(item_id=4763) is None
    out = _answer(4763)
    assert out["land_status"] == "marker_process_gone", out
    said = _said(out, "no_commit_yet", "next", "in_flight")
    assert "no `vault_land` row will be written" in out["no_commit_yet"], out
    assert "will write its own `vault_land` row" not in said, \
        f"a dead land was still promised a row: {said}"
    assert "Call automod_vault_land again" in out["next"], out["next"]
    assert str(dead) in said, "the answer did not name the pid it judged gone"


def test_a_land_thread_that_never_wrote_its_marker_is_still_reported_as_running(
        monkeypatch):
    """The grace window: a live thread with no marker is neither a stall nor a dead land.

    `land()` writes its marker as its first act, so this is a sub-second window the bound
    can land inside. The answer keeps the retry refusal (the thread owns the paths) and
    claims no marker, because there is none to claim.
    """
    out = _answer(4763, waited_s=120.4)
    assert out["land_status"] == "in_progress", out
    assert "had not written its in-flight marker" in out["no_commit_yet"], out
    assert "could not be read" in out["in_flight"], out["in_flight"]
    assert "Do not call automod_vault_land again" in out["next"], out
    words = [w for w in STALL_WORDS if w in _said(out, "no_commit_yet", "next", "in_flight")]
    assert not words, f"stall wording {words} on a thread this process is still running"


# ---------------------------------------------------------------------------
# #5202 — the second consumer of these markers.
#
# A `nightly-skills-management` pre-run snapshot runs `vault-commit.sh` with a message
# and no pathspec, which stages every dirty path in the vault. Vault `6a167ad2d`
# (2026-12-14 11:07:16Z) took the two paths named by item 5199's marker, live since
# 10:50:37Z, plus two more named by a second marker live since 10:10:18Z; the land's
# own commit step then truthfully refused itself ("nothing to commit on those paths")
# and the round's prose sat under a snapshot subject, `git blame` naming
# `nightly-skills-management` as its writer. The wrapper now asks one python rung which
# of its dirty paths a live marker names, and this section pins that the answer comes
# from THIS module's liveness rule and not a copy of it — because a marker that read
# live to `vault_land_in_progress` (the retry refusal) and dead to the sweep would let
# the snapshot commit exactly the content the refusal is protecting.
#
# The rule those tests must respect: live means the pid is alive AND the process began
# no later than the marker's stamp (+ `MARKER_START_SLACK_S`). So a stamp OLDER than
# this test process's own start is the RECYCLED-pid arm — dead — and two markers are
# made live-but-differently-aged by stamping them after `_proc_start_epoch(os.getpid())`.
# ---------------------------------------------------------------------------

def _holdings_rung():
    """The rung `vault-commit.sh` calls, loaded by path.

    `scripts/util/` is not a package (no `__init__.py`), so import-by-name is not
    available — the same route `sqlite_sidecar_findings` takes in its own test. Loading
    it as a module rather than shelling out is what lets these tests pin WHICH function
    decided: monkeypatching `S` moves the rung's answer only if the rung really asks
    `S`.
    """
    spec = importlib.util.spec_from_file_location(
        "vault_land_holdings",
        Path(__file__).resolve().parents[1] / "scripts" / "util" / "vault_land_holdings.py")
    assert spec is not None and spec.loader is not None, "the rung is not where this test looks"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HOLDINGS = _holdings_rung()

#: The vault the rung strips absolute entries against. A path is only ever held if it
#: is a candidate, so the value matters only for an entry given as `/vault/memory/x.md`.
_VAULT = Path("/vault")


def _land_dir() -> Path:
    """The scratch land dir the autouse fixture points state at.

    Narrowed through an assert rather than left as the attribute: `VAULT_LAND_DIR` is
    typed `Path | None` because None means "beside the ledger", and every test here has
    the fixture above setting it to scratch.
    """
    directory = S.VAULT_LAND_DIR
    assert directory is not None, "the fixture did not isolate VAULT_LAND_DIR"
    return directory


def _marker(item_id, paths, *, pid=None, started_at=None, session_id=""):
    """A marker file in the scratch state dir, with the stamp and pid the arm needs.

    Written directly rather than through `write_vault_land_marker`, which always stamps
    `time.time()` and so cannot stage the aged arms this needs.
    """
    directory = _land_dir()
    directory.mkdir(parents=True, exist_ok=True)
    key = f"item-{item_id}" if item_id is not None else f"session-{session_id}"
    path = directory / f"{key}.json"
    path.write_text(json.dumps({
        "pid": pid if pid is not None else os.getpid(),
        "started_at": (time.time() if started_at is None else started_at),
        "started_iso": "2026-12-14T10:50:37Z",
        "item_id": item_id, "session_id": session_id, "paths": list(paths)}),
        encoding="utf-8")
    return path


def _stamp_after_this_process_began(offset: float) -> float:
    """A marker stamp that postdates this process's start, so the marker is live.

    Derived from the same clock the rule reads instead of from a guessed process start:
    `time.time()` alone would do for one marker, and the ordering claim needs two.
    """
    began = S._proc_start_epoch(os.getpid())
    return (began if began is not None else time.time() - 60.0) + offset


def test_a_live_marker_is_live_to_the_refusal_and_to_the_sweep_alike():
    """One live marker, one verdict, every door that reads it.

    `vault_land_in_progress` is what refuses a second `automod_vault_land` for the same
    item; `live_vault_land_markers` is what tells the snapshot door to keep its hands
    off. They must agree in the same direction on the same bytes — this is the shape of
    item 5199's land, whose marker named `skills/nightly-reflection-signals/SKILL.md`
    while its pid was alive.
    """
    _marker(5199, ["skills/nightly-reflection-signals/SKILL.md"])
    assert S.vault_land_in_progress(item_id=5199) is not None, "the refusal says not in flight"
    assert [rec["item_id"] for rec in S.live_vault_land_markers()] == [5199]
    assert [p for p, _ in HOLDINGS.held_paths(
        ["skills/nightly-reflection-signals/SKILL.md"], _VAULT)] == [
        "skills/nightly-reflection-signals/SKILL.md"]


def test_a_dead_marker_is_dead_to_the_refusal_and_to_the_sweep_alike():
    """Both dead arms, and the common one is the reason they must be dead.

    A gone pid is a land whose process died — lloyd-mcp restarted underneath it. A pid
    that began AFTER its own stamp is a recycled number, and `kill -0` alone would call
    it alive: the live marker in that case holds whatever it names (one marker on disk
    at triage names `lloyd/MEMORY.md`) out of every later commit, forever. Both agree
    with the refusal, because both read the same function. A marker keyed on file
    EXISTENCE would instead freeze the nightly snapshot on unowned paths permanently —
    5 of the 5 markers on disk when #5202 was triaged were dead, the oldest ~15 days.
    """
    _marker(3, ["memory/gone-pid.md"], pid=_dead_pid())
    _marker(4, ["memory/recycled-pid.md"],
            started_at=_stamp_after_this_process_began(-3600.0))
    for item_id in (3, 4):
        assert S.vault_land_in_progress(item_id=item_id) is None
    assert S.live_vault_land_markers() == []
    assert HOLDINGS.held_paths(["memory/gone-pid.md", "memory/recycled-pid.md"],
                              _VAULT) == []


def test_live_vault_land_markers_answers_for_every_land_at_once_oldest_first():
    """The reader the sweep needs, and why the per-item reader is not enough.

    `vault_land_in_progress` answers for ONE item — the question a retried land asks. A
    door about to commit the whole vault has to ask about every land in the tree at
    once, oldest stamp first (that is what lets the report name the earliest owner when
    two lands name one path, which is what `6a167ad2d` did — two lands, one commit).
    The unparseable file is the state a killed writer leaves behind: read as not live,
    like `read_vault_land_marker` reads it as nothing, so it cannot hold a path hostage.
    """
    _marker(1, ["memory/older.md"], started_at=_stamp_after_this_process_began(1.0))
    _marker(2, ["memory/newer.md"], started_at=_stamp_after_this_process_began(2.0))
    (_land_dir() / "item-5.json").write_text("{not json", encoding="utf-8")
    live = S.live_vault_land_markers()
    assert [rec["item_id"] for rec in live] == [1, 2], [rec["item_id"] for rec in live]
    assert [rec["paths"] for rec in live] == [["memory/older.md"], ["memory/newer.md"]]


def test_the_snapshot_rung_asks_states_liveness_rule_and_not_a_copy_of_it(monkeypatch):
    """Clause 3, measured by moving state's answer rather than trusting a reading.

    `S._vault_land_marker_live` is the function `vault_land_in_progress` uses. Forcing
    it True on a GONE pid makes the rung hold the path it names, and forcing it False
    on a live pid makes both doors release it together. A rung carrying its own
    `kill -0` would ignore both flips and stay green here, which is exactly how a
    second definition of liveness starts disagreeing with the refusal in production.
    """
    _marker(5199, ["skills/nightly-reflection-signals/SKILL.md"], pid=_dead_pid())
    assert S.vault_land_in_progress(item_id=5199) is None
    assert HOLDINGS.held_paths(["skills/nightly-reflection-signals/SKILL.md"],
                              _VAULT) == []
    monkeypatch.setattr(S, "_vault_land_marker_live", lambda rec: True)
    assert [p for p, _ in HOLDINGS.held_paths(
        ["skills/nightly-reflection-signals/SKILL.md"], _VAULT)] == [
        "skills/nightly-reflection-signals/SKILL.md"], (
        "the snapshot's skip is not consulting state's liveness rule")
    monkeypatch.setattr(S, "_vault_land_marker_live", lambda rec: False)
    _marker(5199, ["skills/nightly-reflection-signals/SKILL.md"])  # live pid, patched dead
    assert S.vault_land_in_progress(item_id=5199) is None
    assert HOLDINGS.held_paths(["skills/nightly-reflection-signals/SKILL.md"],
                              _VAULT) == []


def test_the_rung_holds_only_a_dirty_candidate_the_marker_names():
    """What the sweep may leave out: a candidate the marker names, or sits under.

    A marker naming a path that is not dirty says nothing — reporting `LEFT DIRTY` for
    a file that was never going into the commit would point a reader at dirt that is not
    there. A marker naming a DIRECTORY has to hold what is under it, because `land()` is
    handed `skills/foo/SKILL.md` while a hand-written marker could name `skills/foo`.
    The trailing slash is the boundary rule, shared with the wrapper's `owns_one_of`, so
    an entry `mem` cannot claim `memory/uncited.md`: two ownership readings in one tree
    must not disagree about what a name covers.
    """
    _marker(5199, ["skills/nightly-reflection-signals/", "memory/cited.md", "mem"])
    held = HOLDINGS.held_paths(
        ["skills/nightly-reflection-signals/SKILL.md",
         "skills/nightly-reflection-signals/probes-archive.md",
         "memory/cited.md", "memory/uncited.md", "knowledge/other.md"], _VAULT)
    assert [p for p, _ in held] == [
        "skills/nightly-reflection-signals/SKILL.md",
        "skills/nightly-reflection-signals/probes-archive.md",
        "memory/cited.md"], held


def test_the_report_names_the_item_when_there_is_one_and_the_session_when_there_is_not():
    """Who a `LEFT DIRTY` line points a reader at.

    `automod_vault_land` keys its marker by item when the caller passed one and by
    session when it did not — which is most prose lands — and a job log reading `item
    None` sends its reader hunting for an item that was never filed.
    """
    _marker(5199, ["memory/a.md"])
    _marker(None, ["memory/b.md"], session_id="20261214_020627_autonomy_9e20")
    owners = dict(HOLDINGS.held_paths(["memory/a.md", "memory/b.md"], _VAULT))
    assert "item 5199" in owners["memory/a.md"], owners["memory/a.md"]
    label = owners["memory/b.md"]
    assert "session 20261214_020627_autonomy_9e20" in label, label
    assert "item None" not in " ".join(owners.values()), owners


def test_handback_names_ledger_and_runnable_terminal_outcome_query(monkeypatch, tmp_path):
    """#5287 clause 3: execute the exact command, not just its substring text."""
    scratch = tmp_path / "state"
    monkeypatch.setattr(S, "STATE_DIR", scratch)
    monkeypatch.setattr(S, "LEDGER_PATH", scratch / "promotions.jsonl")
    monkeypatch.setattr(S, "VAULT_LAND_DIR", scratch / "vault_lands")
    _live_marker(5287, monkeypatch)
    S.append_event({"event": "vault_land", "ok": False, "item_id": 5287,
                    "session_id": "s4763", "paths": ["backlog/4763-item.md"],
                    "reverted": ["backlog/4763-item.md"],
                    "review_reason": "code agreement refused the land"})
    out = _answer(5287)
    said = _said(out, "next")
    assert "~/.local/state/lloyd-automod/promotions.jsonl" in said, said
    command = re.search(r"run `(.+)`", said).group(1)
    completed = subprocess.run(command, shell=True, text=True, capture_output=True,
                               env={"LLOYD_AUTOMOD_STATE": str(S.STATE_DIR),
                                    "PATH": os.environ["PATH"]})
    assert completed.returncode == 0, completed.stderr
    verdict = json.loads(completed.stdout)
    assert verdict["status"] == "refused", verdict
    assert verdict["reverted"] == ["backlog/4763-item.md"], verdict
    assert verdict["review_reason"] == "code agreement refused the land", verdict


def test_terminal_refusal_clears_marker_and_allows_fresh_land(monkeypatch):
    """#5287 clause 4: terminal rows clear the marker; a live marker still refuses."""
    live = _live_marker(5287, monkeypatch)
    assert S.vault_land_in_progress(item_id=5287) == live
    with pytest.raises(V.VaultRoundError, match="already in flight"):
        V.land(["backlog/4763-item.md"], "second", item_id=5287)

    S.clear_vault_land_marker(item_id=5287)

    def refuse(paths, message, **kw):
        raise V.VaultRoundError("code agreement refused the land")

    monkeypatch.setattr(V, "_land", refuse)
    with pytest.raises(V.VaultRoundError, match="code agreement refused"):
        V.land(["backlog/4763-item.md"], "refused", item_id=5287)
    assert S.read_vault_land_marker(item_id=5287) is None, \
        "the land finally block must clear the terminal refusal marker"

    S.append_event({"event": "vault_land", "ok": False, "item_id": 5287,
                    "paths": ["backlog/4763-item.md"],
                    "reverted": ["backlog/4763-item.md"],
                    "review_reason": "code agreement refused the land"})
    out = S.vault_land_outcome(item_id=5287, paths=["backlog/4763-item.md"])
    assert out["status"] == "refused" and out["reverted"] == ["backlog/4763-item.md"], out
    assert out["review_reason"] == "code agreement refused the land", out
    monkeypatch.setattr(V, "_land", lambda paths, message, **kw: {"ok": True})
    assert V.land(["backlog/4763-item.md"], "fresh", item_id=5287) == {"ok": True}
