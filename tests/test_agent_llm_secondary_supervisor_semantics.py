"""agent-llm-secondary's supervisor conf must not call a vLLM boot RUNNING (#5227).

`startsecs` is the only readiness supervisord knows: a process still alive when the
threshold elapses is RUNNING, and every death after that is an *unexpected exit* —
which `autorestart=true` respawns with a fresh `startretries` budget, so the program
cannot reach FATAL and each sampled `supervisorctl status` between the spawn and the
death says RUNNING. The same shape reported djev RUNNING for 57 minutes of a crash
loop on 2026-09-21 (#1359, `tests/test_agent_djev_supervisor_semantics.py`).

This program carried that shape through its 2026-12-08 runtime move: `environment=`
went from llama.cpp (`MODEL="qwen36"`, GPU 2, no venv) to a vLLM serve of a 35B MoE
checkpoint (`MODEL="qwen4"`, GPU 4, `VLLM_VENV=.venvs/vllm-qwen4-moe-1208`, exec'd at
`agent-services/bin/start-secondary.sh:289-354`), and the threshold stayed at the 5 s
that fits a shell spawning a llama.cpp server. Four boots measured 2026-12-08 →
2026-12-14 clear it every time and reach a serving route 45-70 s later, so the value
below is pinned to that measurement and the conf has to state it beside the number.

It is the worst program on this box to leave a short threshold on: `config.yaml` runs
`secondary_enabled: false` with `secondary_standby: true`, so `_sync_llm_slots` boots
this engine on every backend start, `app/llm_slots.py`'s rule is that a standby engine
is watched like any other, and no turn is ever routed to it to make a stall obvious.
"""

from __future__ import annotations

import configparser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONF = ROOT / "agent-services" / "supervisor" / "conf.d" / "agent-llm-secondary.conf"

#: Worst of four boots, measured 2026-12-08 → 2026-12-14: supervisord's own spawn
#: stamp ("entered RUNNING state, process has stayed up for > than 5 seconds
#: (startsecs)", `~/lloyd-data/logs/services/supervisord.log`) against the vLLM API
#: server's first route-table line ("Available routes are",
#: `~/lloyd-data/logs/services/agent-llm-secondary.log`). The four deltas are
#: 45, 66, 70 and 48 s. Reproduce:
#:   grep -n "agent-llm-secondary" ~/lloyd-data/logs/services/supervisord.log
#:   grep -n "Available routes are" ~/lloyd-data/logs/services/agent-llm-secondary.log
MEASURED_BOOT_TO_FIRST_ROUTE_S = 70


def _program() -> configparser.SectionProxy:
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    cp.read(CONF)
    return cp["program:agent-llm-secondary"]


def test_the_program_still_boots_a_vllm_engine():
    """The threshold is priced against a vLLM boot, so the test that grades it has
    to fail the day the occupant changes — a llama.cpp engine back on this slot
    would make 180 s an unmeasured number again, not a measured one."""
    assert "VLLM_VENV" in _program()["environment"], (
        "agent-llm-secondary no longer serves from a vLLM venv; re-measure this "
        "program's boot-to-first-route before trusting MEASURED_BOOT_TO_FIRST_ROUTE_S")


def test_startsecs_is_above_the_measured_boot_to_a_serving_route():
    assert int(_program()["startsecs"]) > MEASURED_BOOT_TO_FIRST_ROUTE_S, (
        f"startsecs is {_program()['startsecs']} s but the engine takes up to "
        f"{MEASURED_BOOT_TO_FIRST_ROUTE_S} s to answer with a route table, so "
        "supervisord marks a still-loading engine RUNNING and a mid-load death is "
        "retried by autorestart instead of parking in FATAL (#5227)")


def test_startsecs_clears_the_measured_boot_by_more_than_double():
    """Margin, not just coverage: the four boots span 45-70 s on warm caches, and a
    venv rebuild empties the torch.compile / FlashInfer JIT cache that the boot
    otherwise reuses."""
    assert int(_program()["startsecs"]) >= 2 * MEASURED_BOOT_TO_FIRST_ROUTE_S


def test_startretries_stays_a_finite_budget_so_a_boot_failure_can_reach_fatal():
    """With a threshold above the boot, a start that dies inside it is a *failed
    start*, and a finite `startretries` is what turns three of those into FATAL
    rather than a loop that never stops respawning."""
    assert 1 <= int(_program()["startretries"]) <= 5


def test_the_conf_header_states_the_measurement_and_the_autorestart_consequence():
    text = CONF.read_text(encoding="utf-8")
    # Split on the assignment itself, not the word: the header is allowed to say
    # "startsecs" in prose, and what has to be above the number is the measurement.
    head = text.split("\nstartsecs=", 1)[0]
    assert "45" in head and "70" in head, (
        "the comment above the threshold no longer carries the measured boot "
        "(45-70 s over four boots), so the next reader cannot tell whether the "
        "number is measured or invented")
    assert "2026-12-14" in head, "the measurement above startsecs is undated"
    assert "Available routes are" in head, (
        "the header must say what was measured against what: supervisord's spawn "
        "stamp against the API server's first 'Available routes are' line")
    assert "unexpected exit" in head and "FATAL" in head, (
        "the header must state the consequence: a death after the threshold is an "
        "unexpected exit that autorestart retries without ever reaching FATAL")
    assert "#5227" in head
