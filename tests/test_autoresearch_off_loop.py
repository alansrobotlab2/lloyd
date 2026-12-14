"""`run_round._off_loop`: a round's blocking promotion/rollback leaves the backend's
event loop free, and a cancellation still waits for the call it started.

2026-11-12: `restore_for_decline` -> `vault_round.land` -> the vault-guards pytest
probe ran inline on the backend's loop, and /health stopped answering for the
length of that suite.

The last node also reads `_off_loop`'s own docstring, because that prose is the only
place the length of such a freeze is stated to a human reader, and a stale figure
there is an instruction to plan against a bound the code no longer has.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time

from scripts.automod import vault_guards
from scripts.autoresearch import run_round


async def test_the_loop_keeps_running_while_the_call_blocks():
    release = threading.Event()
    ticks = 0

    def blocking(x, *, y):
        release.wait(5)
        return x + y

    async def ticker():
        nonlocal ticks
        while not release.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    t = asyncio.create_task(ticker())
    call = asyncio.create_task(run_round._off_loop(blocking, 1, y=2))
    await asyncio.sleep(0.2)
    seen = ticks
    release.set()
    assert await call == 3
    await t
    assert seen >= 5, f"the event loop ticked {seen} times while the call blocked"


async def test_a_cancellation_waits_for_the_started_call_to_finish():
    finished = threading.Event()

    def slow():
        time.sleep(0.3)
        finished.set()
        return "landed"

    try:
        await asyncio.wait_for(run_round._off_loop(slow), timeout=0.05)
    except (asyncio.TimeoutError, TimeoutError):
        pass
    else:
        raise AssertionError("wait_for should have timed out")
    assert finished.is_set(), (
        "the timeout was delivered before the promotion/rollback it interrupted had "
        "finished; the pool would free the slot while it still runs")


async def test_an_exception_in_the_call_reaches_the_caller():
    def boom():
        raise ValueError("refused")

    try:
        await run_round._off_loop(boom)
    except ValueError as exc:
        assert str(exc) == "refused"
    else:
        raise AssertionError("the exception was swallowed")


def test_the_docstring_s_bound_is_the_live_probe_ceiling():
    """Every seconds figure in `_off_loop`'s docstring is a claim about one live constant.

    2026-12-14 (#5214): that prose stated `(900 s)` beside the very name of the
    constant, while `vault_guards.PROBE_BUDGET_CEILING_S` had been 1200.0 s since
    #5121's raise (commit `135e49652`). The figure was hand-copied and compared by
    nothing — `git log -S'900 s'` on the file returns only its introducing commit
    `6531d1a3a`, so it had never been re-pointed — and a reader who planned against it
    understated a frozen backend by 300 s.

    The bound here is READ from `vault_guards.PROBE_BUDGET_CEILING_S`, never written
    here, so raising the ceiling again is not an edit to this file. What it does catch:
    a figure that disagrees with the live constant, which is the one way this prose can
    be wrong. Writing `900` back into that docstring turns this node red with no other
    change, and the bare-`900` assert catches a restatement that drops the unit too.
    """
    doc = run_round._off_loop.__doc__ or ""
    assert "vault_guards.PROBE_BUDGET_CEILING_S" in doc, (
        "the prose has to point at the constant that bounds the probe, not at a copied "
        "number: that pointer is the only thing this node can recompute the bound from")
    live = float(vault_guards.PROBE_BUDGET_CEILING_S)
    stated = [float(t) for t in re.findall(r"(\d+(?:\.\d+)?)\s*(?:s\b|seconds\b)", doc)]
    assert all(v == live for v in stated), (
        f"the docstring states {stated} s for the guard-probe bound while the live "
        f"vault_guards.PROBE_BUDGET_CEILING_S is {live}; state the figure from the "
        "constant, or leave the number out and name the constant alone")
    assert "900" not in doc, (
        "900 s is the pre-#5121 ceiling — the stale quote this node exists for (#5214), "
        "and the figure of no constant the guard probe is bounded by")
