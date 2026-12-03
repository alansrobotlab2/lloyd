"""The suite-wide guard on the session-backed model runner (#4816).

`tests/conftest.py::_no_test_reaches_the_model_through_the_session_runner` replaces
`run_prompt_in_session` with a raiser before every test. This file is the proof that the
raiser is the thing standing between a triage test and a live turn, and that it stands in
BOTH places the name is held. It exists because a test that forgot its stub filed item
#4813 into Alan's board: the runner posts `/api/message/stream` to the backend, the turn
runs there with the backend's real tools, and the run's `BACKLOG_DIR` patch is invisible
to that process — so the write landed on the real vault while the test believed the board
was a tmp dir.

It ships 7 nodes:

  * `test_the_guard_stands_in_the_seam_the_triage_sources_resolve_through` — the `_common`
    seam refuses, and the refusal names the function and the line to add
  * `test_a_stub_installed_on_the_resolving_module_is_called_unchanged` — a test's own
    stub wins and its return value arrives untouched
  * `test_the_only_way_through_the_guard_is_taking_the_transport` — the guard's one opt-out
    measurement, read at rest and under each of the three ways the suite takes a transport
  * `test_the_import_time_family_refuses_on_its_own_module` — `arch_review`,
    `deep_research` and `youtube_digest` bind the runner at import, so the guard has to
    stand on each of them and the advice it prints has to name THAT module
  * `test_no_loaded_module_still_holds_the_unpatched_runner` — no holder is left out
  * `test_a_child_pytest_run_with_no_stub_refuses_and_mints_no_session` — the whole
    guard, in a fresh pytest process, from a node the suite itself never collects:
    non-zero exit, the message on stdout, no session file, and a control in the same
    child showing that a session IS minted when a call is allowed
  * `test_the_probe_nodes_are_invisible_to_the_suite_and_run_when_named` — the pin that
    keeps that arrangement safe: the probes are uncollectable by a normal run and only
    run when a node asks for them by name

The last two are the only nodes here that can reach a real backend, and only in a
regression: a probe is collected when this file runs as a CHILD with
`-o python_functions=probe_*`, which the parent asks for explicitly. If the guard is
removed, that child creates one session and this file goes red on the message — the
incident costs one extra session and reports itself. If it were an ordinary test node,
every `pytest tests/test_model_runner_guard.py` on a tree without the guard would be an
incident.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import conftest  # noqa: E402  (the module under test: the guard lives in it)
import workers.sources._common as C  # noqa: E402  (the seam the deferred imports resolve through)
from workers.sources import arch_review, deep_research, youtube_digest  # noqa: E402

#: Every source that binds the runner into its OWN namespace at import time, so the name
#: they call is not the one on `_common`. Three, measured over `git grep
#: run_prompt_in_session -- workers/` on 2026-12-03: the `from workers.sources._common
#: import (...)` lines at `arch_review.py:112`, `deep_research.py:41` and
#: `youtube_digest.py:77`. (`bench_mine.py:96` imports other names from `_common` at
#: module level but not this one, so it is not a holder — the roster is what the source
#: carries, not what a file that imports `_common` might.) A test written against one of
#: these three patches its own module, and that is the family a `_common`-only guard
#: would miss — so this list is the assertion's subject, and
#: `test_no_loaded_module_still_holds_the_unpatched_runner` is what catches the fourth
#: one the moment it appears, whether or not anybody adds it here.
_IMPORT_TIME_BINDERS = (arch_review, deep_research, youtube_digest)

#: Session-id slugs (alnum, ≤12 chars, `app/sessions_io.py:292` keeps them verbatim) used
#: by the refusing probes and by the one control that is allowed to mint. The guard must
#: stop a call BEFORE `new_worker_session` runs, so "no file named `*_guardno4816_*`" is
#: the measurement of that, and `*_guardok4816_*` is what makes the absence a result
#: rather than a silence.
_REFUSED_SLUG = "guardno4816"
_CONTROL_SLUG = "guardok4816"


def _refusal_message(call) -> str:
    """Run a no-arg callable expected to fail with the guard's message, and return it."""
    with pytest.raises(pytest.fail.Exception) as excinfo:
        call()
    return str(excinfo.value)


def _session_files(root: Path, slug: str) -> list[str]:
    """Files under `root` that a turn with this producer slug would have written."""
    return sorted(p.name for p in Path(root).rglob(f"*_{slug}_*.json") if p.is_file())


# --- the guard on each seam -----------------------------------------------------------


def test_the_guard_stands_in_the_seam_the_triage_sources_resolve_through():
    """An unstubbed call on the seam `autotriage` et al. resolve through is a red test.

    `autotriage.py:1051`, `autocode.py:2895`, `board_steward.py:1794` and
    `owed_check.py:399` import the runner INSIDE the function body, so at call time they
    read `_common.run_prompt_in_session` — which is why every triage test on main patches
    `C`, and why the guard's first copy has to live there.

    The message is part of the deliverable, not decoration: the node that caused #4813
    had a `fake` defined three lines above the call, so what its author needed was to be
    told which function and which line, not that something was None.
    """
    real, _client = conftest.model_runner_originals()
    assert callable(real), "the guard captured no runner to refuse"
    assert C.run_prompt_in_session is not real, (
        "`_common.run_prompt_in_session` is the real function, so a test that forgets its "
        "stub would be minting a session and POSTing to the live backend right now")

    def call():
        return asyncio.run(C.run_prompt_in_session(
            "the prompt a forgotten stub would have sent",
            title="guard probe", source=_REFUSED_SLUG))

    msg = _refusal_message(call)
    assert conftest.MODEL_RUNNER_NAME in msg, f"the refusal does not name it: {msg[:300]}"
    assert "monkeypatch.setattr(" in msg, f"the refusal does not print the line to add: {msg[:300]}"
    assert "_common" in msg, f"the refusal does not name the module to patch: {msg[:300]}"
    assert "#4813" in msg or "4813" in msg, (
        f"the refusal does not say what this failure caused: {msg[:300]}")


def test_a_stub_installed_on_the_resolving_module_is_called_unchanged(monkeypatch, tmp_path):
    """A test that installs its own stub gets its fake called, untouched.

    The guard is installed by a conftest fixture, and conftest fixtures set up before the
    test's own `monkeypatch` moves — so the test's stub is what the call reads. This is
    the property that keeps 28,000 existing nodes (`tests/test_backlog_group_triage.py`,
    `tests/test_autotriage.py`, `tests/test_backlog_sweep.py:367`) working without one of
    them edited: the guard refuses the ABSENT stub, never a present one. The prompt and
    kwargs cross to the fake unchanged, because a guard that rewrote the call would be a
    second behaviour to test.
    """
    real, _client = conftest.model_runner_originals()
    seen: list = []

    async def fake(prompt, **kw):
        seen.append((prompt, kw))
        return {"ok": True, "text": "the fake ran", "source": "installed by this test"}

    assert C.run_prompt_in_session is not real, "the guard was not installed for this test"
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    assert C.run_prompt_in_session is fake

    out = asyncio.run(C.run_prompt_in_session(
        "the prompt as written", title="a real call's title", source="board_steward",
        session_id="20260101_000000_x_1"))
    assert out == {"ok": True, "text": "the fake ran", "source": "installed by this test"}, (
        f"the guard changed what the installed stub returns: {out!r}")
    assert seen == [("the prompt as written",
                     {"title": "a real call's title", "source": "board_steward",
                      "session_id": "20260101_000000_x_1"})], (
        f"the call did not reach the installed stub verbatim: {seen!r}")
    assert not _session_files(tmp_path, _REFUSED_SLUG), "nothing here should mint a session"


def test_the_only_way_through_the_guard_is_taking_the_transport(monkeypatch):
    """The door is one measurement, and this node measures it four ways.

    `conftest.async_transport_is_production()` is the guard's whole opt-out, so it fails in
    two opposite directions and both matter: too wide and a forgotten stub reaches the
    backend (the #4813 incident), too narrow and the suite's own sanctioned turns break —
    the first version of this guard compared only the client CLASS and that broke
    `tests/test_workers_sources.py::test_an_overrunning_turn_is_cancelled_in_the_backend`,
    which takes the transport by patching `__aenter__` instead. The three means below are
    every way the suite does it today; a fourth still has to move one of the three objects,
    which is what makes this a rule rather than a list of exemptions.

    Restoring matters as much as patching: the baseline is taken at conftest import, so a
    door left wedged open by this node would wave every later test through.
    """
    import httpx

    assert conftest.async_transport_is_production() is True, (
        "the door reads shut with nothing patched, so every sanctioned turn would be "
        "refused")

    class _Taken:  # the `worker_turn_post` means: the class itself is replaced
        pass

    monkeypatch.setattr(httpx, "AsyncClient", _Taken)
    assert conftest.async_transport_is_production() is False, (
        "a replaced client class still reads as production: the guard would refuse a turn "
        "that cannot reach a backend")

    monkeypatch.undo()
    monkeypatch.setattr(httpx.AsyncClient, "__init__", lambda self, *a, **k: None)
    assert conftest.async_transport_is_production() is False, (
        "a patched `__init__` (the `httpx.ASGITransport` crossing) still reads as production")

    monkeypatch.undo()
    monkeypatch.setattr(httpx.AsyncClient, "__aenter__", lambda self: None)
    assert conftest.async_transport_is_production() is False, (
        "a patched `__aenter__` (the two timeout tests) still reads as production")

    monkeypatch.undo()
    assert conftest.async_transport_is_production() is True, (
        "the door did not close again after the patches were lifted, so one test's "
        "sanctioned turn would have authorised every later one")


def test_the_import_time_family_refuses_on_its_own_module():
    """Patching only `_common` would leave these sources one call from a live turn.

    `_IMPORT_TIME_BINDERS` says which ones they are and how that was measured. Each binds
    `run_prompt_in_session` into its own namespace at import, so its module attribute is
    an independent binding: replacing the name on `_common` changes nothing for them —
    which is why their tests patch the source module and why the guard walks every holder
    rather than one. Each must refuse AND print its own module in the line to add: advice
    naming `_common` for a module-level holder would send a future author to install a
    stub the call never reads, which is worse than no advice at all.
    """
    real, _client = conftest.model_runner_originals()
    for mod in _IMPORT_TIME_BINDERS:
        assert getattr(mod, "run_prompt_in_session", None) is not None, (
            f"{mod.__name__} no longer binds the runner, so _IMPORT_TIME_BINDERS is a "
            "stale roster and the scan in conftest is the only thing still guarding it")
        assert getattr(mod, "run_prompt_in_session") is not real, (
            f"{mod.__name__} still holds the real runner: its tests would reach the "
            "backend through a module-level binding the guard never touched")

        def call(target=mod):
            return asyncio.run(target.run_prompt_in_session(
                "a turn no test asked for", source_slug=_REFUSED_SLUG))

        msg = _refusal_message(call)
        assert conftest.MODEL_RUNNER_NAME in msg, f"{mod.__name__}: {msg[:200]}"
        assert f"monkeypatch.setattr({mod.__name__}" in msg, (
            f"the {mod.__name__} refusal prints a module the call does not resolve "
            f"through, so the stub it advises would not be read: {msg[:400]}")


def test_no_loaded_module_still_holds_the_unpatched_runner():
    """No module in this process can still make the call — the scan's own completeness.

    The four named above are a hand-maintained roster and rosters go stale the way the
    #4813 node did: someone adds a fifth `from _common import (run_prompt_in_session,)`
    and the guard's list is the thing that didn't change. This node asks the process
    instead, by object identity, so it goes red on the new holder whether or not anybody
    remembered to write it down here. It runs while the guard is installed, which is what
    makes an unpatched holder an actual finding rather than a race.
    """
    real, _client = conftest.model_runner_originals()
    holders = sorted(name for name, mod in list(sys.modules.items())
                     if getattr(mod, conftest.MODEL_RUNNER_NAME, None) is real)
    assert holders == [], (
        f"{holders} still bind the unpatched runner while the guard is installed, so a "
        "test reaching them bypasses it entirely — conftest's _model_runner_binders did "
        "not see this holder (it scans sys.modules by identity, cached against its size)")


# --- the whole guard, in a fresh pytest process ---------------------------------------


def _child(command: list[str], extra_env: dict | None = None):
    """Run pytest in a child process against a scratch data root, from this repo.

    `LLOYD_DATA` is set explicitly even though the child's own conftest forces one: this
    node has to know WHERE the child would have written its session file, and a scratch
    root created by the child's conftest is a `mkdtemp` nobody can predict. `HOME` and
    the git config point at a tmp account for the same reason as
    `tests/test_session_platform_checks.py::_child_env` — a child that inherits Alan's
    account could file a real bug report through its own failure path.
    """
    env = dict(os.environ)
    env["LLOYD_DATA"] = str(Path(extra_env["LLOYD_DATA"]))
    env["HOME"] = env["LLOYD_ACCOUNT_HOME"] = str(Path(extra_env["HOME"]))
    env["GIT_CONFIG_GLOBAL"] = str(Path(extra_env["HOME"]) / "gitconfig")
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    Path(env["GIT_CONFIG_GLOBAL"]).write_text("[user]\n\tname = test\n\temail = t@t\n")
    return subprocess.run(command, cwd=str(REPO), env=env, capture_output=True, text=True,
                          timeout=300)


def test_a_child_pytest_run_with_no_stub_refuses_and_mints_no_session(tmp_path):
    """In a real pytest process, an unstubbed test fails here instead of writing state.

    The in-process nodes above run inside a session that already has the guard installed
    by an earlier fixture; the failure #4816 is about is a FRESH run whose only protection
    is conftest, so this one asks for the two `probe_*` nodes in this file (see
    `test_the_probe_nodes_are_invisible_to_the_suite_and_run_when_named`) and grades the
    child on four things:

      * it exits non-zero, and stdout carries the refusal naming the function and the
        `monkeypatch.setattr(` line — so the suite reports it rather than running it
      * the run reports `1 failed, 1 passed`, so neither probe vanished: the passing one is
        the CONTROL, and it passes only if it minted its own session file AND found no file
        for the refused probe in that same directory (`probe_an_allowed_model_turn_mints_
        its_session`). That is why the mint is checked in the child rather than here: the
        suite isolates `app.sessions_io.SESSIONS_DIR` to its own records directory, which
        this node cannot predict and the child can.
      * `CONTROL_MINTED=<file>` is printed, so the mint is on the record and not inferred
        from a green node
      * no file named for the refused probe exists under the LIVE sessions dir
        (`~/lloyd-data/sessions`), the place the #4813 session actually landed

    Together those say the guard fires before `new_worker_session`, which is where the
    #4813 transcript started: an allowed call in the same process writes a session file and
    a refused one writes none.
    """
    data_root = tmp_path / "child-data"
    home = tmp_path / "child-home"
    for d in (data_root / "sessions", home):
        d.mkdir(parents=True)

    proc = _child([sys.executable, "-m", "pytest", __file__,
                   "-o", "python_functions=probe_*", "-q", "-p", "no:cacheprovider",
                   "--no-header", "-rf", "-s"],
                  {"LLOYD_DATA": str(data_root), "HOME": str(home)})
    out = proc.stdout + proc.stderr

    assert proc.returncode != 0, (
        "a child test that installs no stub EXITED GREEN — the model runner it called is "
        f"not refusing anything. Child output:\n{out[-2500:]}")
    assert conftest.MODEL_RUNNER_NAME in out, (
        f"the child failed for some reason other than the guard. Child output:\n{out[-2500:]}")
    assert "monkeypatch.setattr(" in out, (
        f"the child's refusal did not print the line to add. Child output:\n{out[-2500:]}")
    assert "1 failed" in out and "1 passed" in out, (
        "expected exactly one refusing probe and one passing control probe — the control "
        "asserting the mint and the refused probe's absence in the same directory. "
        f"Child output:\n{out[-2500:]}")
    minted = [ln for ln in out.splitlines() if ln.startswith("CONTROL_MINTED=")]
    assert minted, (
        "the control probe printed no minted session name, so the mint is unproven. "
        f"Child output:\n{out[-1500:]}")
    assert _REFUSED_SLUG not in minted[0], (
        f"the control's mint line names the refused probe: {minted[0]}")
    live_root = conftest._live_data_root()
    assert live_root is not None, (
        "this process could not resolve the live data root, so the no-session-file claim "
        "below would be a claim about nothing")
    live = live_root / "sessions"
    assert live.is_dir() and not _session_files(live, _REFUSED_SLUG), (
        f"a session named for the refused probe appeared under the live {live}: the child "
        "reached the running backend, which is the incident this guard exists to prevent")


def test_the_probe_nodes_are_invisible_to_the_suite_and_run_when_named(tmp_path):
    """The probes must be uncollectable by a normal run, and runnable only when asked.

    The refusing probe cannot be an ordinary node: a node that calls the runner unstubbed
    is an incident on any tree where the guard is missing, and `pytest
    tests/test_model_runner_guard.py` is a thing people run. It is named `probe_*`
    instead, which the default `python_functions = test*` never collects, and the child
    gets it by overriding that setting for one run. Both halves are pinned here, because
    the safety of the node above depends on the first half staying true: rename the probe
    to `test_*` and every suite run on a guardless tree files an item.
    """
    refused_probe = "probe_an_unstubbed_model_turn_is_refused"
    env = {"LLOYD_DATA": str(tmp_path / "collect-data"), "HOME": str(tmp_path / "collect-home")}
    (tmp_path / "collect-data").mkdir(parents=True)
    (tmp_path / "collect-home").mkdir()

    normal = _child([sys.executable, "-m", "pytest", __file__, "--collect-only", "-q",
                     "-p", "no:cacheprovider", "--no-header"], env)
    assert normal.returncode == 0, (
        f"collection of this file failed:\n{(normal.stdout + normal.stderr)[-2000:]}")
    assert refused_probe not in normal.stdout, (
        "the refusing probe is collected by a normal run, so a tree without the guard "
        "would make a real model turn every time this file is collected")

    named = _child([sys.executable, "-m", "pytest", __file__, "--collect-only", "-q",
                    "-o", "python_functions=probe_*", "-p", "no:cacheprovider",
                    "--no-header"], env)
    assert named.returncode == 0, (
        f"collection with the probe pattern failed:\n{(named.stdout + named.stderr)[-2000:]}")
    assert refused_probe in named.stdout, (
        "the refusing probe is not runnable even when named, so the node that grades the "
        "guard in a fresh process has nothing to run")


# --- probes: never collected by a suite run (see the last node) -----------------------


def probe_an_unstubbed_model_turn_is_refused() -> None:
    """The node the child runs: call the runner with no stub and no transport patch.

    Deliberately no assertion and no `pytest.raises` — the guard's own `pytest.fail` is
    what must end this node, so the child's exit status and its printed message are the
    evidence the parent grades. A session id is NOT passed: the #4813 node did not pass
    one either, so the runner would mint one here, which is why the parent looks for a
    file named `_guardno4816_`.
    """
    asyncio.run(C.run_prompt_in_session(
        "the group prompt a forgotten stub would have sent",
        title="probe group triage", source=_REFUSED_SLUG))


def probe_an_allowed_model_turn_mints_its_session(worker_turn_post) -> None:
    """The control in the same child: an ALLOWED turn does mint, and does not need a backend.

    Identical call except for the sanctioned opt-out (`worker_turn_post` takes the
    transport, so the real runner runs against a faked `httpx.AsyncClient` and the backend
    is never contacted). Without it, "no session file for the refused probe" would also be
    true of a probe that crashed before minting, and the parent would be grading nothing.

    It reports the directory the mint ACTUALLY writes: `app.sessions_io.SESSIONS_DIR`, not
    `app.paths.SESSIONS_DIR`, because the suite isolates the former to its own records
    directory (`tests/conftest.py`), so the two are different paths in a test process and
    only the first is where a session file can appear. The parent reads that line and looks
    in the same place for the refused probe's file — which is the point of the control: it
    proves the directory the parent searched is a directory a real mint lands in.
    """
    captured = worker_turn_post  # the bodies `httpx.AsyncClient` was made to collect
    import app.sessions_io as SI
    mint_dir = Path(SI.SESSIONS_DIR)
    print(f"\nCONTROL_MINT_DIR={mint_dir}")
    asyncio.run(C.run_prompt_in_session(
        "the group prompt an allowed turn sends",
        title="probe group triage", source=_CONTROL_SLUG))
    assert captured, "the allowed turn posted nothing"
    minted = _session_files(mint_dir, _CONTROL_SLUG)
    assert minted, f"the allowed turn posted but minted no session under {mint_dir}"
    refused = _session_files(mint_dir, _REFUSED_SLUG)
    assert not refused, (
        f"the refused probe minted a session in the very directory this control just "
        f"minted into ({refused}): the guard fires too late — after `new_worker_session` "
        "rather than before it")
    print(f"CONTROL_MINTED={minted[0]}")
