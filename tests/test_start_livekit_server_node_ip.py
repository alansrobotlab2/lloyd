"""`start-livekit-server.sh` must survive booting before tailscaled is up.

On the 2026-12-14 reboot supervisord started LiveKit at 09:07, before tailscaled
was serving. The launcher's wait-for-tailscale loop (bdbcf112e, written for the
2026-12-09 reboot) never waited: under `set -euo pipefail` the failing
`tailscale ip -4` failed the whole `LIVEKIT_NODE_IP="$(…)"` assignment, `set -e`
exited 1 before the first `sleep`, and nothing reached the log. supervisord spent
its three retries in about 15 ms per try and left the service FATAL until a human
started it, almost seven hours later. The `ip route get` fallback had the same flaw.

Each case runs the real launcher with stubs on PATH for `tailscale`, `ip` and
`sleep`, and a stub `LIVEKIT_BIN`. The live `.env` and the live runtime config are
never read or written: `LIVEKIT_ENV_FILE` and `LIVEKIT_RUNTIME` point into tmp_path.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "agent-services" / "bin" / "start-livekit-server.sh"
TAILNET_IP = "100.64.0.7"
LAN_IP = "192.168.77.9"

pytestmark = pytest.mark.skipif(
    shutil.which("envsubst") is None, reason="the launcher renders its config with envsubst"
)


def _stub(bindir: Path, name: str, body: str) -> None:
    path = bindir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def _run(
    tmp_path: Path,
    *,
    tailscale_fails: int | None,
    ip_route: str | None,
    wait_s: int,
) -> tuple[subprocess.CompletedProcess, Path, Path]:
    """Run the launcher.

    `tailscale_fails`: `tailscale ip -4` fails this many times, then prints
    TAILNET_IP; None means it never succeeds. `ip_route`: what `ip route get`
    prints, or None to fail.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "tailscale.calls"
    if tailscale_fails is None:
        _stub(bindir, "tailscale", f'echo x >> "{calls}"\nexit 1\n')
    else:
        _stub(
            bindir,
            "tailscale",
            f'echo x >> "{calls}"\n'
            f'n=$(wc -l < "{calls}")\n'
            f'[ "$n" -le {tailscale_fails} ] && exit 1\n'
            f"echo {TAILNET_IP}\n",
        )
    if ip_route is None:
        _stub(bindir, "ip", "exit 2\n")
    else:
        _stub(bindir, "ip", f"echo '{ip_route}'\n")
    _stub(bindir, "sleep", "exit 0\n")  # the loop's 2 s sleeps cost nothing here

    server_args = tmp_path / "server.args"
    server = tmp_path / "livekit-server"
    server.write_text(f'#!/bin/sh\necho "$@" > "{server_args}"\n')
    server.chmod(0o755)

    template = tmp_path / "livekit.yaml"
    template.write_text("rtc:\n  node_ip: ${LIVEKIT_NODE_IP}\nkeys:\n  ${LIVEKIT_API_KEY}: x\n")
    env_file = tmp_path / ".env"
    env_file.write_text("LIVEKIT_API_KEY=testkey\nLIVEKIT_API_SECRET='testsecret'\n")
    runtime = tmp_path / "livekit.yaml.runtime"

    env = {
        "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "LIVEKIT_BIN": str(server),
        "LIVEKIT_CONFIG": str(template),
        "LIVEKIT_RUNTIME": str(runtime),
        "LIVEKIT_ENV_FILE": str(env_file),
        "LIVEKIT_IP_WAIT_S": str(wait_s),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
    )
    return proc, runtime, server_args


def test_waits_for_tailscale_instead_of_exiting(tmp_path: Path) -> None:
    proc, runtime, server_args = _run(tmp_path, tailscale_fails=3, ip_route=None, wait_s=120)
    assert proc.returncode == 0, proc.stderr
    assert f"rtc node_ip={TAILNET_IP}" in proc.stderr
    assert (tmp_path / "tailscale.calls").read_text().count("x") == 4
    assert f"node_ip: {TAILNET_IP}" in runtime.read_text()
    assert "testkey: x" in runtime.read_text()
    assert server_args.read_text().split() == ["--config", str(runtime)]


def test_falls_back_to_the_lan_route_when_tailscale_never_answers(tmp_path: Path) -> None:
    proc, runtime, server_args = _run(
        tmp_path,
        tailscale_fails=None,
        ip_route=f"1.1.1.1 via 192.168.77.1 dev eth0 src {LAN_IP} uid 1000",
        wait_s=0,
    )
    assert proc.returncode == 0, proc.stderr
    assert "no tailscale ip after 0s; trying the LAN route" in proc.stderr
    assert f"rtc node_ip={LAN_IP}" in proc.stderr
    assert f"node_ip: {LAN_IP}" in runtime.read_text()
    assert server_args.exists()


def test_no_address_at_all_exits_with_a_reason(tmp_path: Path) -> None:
    proc, runtime, server_args = _run(tmp_path, tailscale_fails=None, ip_route=None, wait_s=0)
    assert proc.returncode == 1
    # The 12-14 failure was an exit 1 with nothing on stderr. Failing is fine
    # when there is no address, but it has to say why.
    assert "could not resolve an ICE node_ip" in proc.stderr
    assert not runtime.exists()
    assert not server_args.exists()
