"""`_FALLBACK_GROUPS` must agree with the tracked supervisord conf.d (#1940).

`app.supervisor_client.qualify()` asks supervisord which group a program is in;
when the socket is unreachable it falls back to a hand-maintained copy. A bare
name for a grouped program is `Fault 10 BAD_NAME` (HTTP 500 on
`POST /api/services/action` before 2026-09-06), so a regrouping in conf.d that
the copy does not follow breaks every service action exactly when supervisord
is hardest to reach. The comment above the dict cites this file as the guard;
until #1940 the file did not exist.

The expected mapping is read from conf.d, never restated here.
"""

from __future__ import annotations

import configparser
import re
from pathlib import Path

from app import supervisor_client

ROOT = Path(__file__).resolve().parent.parent
CONF_D = ROOT / "agent-services" / "supervisor" / "conf.d"
CLIENT_SRC = ROOT / "app" / "supervisor_client.py"


def _conf_groups() -> tuple[dict[str, str], set[str]]:
    """({program: group} for every `[group:*]`, every `[program:*]` name)."""
    grouped: dict[str, str] = {}
    programs: set[str] = set()
    for conf in sorted(CONF_D.glob("*.conf")):
        cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
        cp.read(conf)
        for section in cp.sections():
            kind, _, name = section.partition(":")
            if kind == "program":
                programs.add(name)
            elif kind == "group":
                for prog in cp[section].get("programs", "").split(","):
                    if prog.strip():
                        grouped[prog.strip()] = name
    return grouped, programs


def test_conf_d_declares_at_least_one_group():
    """A parse that found nothing would make every assertion below vacuous."""
    grouped, programs = _conf_groups()
    assert grouped, f"no [group:*] section parsed under {CONF_D}"
    assert programs, f"no [program:*] section parsed under {CONF_D}"


def test_every_fallback_entry_names_the_group_conf_d_declares():
    grouped, _ = _conf_groups()
    wrong = {
        prog: (group, grouped.get(prog))
        for prog, group in supervisor_client._FALLBACK_GROUPS.items()
        if grouped.get(prog) != group
    }
    assert not wrong, f"_FALLBACK_GROUPS disagrees with conf.d (fallback, conf.d): {wrong}"


def test_every_grouped_program_is_in_the_fallback():
    grouped, _ = _conf_groups()
    missing = {
        prog: group
        for prog, group in grouped.items()
        if supervisor_client._FALLBACK_GROUPS.get(prog) != group
    }
    assert not missing, f"conf.d groups these programs but _FALLBACK_GROUPS does not: {missing}"


def test_the_fallback_qualifies_names_when_supervisord_is_unreachable(monkeypatch):
    def unreachable():
        raise supervisor_client.SupervisordUnreachable("no socket")

    monkeypatch.setattr(supervisor_client, "_supervisor_proxy", unreachable)
    grouped, programs = _conf_groups()
    for prog, group in grouped.items():
        assert supervisor_client.qualify(prog) == f"{group}:{prog}"
    ungrouped = sorted(programs - set(grouped))
    assert ungrouped
    assert supervisor_client.qualify(ungrouped[0]) == ungrouped[0]


def test_the_test_file_the_fallback_comment_cites_exists():
    src = CLIENT_SRC.read_text()
    head = src[: src.index("_FALLBACK_GROUPS = {")]
    comment = head[head.rindex("\n\n"):]
    cited = re.findall(r"`(tests/[\w/.-]+\.py)`", comment)
    assert cited, "the _FALLBACK_GROUPS comment no longer cites its guard"
    for rel in cited:
        assert (ROOT / rel).is_file(), f"{rel} is cited by app/supervisor_client.py but is not on disk"


# --------------------------------------------------------------- start deadline --
#
# `restart_process` polled for RUNNING against a hard-coded `start_timeout=90.0` that
# no caller overrode, so any program whose conf declares a longer boot — today
# `agent-llm-primary` at 900 s and, since #5227, `agent-llm-secondary` at 180 s — was
# reported as a FAILED restart by Mission Control and by the promotion path while it
# was booting happily. The deadline has to come from the program's own conf, the same
# file supervisord reads, rather than from a second number in here that nothing keeps
# in step.


class _FakeClock:
    """The poll loop's clock, advanced by its own sleeps, so a 460 s deadline can be
    walked to expiry in a test without a test that waits 460 s."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _stub_supervisord(monkeypatch, tmp_path, *, startsecs: int):
    """Isolate `restart_process` from the live supervisord and the real conf.d.

    `_supervisor_proxy` raises, which is also the proof no test here touches the
    production socket; `_CONF_D` points at one synthetic conf so the deadline under
    test is a number this file wrote.
    """
    conf_d = tmp_path / "conf.d"
    conf_d.mkdir()
    (conf_d / "agent-llm-secondary.conf").write_text(
        f"[program:agent-llm-secondary]\nstartsecs={startsecs}\nstartretries=3\n",
        encoding="utf-8")
    monkeypatch.setattr(supervisor_client, "_supervisor_proxy",
                        _raise_unreachable)
    monkeypatch.setattr(supervisor_client, "_CONF_D", conf_d)
    clock = _FakeClock()
    monkeypatch.setattr(supervisor_client, "time", clock)
    monkeypatch.setattr(supervisor_client, "stop_process",
                        lambda name, wait=False: (True, "stopped"))
    monkeypatch.setattr(supervisor_client, "start_process",
                        lambda name, wait=False: (True, "started"))
    # Never leaves STOPPED: the start leg must run to its deadline and report the
    # timeout, which is the only message that carries the deadline as a number.
    monkeypatch.setattr(supervisor_client, "process_info",
                        lambda name: {"statename": "STOPPED", "pid": 0})
    return clock


def _deadline_in(msg: str) -> float:
    """The seconds `restart_process` says it waited, parsed out of the timeout string —
    the number is the whole claim, and matching its spelling would break on `30s` vs
    `30.0s` for no reason."""
    m = re.search(r"did not reach RUNNING within ([0-9.]+)s", msg)
    assert m, msg
    return float(m.group(1))


def _raise_unreachable():
    raise supervisor_client.SupervisordUnreachable("no socket in this test")


def test_the_start_deadline_comes_from_the_program_conf_not_from_90s(tmp_path, monkeypatch):
    """A conf that declares a 400 s boot is not called a failed restart at 90 s."""
    clock = _stub_supervisord(monkeypatch, tmp_path, startsecs=400)
    ok, msg = supervisor_client.restart_process("agent-llm-secondary", poll_interval=1.0)
    assert ok is False
    assert "did not reach RUNNING" in msg, msg
    assert _deadline_in(msg) == 400 + supervisor_client.STARTSECS_MARGIN_S, (
        f"the reported deadline is not the conf's 400 s plus the margin: {msg}")
    assert clock.now >= 400, f"the poll gave up after {clock.now}s of a 400 s boot"


def test_the_default_start_timeout_constant_is_no_longer_the_deadline_for_a_tiered_boot(
        tmp_path, monkeypatch):
    """The shipped 90 s default must stay a FLOOR, not become the answer again: with a
    conf under it the shorter wait is right, and with one over it the conf wins."""
    low = _stub_supervisord(monkeypatch, tmp_path, startsecs=5)
    ok, msg = supervisor_client.restart_process("agent-llm-secondary", poll_interval=1.0)
    assert ok is False
    assert _deadline_in(msg) == supervisor_client.DEFAULT_START_TIMEOUT_S, msg
    assert low.now >= supervisor_client.DEFAULT_START_TIMEOUT_S
    assert low.now < 400, "a 5 s program should not inherit an engine-sized wait"


def test_an_explicit_start_timeout_still_wins(tmp_path, monkeypatch):
    """The derivation is a default, not an override: a caller that names its own
    deadline keeps it, so nothing that passes one today changes behaviour."""
    clock = _stub_supervisord(monkeypatch, tmp_path, startsecs=400)
    ok, msg = supervisor_client.restart_process("agent-llm-secondary",
                                                start_timeout=30, poll_interval=1.0)
    assert ok is False
    assert _deadline_in(msg) == 30.0, msg
    assert clock.now < 100, f"the explicit 30 s was ignored: {clock.now}s elapsed"


def test_the_shipped_secondary_conf_declares_a_boot_the_callers_would_have_failed():
    """The defect in one assertion, read off the tree rather than a fixture: the
    program's own threshold is above the old hard-coded default, so before this
    change every Mission Control restart of it reported failure at 90 s."""
    declared = supervisor_client.conf_startsecs("agent-llm-secondary")
    assert declared is not None, "no startsecs readable for agent-llm-secondary"
    assert declared > supervisor_client.DEFAULT_START_TIMEOUT_S, (
        f"conf declares {declared}s against a "
        f"{supervisor_client.DEFAULT_START_TIMEOUT_S}s default — the assertion below "
        "is only meaningful while the conf is over the old hard-coded number")
    assert supervisor_client.start_deadline("agent-llm-secondary") >= declared + 1, (
        "start_deadline did not add a margin over the conf's own threshold")


def test_neither_shipped_caller_passes_a_start_timeout():
    """Both callers reaching `restart_process` must take the derived deadline.

    A caller that hardcoded a number here would put the bug back exactly where it
    was, and no other test in this file would notice — the route returns the
    supervisor's message verbatim, so a 90 s literal reads as a correct 500.
    """
    for rel in ("app/routers/services.py", "scripts/automod/promote.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "restart_process(" in src, f"{rel} no longer calls restart_process"
        assert "start_timeout=" not in src, (
            f"{rel} passes its own start_timeout again, which is what made a "
            "program with a long conf read as a failed restart (#5227)")
