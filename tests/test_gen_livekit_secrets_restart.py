"""The restart instruction `scripts/gen-livekit-secrets.sh` prints must work as pasted.

It used to say bare `supervisorctl restart …`. There is no `supervisorctl` on
PATH here (bash exits 127 on it) and, without `-c`, no way for one to find this
stack's socket (it dials its default `localhost:9001`, is refused, and exits 4),
so the operator who just rotated the LiveKit secrets was handed a command that
reached nothing and left services on the old values (#1042). CLAUDE.md's Service
Management section is the source for the full form.

What the instruction is — pasted verbatim from a foreign cwd, it must reach this
stack's supervisor — and what it is not — whether every supervised program
happens to be running right now — are different claims, and `REACHED_THE_DAEMON`
below is where the two are separated (#5210).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "gen-livekit-secrets.sh"
CONF = "agent-services/supervisor/supervisord.conf"
SOCK = Path("/tmp/agent-supervisor.sock")
PROGRAMS = ("lloyd-mc:lloyd-backend", "lloyd-agent-worker", "agent-livekit-server")

#: The commit before #1042; every line that is not a supervisorctl instruction
#: must still read as it did there.
BASE = "2a53554f"

#: The `supervisorctl status` exit codes that prove the pasted command found the
#: binary, read the conf named by `-c`, and talked to THIS stack's daemon. All
#: measured against it on 2026-12-14:
#:
#:   0  every program it reported is in a running state
#:   3  it reached the daemon and at least one program it reported is in a
#:      STOPPED state. That is supervisor's
#:      `LSBStatusExitStatuses.NOT_RUNNING` (3, `LSBStatusExitStatuses.UNKNOWN`
#:      being 4), which `do_status` sets per reported program: a stopped or
#:      crashed service is a row of status output, not a defect in the
#:      instruction. #5210's red was exactly this — `agent-livekit-server`
#:      reported `FATAL Exited too quickly` (rc 3) while the printed command was
#:      well-formed, so asserting 0 here was asserting the health of programs
#:      this script does not control.
#:
#: Every code an instruction that cannot reach the stack produces sits outside
#: this set, which is what `test_the_accepted_codes_reject_a_broken_instruction`
#: pins: 127 for bare `supervisorctl` (not on PATH here), 4 with no `-c` (it
#: dials the default `localhost:9001` and is refused), 2 when the `-c` path does
#: not resolve from the cwd the command was pasted into.
REACHED_THE_DAEMON = (0, 3)


def _lines() -> list[str]:
    return SCRIPT.read_text().splitlines()


def _final_echo_command() -> str:
    echoes = [l for l in _lines() if l.startswith("echo ") and "supervisorctl" in l]
    assert echoes, "the script no longer prints a restart command"
    m = re.fullmatch(r'echo "\s*(.*)"', echoes[-1])
    assert m
    return m.group(1)


def _status_command() -> str:
    """The printed instruction with `restart` swapped for `status`.

    Same binary, same `-c` conf, same program names — and the one supervisor
    verb that changes nothing, so a test can run the instruction as pasted.
    """
    cmd = _final_echo_command()
    assert " restart " in cmd
    return cmd.replace(" restart ", " status ", 1)


def _run_from_foreign_cwd(cmd: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", cmd], cwd=cwd,
                          capture_output=True, text=True, timeout=30)


def test_every_supervisorctl_instruction_names_the_stack_conf():
    hits = [l for l in _lines() if "supervisorctl" in l]
    assert len(hits) == 2
    for line in hits:
        assert re.search(r"supervisorctl -c \S*" + re.escape(CONF) + r"\b", line), line
    assert not re.search(r"(?<![/\w])supervisorctl restart", SCRIPT.read_text())


@pytest.mark.skipif(not SOCK.exists(), reason=f"{SOCK} absent: no supervisord here")
def test_the_printed_command_runs_verbatim_from_another_cwd(tmp_path):
    """Pasted from a directory that is not the repo root, the instruction must
    reach this stack's daemon and report on the programs it names.

    It is accepted on REACHED_THE_DAEMON's codes, so a program the operator
    stopped or one that crashed cannot turn a well-formed instruction red — but
    a conf that only resolves from the repo root, a missing `-c`, or a bare
    `supervisorctl` can, because none of them is an accepted code.
    """
    proc = _run_from_foreign_cwd(_status_command(), tmp_path)
    assert proc.returncode in REACHED_THE_DAEMON, (
        f"rc={proc.returncode}, want one of {REACHED_THE_DAEMON}: "
        f"{proc.stdout}{proc.stderr}"
    )
    for program in PROGRAMS:
        assert program in proc.stdout


@pytest.mark.parametrize("arm", ["bare", "no_conf", "relative_conf"])
def test_the_accepted_codes_reject_a_broken_instruction(arm, tmp_path):
    """Each way the instruction has been broken is still refused, from a foreign cwd.

    This is what keeps widening the verbatim node from `returncode == 0` to
    REACHED_THE_DAEMON honest: the two nodes interlock. This file's verbatim
    node shows this same bash-and-supervisorctl harness produces an accepted
    code for the command as printed, so an arm here going red on rc alone means
    the defect, not the harness — and were the accepted set grown past 0 and 3,
    these arms would go red.

    Needs no supervisord: each arm fails before the socket is ever reached.
    """
    status = _status_command()
    binary = status.split(" ", 1)[0]
    conf = status.split(" -c ", 1)[1].split(" ", 1)[0]
    assert conf.endswith(CONF), f"-c names {conf!r}, not the stack conf"

    if arm == "bare":
        broken = "supervisorctl" + status[len(binary):]
        why = "no absolute binary: supervisorctl is not on PATH here"
    elif arm == "no_conf":
        broken = status.replace(f" -c {conf}", "", 1)
        why = "no -c: it dials the default localhost:9001, not this stack"
    else:
        broken = status.replace(conf, CONF, 1)
        why = "the -c path resolves only from the repo root, not from any cwd"

    assert broken != status, f"the {arm} arm no longer alters the printed command"
    proc = _run_from_foreign_cwd(broken, tmp_path)
    assert proc.returncode not in REACHED_THE_DAEMON, (
        f"{arm} ({why}) was accepted with rc={proc.returncode}: "
        f"{proc.stdout}{proc.stderr}"
    )


def test_only_the_instruction_strings_changed():
    try:
        before = subprocess.run(["git", "show", f"{BASE}:scripts/gen-livekit-secrets.sh"],
                                cwd=ROOT, capture_output=True, text=True, check=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        pytest.skip(f"{BASE} not reachable from this checkout")
    keep = lambda text: [l for l in text.splitlines() if "supervisorctl" not in l]  # noqa: E731
    assert keep(SCRIPT.read_text()) == keep(before)


def test_print_mode_writes_nothing_and_prints_two_lines(tmp_path):
    copy = tmp_path / "scripts" / "gen-livekit-secrets.sh"
    copy.parent.mkdir()
    copy.write_text(SCRIPT.read_text())
    proc = subprocess.run(["bash", str(copy), "--print"], cwd=tmp_path,
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ})
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.splitlines()
    assert len(out) == 2
    assert out[0].startswith("LIVEKIT_API_KEY=") and out[1].startswith("LIVEKIT_API_SECRET=")
    assert not (tmp_path / ".env").exists()
