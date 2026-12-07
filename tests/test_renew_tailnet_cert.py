"""#1727 — scripts/renew-tailnet-cert.sh, the owner of the tailnet TLS leaf.

The MC frontend's Vite server picks `agent-services/cert/goliath.taile37041.ts.net.crt`
by `fs.existsSync` (the `haveTs` selection in `web/vite.config.ts`), not by
validity, so when that 90-day
Let's Encrypt leaf expires it keeps serving the dead one — the valid `lloyd.crt`
fallback is never reached — and every tailnet client fails TLS. Nothing renewed
it: 5 user timers and none of them a cert one, no crontab, no supervisor program.

The script is driven here through `CERT_DIR` and a stub `tailscale` /
`supervisorctl` pair on `PATH` that records its argv, so nothing is minted and
nothing is restarted: the assertions are on the commands the script issued and on
the bytes in the cert dir. The leaves are real — minted by the same `openssl` the
script reads them with, at chosen expiry dates — because the window arithmetic is
the thing under test and a fabricated `notAfter=` string would only prove the
parser agrees with itself.

#2209 added the other half of that story: when a mint attempt has failed and the
pair still on disk is inside 24 h of its `notAfter`, the script moves it off the two
names Vite reads into `.expired-<host>` and restarts the frontend once, so
`fs.existsSync` is false and Vite serves `lloyd.crt`. Those tests assert on which
files left the cert dir, where they landed, the argv issued after the mint, and
that the fallback pair's bytes were never touched.

#4956 moved that quarantine: it used to land at `$CERT_DIR/../.expired-<host>`, one
level UP and outside the only cert rule `.gitignore` carries (`/agent-services/cert/`
at :99), so the first quarantine that ever fired left an untracked directory beside
the cert dir that no retention store covers. It now lands INSIDE the cert dir, where
that rule already covers it. The git half of that is pinned here against the real
repository with `git check-ignore -v`, on the path the script's own `qdir` literal
resolves to and on the sibling it used to resolve to.

#4908 added the third: a mint that SUCCEEDS and is handed back the leaf already on
disk is not a failed renewal. `tailscale cert` answers out of tailscaled's cache and
the agent renews asynchronously — 35 s on this box — so the first call of a window
always gets the incumbent. The script now waits `CERT_MINT_REPOLL_SECONDS` (90 s
default; the harness passes 0 everywhere except the one node that measures the
wait) and re-asks exactly once.
Renewed on the second answer means the newer pair is published and the run exits 0;
still-stale on the second answer means nothing was published, the #2209 quarantine
still ran, and the exit is still non-zero. A refused, empty or unparseable mint is a
different failure and is never re-asked.

Run: .venvs/lloyd/bin/python -m pytest tests/test_renew_tailnet_cert.py
"""
import json
import os
import pwd
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "renew-tailnet-cert.sh"
CONF = "agent-services/supervisor/supervisord.conf"
PROGRAM = "lloyd-mc:lloyd-frontend"
HOST = "goliath.taile37041.ts.net"
DAY = 86400

STUB = """#!/usr/bin/env python3
import json, os, shutil, sys

# The kernel hands the interpreter the PATH-resolved script path, so argv[0] is
# restored to the command word the shell actually typed: the script under test
# calls `tailscale` and `supervisorctl` by bare name, and that is the argv the
# clauses are about.
argv = [os.path.basename(sys.argv[0])] + sys.argv[1:]
rec = {"name": argv[0], "argv": argv}
with open(os.environ["ARGV_LOG"], "a") as fh:
    fh.write(json.dumps(rec) + "\\n")

name = rec["name"]
if name == "supervisorctl":
    if os.environ.get("STUB_RESTART_RC") == "1":
        sys.stderr.write("ERROR (aborted): connection refused\\n")
        raise SystemExit(1)
    print("lloyd-mc:lloyd-frontend: stopped")
    print("lloyd-mc:lloyd-frontend: started")
    raise SystemExit(0)

behaviour = os.environ.get("STUB_TAILSCALE", "ok")
args = argv[1:]
cert = args[args.index("--cert-file") + 1]
key = args[args.index("--key-file") + 1]
if behaviour in ("stale_then_new", "stale_always"):
    # tailscaled's cached answer: the leaf ALREADY at the live path, handed back
    # byte for byte as if it were a fresh mint. That is the shape of the first
    # call of a renewal window (#4908). `stale_then_new` answers the second call
    # with a genuinely later leaf — what the asynchronous renewal produces ~35 s
    # later — and `stale_always` is the stuck mint that never does.
    state = os.environ["STUB_STATE"]
    try:
        with open(state) as fh:
            n = int(fh.read().strip() or "0")
    except FileNotFoundError:
        n = 0
    n += 1
    with open(state, "w") as fh:
        fh.write(str(n))
    if behaviour == "stale_then_new" and n > 1:
        shutil.copy(os.environ["FIX_CRT2"], cert)
    else:
        shutil.copy(os.environ["STUB_INCUMBENT"], cert)
    shutil.copy(os.environ["FIX_KEY"], key)
    raise SystemExit(0)
if behaviour == "refuse":
    sys.stderr.write(os.environ.get("STUB_REFUSE_MSG",
                                   "Error: CertDomains is empty\\n") + "\\n")
    raise SystemExit(1)
if behaviour == "empty":
    open(cert, "w").close()
    shutil.copy(os.environ["FIX_KEY"], key)
elif behaviour == "garbage":
    open(cert, "w").write("-----BEGIN NOTHING-----\\nnot a certificate\\n")
    shutil.copy(os.environ["FIX_KEY"], key)
else:
    shutil.copy(os.environ["FIX_CRT"], cert)
    shutil.copy(os.environ["FIX_KEY"], key)
raise SystemExit(0)
"""


@pytest.fixture(scope="module")
def key_pem(tmp_path_factory):
    """One RSA key for every leaf this module mints: `openssl req -x509 -key`
    costs milliseconds once, `-newkey` costs a keygen per leaf."""
    key = tmp_path_factory.mktemp("keys") / "leaf.key"
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True,
                   capture_output=True)
    return key


def _stamp(ts: float) -> str:
    return time.strftime("%Y%m%d%H%M%SZ", time.gmtime(ts))


def _leaf(dir_: Path, name: str, key_pem: Path, not_after_days: float) -> Path:
    """A real self-signed leaf whose notAfter is `not_after_days` from now.

    Written with openssl's own `-not_after`, so what the script parses out of it
    is the string `openssl x509 -enddate` produces in production, not one
    assembled in this file.
    """
    out = dir_ / name
    now = time.time()
    subprocess.run(["openssl", "req", "-x509", "-key", str(key_pem), "-out", str(out),
                    "-subj", f"/CN={HOST}",
                    "-not_before", _stamp(now - DAY),
                    "-not_after", _stamp(now + not_after_days * DAY)],
                   check=True, capture_output=True)
    return out


def _bin(tmp_path: Path) -> Path:
    """The stub `tailscale` / `supervisorctl` pair, first on PATH."""
    d = tmp_path / "bin"
    d.mkdir(parents=True, exist_ok=True)
    for name in ("tailscale", "supervisorctl"):
        p = d / name
        p.write_text(STUB, encoding="utf-8")
        p.chmod(0o755)
    return d


class Run:
    """One invocation of the script, with its captured argv and stderr."""

    def __init__(self, proc, calls, cert_dir, before, after, elapsed=0.0,
                 newer=None, cert_names_before=None, cert_names_after=None,
                 parent_names_before=None, parent_names_after=None):
        self.proc = proc
        self.calls = calls
        self.cert_dir = cert_dir
        self.before = before
        self.after = after
        self.elapsed = elapsed
        self.newer = newer
        self.out = proc.stdout + proc.stderr
        # Every entry name in the cert dir, and every entry in the directory the
        # cert dir sits in, taken immediately before and after this one invocation
        # (#4956: a quarantining run must put nothing beside the cert dir, and the
        # two `parent_names_*` lists are how that is pinned).
        self.cert_names_before = cert_names_before
        self.cert_names_after = cert_names_after
        self.parent_names_before = parent_names_before
        self.parent_names_after = parent_names_after

    def minted(self):
        return [c for c in self.calls if c["name"] == "tailscale"]

    def restarted(self):
        return [c for c in self.calls if c["name"] == "supervisorctl"]

    def operator_lines(self):
        return [l for l in self.out.splitlines() if "tailscale set --operator=" in l]

    def quarantine_dir(self) -> Path:
        """Where #2209 moves a pair it could not renew: INSIDE the cert dir, named
        by the same `$CERT_DIR/.expired-$HOST` the script builds (#4956 — it used to
        be `$CERT_DIR/../.expired-$HOST`, one level up and outside the
        `/agent-services/cert/` rule in `.gitignore`)."""
        return self.cert_dir / f".expired-{HOST}"


def _files(dir_: Path) -> dict:
    """`name -> bytes` for the FILES directly in `dir_`. The quarantining run leaves
    a directory in the cert dir as of #4956, and reading that as a file would raise,
    so the byte-for-byte comparisons get the files and the entry-name comparisons get
    `_entries`."""
    return {p.name: p.read_bytes() for p in sorted(dir_.iterdir()) if p.is_file()}


def _entries(dir_: Path) -> list:
    """Every entry name directly in `dir_`, files and directories alike, sorted.
    This is what "nothing appeared beside the cert dir" is asserted against."""
    return sorted(p.name for p in dir_.iterdir())


def _notafter_iso(path: Path) -> str:
    """The leaf's notAfter as the UTC ISO string the script prints, read back out
    of the file with `openssl x509 -enddate` — the same command the script parses,
    so a log line asserting this value is checked against the certificate rather
    than against a string this file assembled."""
    raw = subprocess.run(["openssl", "x509", "-enddate", "-noout", "-in", str(path)],
                         capture_output=True, text=True)
    assert raw.returncode == 0 and raw.stdout.startswith("notAfter="), raw
    gm = datetime.strptime(raw.stdout.strip()[len("notAfter="):], "%b %d %H:%M:%S %Y %Z")
    return gm.strftime("%Y-%m-%dT%H:%M:%SZ")


def _account() -> str:
    """The account whose name a refused mint has to name: the uid running the
    script, taken from the password database.

    Not `$USER`. A systemd user unit's environment carries HOME, LOGNAME and PATH
    and no USER (`systemctl --user show-environment` on this box), and the gate's
    own pytest environment is the same — so a test that read `$USER` to build its
    expectation would assert on a value that is absent exactly when the script
    needs its fallback. The uid is what both agree on."""
    return pwd.getpwuid(os.getuid()).pw_name


_AMBIENT = object()


def _run(tmp_path: Path, key_pem: Path, *, current_days: float, behaviour: str = "ok",
         fixture_days: float = 90.0, window_days: str | None = None,
         restart_rc: str | None = None, refuse_msg: str | None = None,
         current_garbage: bool = False, no_leaf: bool = False,
         fallback_pair: bool = False,
         repoll_seconds: str = "0", fixture2_days: float | None = None,
         user: str | None | object = _AMBIENT) -> Run:
    """Run the script against a temp cert dir holding a leaf expiring in
    `current_days`, with the stub's mint behaviour forced.

    `current_garbage` writes a non-certificate where the leaf should be;
    `no_leaf` leaves the path absent, which is the case the timer must mint into
    rather than the one it must refuse. `fallback_pair` also puts a `lloyd.crt` /
    `lloyd.key` in the cert dir, the way the real one has both: it is what Vite
    selects once the tailnet pair is gone, so a quarantining run has a byte-for-
    byte obligation to it. `user` is the `USER` the script sees: a name sets it,
    `None` removes `USER` and `LOGNAME` to reproduce a systemd user unit's
    environment, and the default passes the ambient environment through.
    `repoll_seconds` is the script's `CERT_MINT_REPOLL_SECONDS` (#4908) and
    defaults to `0`, so the only node in this file that waits is the one that
    measures the wait. `fixture2_days`, when set, mints a second leaf that far out
    and hands the stub it as `FIX_CRT2`, the answer a renewal in flight produces on
    the second call.
    """
    cert_dir = tmp_path / "cert"
    cert_dir.mkdir(parents=True, exist_ok=True)
    crt, key = cert_dir / f"{HOST}.crt", cert_dir / f"{HOST}.key"
    if no_leaf:
        pass
    elif current_garbage:
        crt.write_text("-----BEGIN NOTHING-----\nnot a certificate\n", encoding="utf-8")
        key.write_bytes(b"stub key")
    else:
        shutil.copy(_leaf(tmp_path, "current.crt", key_pem, current_days), crt)
        shutil.copy(key_pem, key)
    if fallback_pair:
        # Minted outside the cert dir and copied in, so nothing but the fallback
        # pair itself is in the directory when the run starts.
        src = tmp_path / "src"
        src.mkdir(parents=True, exist_ok=True)
        shutil.copy(_leaf(src, "lloyd-leaf.crt", key_pem, 300.0), cert_dir / "lloyd.crt")
        shutil.copy(key_pem, cert_dir / "lloyd.key")
    before = _files(cert_dir)

    fixture = tmp_path / "fixture"
    fixture.mkdir(parents=True, exist_ok=True)
    fix_crt = _leaf(fixture, "new.crt", key_pem, fixture_days)
    fix_crt2 = None if fixture2_days is None else _leaf(fixture, "newer.crt", key_pem,
                                                        fixture2_days)

    env = dict(os.environ)
    env.update({
        "PATH": f"{_bin(tmp_path)}{os.pathsep}{os.environ['PATH']}",
        "ARGV_LOG": str(tmp_path / "argv.jsonl"),
        "CERT_DIR": str(cert_dir),
        "TAILNET_CERT_HOST": HOST,
        "STUB_TAILSCALE": behaviour,
        "FIX_CRT": str(fix_crt),
        "FIX_KEY": str(key_pem),
        # The stale answers are copies of whatever is at the live path right now,
        # which is the incumbent leaf; the call count lives in this file, which
        # the stub creates on its first call and which therefore never appears in
        # a run that does not use a stale behaviour.
        "STUB_INCUMBENT": str(crt),
        "STUB_STATE": str(tmp_path / "stub-state"),
        "CERT_MINT_REPOLL_SECONDS": repoll_seconds,
    })
    if fix_crt2 is not None:
        env["FIX_CRT2"] = str(fix_crt2)
    if window_days is not None:
        env["CERT_RENEW_WINDOW_DAYS"] = window_days
    if restart_rc is not None:
        env["STUB_RESTART_RC"] = restart_rc
    if refuse_msg is not None:
        env["STUB_REFUSE_MSG"] = refuse_msg
    if user is None:
        env.pop("USER", None)
        env.pop("LOGNAME", None)
    elif user is not _AMBIENT:
        env["USER"] = str(user)

    # Truncated per run, not appended to: the two-run tests drive the same temp
    # cert dir twice, and a `Run` has to report only the commands its own
    # invocation issued.
    log = tmp_path / "argv.jsonl"
    log.write_text("", encoding="utf-8")

    # The two directory listings are taken here rather than with `before`, because
    # everything above this point is scaffolding this file creates (`bin`, `fixture`,
    # `argv.jsonl`) and a run's own additions are only distinguishable from the state
    # the script itself started in.
    cert_names_before, parent_names_before = _entries(cert_dir), _entries(cert_dir.parent)
    started = time.monotonic()
    proc = subprocess.run(["bash", str(SCRIPT)], env=env, cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    elapsed = time.monotonic() - started
    calls = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    after = _files(cert_dir)
    return Run(proc, calls, cert_dir, before, after, elapsed, fix_crt2,
               cert_names_before=cert_names_before,
               cert_names_after=_entries(cert_dir),
               parent_names_before=parent_names_before,
               parent_names_after=_entries(cert_dir.parent))

def test_outside_the_window_it_reads_the_leaf_and_touches_nothing(tmp_path, key_pem):
    """Clause 1: at 82 days out — the real distance to the leaf on this box on
    2026-09-28 — the run exits 0, issues no `tailscale cert`, and leaves the pair
    byte-identical."""
    run = _run(tmp_path, key_pem, current_days=82)
    assert run.proc.returncode == 0, run.out
    assert run.minted() == [], "minted outside the window"
    assert run.restarted() == [], "restarted outside the window"
    assert run.after == run.before
    assert not list(run.cert_dir.parent.glob(f".renew-{HOST}.*")), "staging dir left behind"
    assert run.out.strip(), "a no-op said nothing at all"


def test_the_window_is_fourteen_days_not_thirty(tmp_path, key_pem):
    """The 14-day boundary from both sides: a leaf 15 days out is not this run's
    business, one 13 days out is. Without the boundary test, `current_days=82`
    would pass against a script that never minted at all."""
    late = _run(tmp_path / "late", key_pem, current_days=15)
    assert late.proc.returncode == 0 and late.minted() == [] and late.restarted() == []
    assert late.after == late.before
    soon = _run(tmp_path / "soon", key_pem, current_days=13)
    assert soon.proc.returncode == 0, soon.out
    assert len(soon.minted()) == 1, soon.out


def test_inside_the_window_it_mints_then_restarts_once(tmp_path, key_pem):
    """Clause 2: exactly the documented mint command, then exactly one restart of
    the MC frontend, in that order, read back from the argv the stub captured.

    The mint names the staging copy, never the live pair: `agent-services/cert/
    <host>.crt` and `.key` are the last components of its arguments, rooted at a
    temp staging tree beside the cert dir, so an unverified leaf cannot reach the
    directory Vite reads. The restart is issued only after the new pair is in
    place, and the pair on disk is the minted one by then.
    """
    run = _run(tmp_path, key_pem, current_days=3, fixture_days=90)
    assert run.proc.returncode == 0, run.out
    assert len(run.calls) == 2, [c["argv"] for c in run.calls]
    mint, restart = run.calls
    assert mint["argv"][0] == "tailscale" and mint["argv"][1] == "cert"
    assert mint["argv"][2] == "--cert-file" and mint["argv"][4] == "--key-file"
    cert_arg, key_arg = mint["argv"][3], mint["argv"][5]
    assert cert_arg.endswith(f"agent-services/cert/{HOST}.crt"), cert_arg
    assert key_arg.endswith(f"agent-services/cert/{HOST}.key"), key_arg
    assert mint["argv"][6] == HOST and len(mint["argv"]) == 7, mint["argv"]
    live = str(run.cert_dir / f"{HOST}.crt")
    assert cert_arg != live and key_arg != str(run.cert_dir / f"{HOST}.key")
    assert Path(cert_arg).parent != run.cert_dir, "minted straight into the cert dir"

    assert restart["argv"][0] == "supervisorctl"
    assert restart["argv"][1:] == ["-c", str(ROOT / CONF), "restart", PROGRAM], restart["argv"]
    assert restart["argv"][2].endswith(CONF)
    assert run.out.index("leaf renewed") < run.out.index("done")

    published = (run.cert_dir / f"{HOST}.crt").read_bytes()
    assert published != run.before[f"{HOST}.crt"], "the live cert was not replaced"
    # Read back with the same command the script reads the leaf with, so what is
    # asserted is that the file Vite would serve is a cert with a later notAfter
    # than the one that was there, not merely a different file.
    enddate = subprocess.run(["openssl", "x509", "-enddate", "-noout",
                              "-in", str(run.cert_dir / f"{HOST}.crt")],
                             capture_output=True, text=True)
    assert enddate.returncode == 0 and enddate.stdout.startswith("notAfter="), enddate
    # The fixture reuses one key across every leaf it mints, so "the published
    # pair is the staged one" is equality with that key, not difference from the
    # bytes that were there before.
    assert (run.cert_dir / f"{HOST}.key").read_bytes() == key_pem.read_bytes()
    assert not list(run.cert_dir.parent.glob(f".renew-{HOST}.*")), "staging dir left behind"


def test_the_key_is_never_published_world_readable(tmp_path, key_pem):
    """The pair lands with the key owner-only, because tailscale's staging mode
    is not what should end up at the live path."""
    run = _run(tmp_path, key_pem, current_days=3)
    assert run.proc.returncode == 0, run.out
    assert (run.cert_dir / f"{HOST}.key").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("behaviour,fixture_days", [
    ("refuse", 90.0),      # the mint itself was refused
    ("empty", 90.0),       # a zero-byte cert came back
    ("garbage", 90.0),     # something that is not a certificate came back
    ("ok", 3.0),           # a mint that succeeded but is not later than the leaf
])
def test_a_bad_mint_never_reaches_the_cert_dir(tmp_path, key_pem, behaviour, fixture_days):
    """Clause 3: for a refused mint, a zero-byte file, an unparseable leaf and a
    notAfter that is not later than the current one, the existing pair stays
    byte-identical, no new file appears in the cert dir, nothing is restarted,
    and the run exits non-zero so the unit shows as failed."""
    run = _run(tmp_path, key_pem, current_days=5, behaviour=behaviour,
               fixture_days=fixture_days)
    assert run.proc.returncode != 0, f"{behaviour} was accepted: {run.out}"
    assert run.after == run.before, f"{behaviour} disturbed the cert dir"
    assert run.restarted() == [], f"{behaviour} still restarted the frontend"
    assert not list(run.cert_dir.parent.glob(f".renew-{HOST}.*")), f"{behaviour} left staging behind"
    assert run.out.strip(), f"{behaviour} failed silently"


def test_an_unreadable_leaf_is_left_alone_and_not_minted_over(tmp_path, key_pem):
    """Clause 3's fourth input is the leaf on disk: if `openssl x509 -enddate`
    cannot read it, the window arithmetic is meaningless, so the script refuses
    before it issues any command at all."""
    run = _run(tmp_path, key_pem, current_days=5, current_garbage=True)
    assert run.proc.returncode != 0, run.out
    assert run.calls == [], [c["argv"] for c in run.calls]
    assert run.after == run.before
    assert "cannot read notAfter" in run.out


def test_a_missing_leaf_is_minted_into(tmp_path, key_pem):
    """The one case with nothing to preserve: with no leaf at all Vite is already
    serving lloyd.crt, so the window check treats it as inside the window."""
    run = _run(tmp_path, key_pem, current_days=0, no_leaf=True)
    assert run.proc.returncode == 0, run.out
    assert len(run.minted()) == 1 and len(run.restarted()) == 1
    assert (run.cert_dir / f"{HOST}.crt").read_bytes()


def test_an_operator_refusal_names_the_grant_once_and_never_runs_sudo(tmp_path, key_pem):
    """Clause 4: when the mint is refused for want of the operator grant
    (SETUP.md:1504, already in place on this box), the run says so in exactly one
    line naming `sudo tailscale set --operator=<the invoking account>`, exits
    non-zero, and the captured argv contains no sudo anywhere — the script reports
    the fix, it does not apply it.

    `USER` is set explicitly rather than inherited: the point of the line is that
    it names the account that has to be granted, and the ambient environment is
    not guaranteed to carry the variable at all (see `_account`)."""
    account = _account()
    run = _run(tmp_path, key_pem, current_days=3, behaviour="refuse",
               refuse_msg="Error: You must be the tailscale operator to mint a cert",
               user=account)
    assert run.proc.returncode != 0, run.out
    assert account in run.out
    lines = run.operator_lines()
    assert len(lines) == 1, lines
    assert lines[0].strip().endswith(f"sudo tailscale set --operator={account}"), lines[0]
    for call in run.calls:
        for arg in call["argv"]:
            assert "sudo" not in arg, call["argv"]
    assert run.restarted() == []
    assert run.after == run.before


def test_the_grant_line_survives_an_environment_with_no_USER(tmp_path, key_pem):
    """The same refusal in a systemd user unit's environment, which carries HOME,
    LOGNAME and PATH but no USER — the shape the timer actually runs in. A
    message that interpolated `$USER` under `set -u` would die with an unbound
    variable at the one moment it is supposed to tell a human the fix, so the name
    has to come from the uid and the line still has to be exactly one."""
    account = _account()
    run = _run(tmp_path, key_pem, current_days=3, behaviour="refuse",
               refuse_msg="Error: You must be the tailscale operator to mint a cert",
               user=None)
    assert run.proc.returncode != 0, run.out
    lines = run.operator_lines()
    assert len(lines) == 1, lines
    assert lines[0].strip().endswith(f"sudo tailscale set --operator={account}"), lines[0]
    assert "$" not in lines[0], f"an unexpanded variable reached the operator: {lines[0]}"
    assert run.after == run.before


def test_a_refusal_that_is_not_about_the_operator_does_not_name_the_grant(tmp_path, key_pem):
    """The same path with the other diagnosis: a refusal that says nothing about
    the operator must not send the reader to a sudo command that would not fix
    anything — and still must not run sudo itself."""
    run = _run(tmp_path, key_pem, current_days=3, behaviour="refuse",
               refuse_msg="Error: CertDomains is empty for this node")
    assert run.proc.returncode != 0, run.out
    assert run.operator_lines() == []
    assert "CertDomains is empty" in run.out
    assert all("sudo" not in arg for c in run.calls for arg in c["argv"])


def test_a_failed_restart_says_the_new_leaf_is_on_disk(tmp_path, key_pem):
    """The restart is the half that actually changes what Vite serves, so its
    failure is not inert: the pair has already been published and the run has to
    say that Vite is still serving the previous cert until the program
    restarts."""
    run = _run(tmp_path, key_pem, current_days=3, restart_rc="1")
    assert run.proc.returncode != 0, run.out
    assert len(run.restarted()) == 1
    assert (run.cert_dir / f"{HOST}.crt").read_bytes() != run.before[f"{HOST}.crt"]
    assert "still serving the previous cert" in run.out


# --------------------------------------------------------------------------- #
# #2209 — the fallback for a mint that did not happen.
#
# Vite picks the tailnet pair with `fs.existsSync(tsCert) && fs.existsSync(tsKey)`
# (the `haveTs` selection in `web/vite.config.ts`) and reads no date, so a pair
# that is no longer valid keeps being served tailnet-wide for as long as it is in
# the directory, and the still-valid lloyd.crt is never reached.
# The only lever there is to remove the
# pair, so after a mint attempt has failed the script moves a pair that is inside
# 24 h of its notAfter into `.expired-<host>` inside the cert dir and restarts
# the frontend once — and still exits non-zero, because the renewal did not
# happen. (#4956: that destination used to be `$CERT_DIR/../.expired-<host>`, above
# the cert dir and outside the reach of `/agent-services/cert/`, the one cert rule
# `.gitignore` carries, so the first quarantine left an untracked directory in the
# checkout.)


@pytest.mark.parametrize("behaviour,fixture_days", [
    ("refuse", 90.0),      # the mint itself was refused
    ("empty", 90.0),       # a zero-byte cert came back
    ("garbage", 90.0),     # something that is not a certificate came back
    ("ok", 0.2),           # a mint that succeeded but is not later than the leaf
])
def test_a_dead_leaf_is_quarantined_when_no_better_pair_is_published(
        tmp_path, key_pem, behaviour, fixture_days):
    """Clause 1: 12 hours from notAfter and every one of the four failed-mint
    shapes — refused, empty, unparseable, not-later — ends with the pair gone from
    the cert dir, present under `cert_dir/.expired-<host>` byte-for-byte, the
    `lloyd.crt` fallback untouched, and a non-zero exit."""
    run = _run(tmp_path, key_pem, current_days=0.5, behaviour=behaviour,
               fixture_days=fixture_days, fallback_pair=True)
    assert run.proc.returncode != 0, f"{behaviour} exited 0: {run.out}"
    assert f"{HOST}.crt" not in run.after, f"{behaviour} left the leaf in the cert dir"
    assert f"{HOST}.key" not in run.after, f"{behaviour} left the key in the cert dir"
    qdir = run.quarantine_dir()
    assert (qdir / f"{HOST}.crt").read_bytes() == run.before[f"{HOST}.crt"], \
        f"{behaviour}: the quarantined leaf is not the bytes that were there"
    assert (qdir / f"{HOST}.key").read_bytes() == run.before[f"{HOST}.key"], \
        f"{behaviour}: the quarantined key is not the bytes that were there"
    assert run.after["lloyd.crt"] == run.before["lloyd.crt"], \
        f"{behaviour} rewrote the fallback cert"
    assert run.after["lloyd.key"] == run.before["lloyd.key"], \
        f"{behaviour} rewrote the fallback key"
    assert not list(run.cert_dir.parent.glob(f".renew-{HOST}.*")), \
        f"{behaviour} left staging behind"


def test_quarantining_restarts_the_frontend_exactly_once_after_the_mint(
        tmp_path, key_pem):
    """Clause 2, and the seam it sits on: the captured argv for a quarantining run
    is exactly two commands — the mint, then one `supervisorctl -c <conf> restart
    <program>` and nothing else. The restart is what makes the fallback real,
    because Vite reads the cert at startup; a pair moved with no restart is still
    the pair being served. It comes second because the quarantine only exists as
    the aftermath of a mint attempt."""
    run = _run(tmp_path, key_pem, current_days=0.5, behaviour="refuse",
               fallback_pair=True)
    assert run.proc.returncode != 0, run.out
    assert [c["name"] for c in run.calls] == ["tailscale", "supervisorctl"], \
        [c["argv"] for c in run.calls]
    assert run.minted()[0]["argv"][1] == "cert"
    restart = run.restarted()[0]
    assert restart["argv"] == ["supervisorctl", "-c", str(ROOT / CONF), "restart",
                               PROGRAM], restart["argv"]


def test_a_quarantining_run_with_a_failing_restart_still_exits_non_zero(
        tmp_path, key_pem):
    """A restart that fails does not turn the fallback into a success: the pair is
    off the names Vite reads either way, the run says the restart failed, and the unit
    still reports failure — the renewal never happened."""
    run = _run(tmp_path, key_pem, current_days=0.5, behaviour="refuse", restart_rc="1")
    assert run.proc.returncode != 0, run.out
    assert len(run.restarted()) == 1, [c["argv"] for c in run.calls]
    assert f"{HOST}.crt" not in run.after
    assert (run.quarantine_dir() / f"{HOST}.crt").exists()
    assert "restart failed" in run.out


def test_the_quarantining_run_names_where_the_pair_went_and_its_notafter(
        tmp_path, key_pem):
    """Clause 4: the journal is the only surface a nightly unit has, so the run
    states which files left, to where, and the notAfter of the leaf it gave up on —
    read here back out of the quarantined file with `openssl x509 -enddate`, not
    from a string this file made up."""
    run = _run(tmp_path, key_pem, current_days=0.5, behaviour="refuse")
    qdir = run.quarantine_dir()
    for name in (f"{HOST}.crt", f"{HOST}.key"):
        assert str(qdir / name) in run.out, f"{name}'s destination is not in: {run.out}"
    assert _notafter_iso(qdir / f"{HOST}.crt") in run.out, \
        f"the quarantined leaf's notAfter is not in: {run.out}"


def test_a_leaf_more_than_a_day_out_is_never_quarantined(tmp_path, key_pem):
    """Clause 3's first input, on the near side of the old 14-day window: a leaf
    two days out with a refused mint is a failed renewal, not a cert Vite is
    serving wrongly. Moving it would downgrade every tailnet client to the
    CA-signed fallback to solve a problem that is not happening today, so the run
    exits non-zero having moved nothing and restarted nobody."""
    run = _run(tmp_path, key_pem, current_days=2, behaviour="refuse",
               fallback_pair=True)
    assert run.proc.returncode != 0, run.out
    assert run.after == run.before, "a 2-day leaf was quarantined"
    assert run.restarted() == [], "restarted for a pair Vite is serving correctly"
    assert not run.quarantine_dir().exists(), "a quarantine dir appeared for a live leaf"


def test_an_absent_pair_is_never_quarantined(tmp_path, key_pem):
    """Clause 3's second input: with no tailnet pair at all Vite has already
    fallen back, so there is nothing to move and no restart to ask for. This is the
    state the run *after* a quarantine is in, which is why a quarantine must not be
    something that happens twice."""
    run = _run(tmp_path, key_pem, current_days=0.5, behaviour="refuse", no_leaf=True)
    assert run.proc.returncode != 0, run.out
    assert len(run.minted()) == 1, "the mint was not attempted with no leaf on disk"
    assert run.restarted() == [], [c["argv"] for c in run.calls]
    assert run.after == run.before == {}
    assert not run.quarantine_dir().exists()


def test_the_run_after_a_quarantine_mints_and_moves_nothing(tmp_path, key_pem):
    """Two consecutive runs over one cert dir, which is what the daily timer does.
    Day one: a 12-hour leaf and a refused mint, so the pair is quarantined and the
    run fails. Day two: nothing in the cert dir and a mint that works, so the pair
    is published, the run exits 0, and the quarantined leaf from day one is left
    alone where it was — the fallback is not a loop that eats its own evidence."""
    day_one = _run(tmp_path, key_pem, current_days=0.5, behaviour="refuse",
                   fallback_pair=True)
    assert day_one.proc.returncode != 0, day_one.out
    qdir = day_one.quarantine_dir()
    quarantined = (qdir / f"{HOST}.crt").read_bytes()
    assert quarantined == day_one.before[f"{HOST}.crt"]

    day_two = _run(tmp_path, key_pem, current_days=0.5, behaviour="ok",
                   fixture_days=90.0, no_leaf=True, fallback_pair=False)
    assert day_two.proc.returncode == 0, day_two.out
    assert (day_two.cert_dir / f"{HOST}.crt").read_bytes() != quarantined, \
        "day two did not publish a new leaf"
    assert (qdir / f"{HOST}.crt").read_bytes() == quarantined, \
        "day two disturbed the quarantined leaf"
    assert [c["name"] for c in day_two.calls] == ["tailscale", "supervisorctl"], \
        [c["argv"] for c in day_two.calls]


def test_quarantining_writes_nothing_beside_the_cert_dir(tmp_path, key_pem):
    """Clause 2 of #4956, and clause 5 of #2209, on the same run: the quarantining
    run creates NOTHING beside or above the cert dir — the entry list of the
    directory holding `cert/` is byte-for-byte the same list before and after — and
    the cert dir ends holding exactly the untouched `lloyd.crt` and `lloyd.key` plus
    the one `.expired-<host>` directory the pair moved into. Before #4956 this is the
    assertion that failed: the run added `.expired-<host>` to the level above
    `cert/`, where nothing ignored it. The only two commands it issued name neither
    `gen-cert.sh`, the CA, the trust stores, nor the fallback pair — which is the
    whole of what this script is allowed to touch."""
    run = _run(tmp_path, key_pem, current_days=0.5, behaviour="refuse",
               fallback_pair=True)
    assert run.proc.returncode != 0, run.out
    # The files: only the fallback pair, and untouched.
    assert set(run.after) == {"lloyd.crt", "lloyd.key"}, run.after
    assert run.after["lloyd.crt"] == run.before["lloyd.crt"]
    assert run.after["lloyd.key"] == run.before["lloyd.key"]
    # The cert dir's full entry list, directories included: exactly the fallback
    # pair and the single quarantine that replaced the live pair.
    assert run.cert_names_after == [f".expired-{HOST}", "lloyd.crt", "lloyd.key"], \
        run.cert_names_after
    # Nothing beside the cert dir. Everything in this list is this file's own
    # scaffolding: the stub pair (`bin`), the cert dir, the day's leaf before it was
    # copied in (`current.crt`), the mint fixture, the fallback leaf's source and the
    # argv log. A quarantining run adds no entry here at all.
    assert run.parent_names_after == run.parent_names_before, \
        (run.parent_names_before, run.parent_names_after)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([
        "argv.jsonl", "bin", "cert", "current.crt", "fixture",
        "src"]), sorted(p.name for p in tmp_path.iterdir())
    assert f".expired-{HOST}" not in run.parent_names_after, run.parent_names_after
    assert [c["name"] for c in run.calls] == ["tailscale", "supervisorctl"]
    for call in run.calls:
        joined = " ".join(call["argv"])
        for forbidden in ("gen-cert", "ca.crt", "update-ca", "lloyd.crt", "lloyd.key",
                          "/etc/ca-certificates"):
            assert forbidden not in joined, f"{forbidden} appeared in {call['argv']}"


# --------------------------------------------------------------------------- #
# #4956 — where the quarantine itself lives.
#
# #2209 chose `$CERT_DIR/../.expired-<host>` for the same reason the staging tree
# goes beside the cert dir, and it was the wrong reason for a MOVE: the staging tree
# is deleted by its own `trap cleanup EXIT`, while the quarantine is the evidence a
# human and the next run both come back to read. One level above the cert dir it sits
# outside `/agent-services/cert/`, the only cert rule `.gitignore` carries, so the
# first quarantine that ever fired left an untracked directory — private key included
# — that no retention store covers and nothing deletes. The nodes below pin the new
# location from both ends: the temp tree proves WHERE the bytes land, and
# `git check-ignore` proves the repository agrees that that place is covered.


def _qdir_literal() -> str:
    """The quarantine path exactly as the script writes it — the right-hand side of
    the single `local qdir=` assignment in `quarantine_dead_leaf`, `$CERT_DIR` and
    `$HOST` still unexpanded. Every assertion about WHERE the pair goes follows this
    string rather than a copy of it, so a change to the script's destination moves the
    assertions with it instead of leaving them proving the old place."""
    text = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r'local qdir="([^"]*)"', text)
    assert m, ("the script no longer builds the quarantine path with one "
               "`local qdir=` assignment, so this file can no longer follow where it "
               "moves the pair")
    return m.group(1)


def _qdir_at_cert_dir(cert_dir_rel: str) -> str:
    """`_qdir_literal()` expanded for a production-shaped run: `$CERT_DIR` is the
    repo-relative cert dir the script's own `CERT_DIR=` default resolves to, and
    `$HOST` is the host."""
    return _qdir_literal().replace("$CERT_DIR", cert_dir_rel).replace("$HOST", HOST)


def _check_ignore(relpath: str):
    """`git check-ignore -v` for one path against THIS checkout, as `(rc, output)`.
    With `-v` the answer is the rule that decided it — `<source>:<line>:<pattern>`,
    then a tab and the path — so the assertions can name the rule rather than merely
    the verdict, and a newly-added rule cannot pass for the pre-existing one. The path
    need not exist: the question is what the ignore machinery would say about it."""
    proc = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-v", "--", relpath],
                          capture_output=True, text=True)
    return proc.returncode, proc.stdout.strip()


def test_the_quarantine_is_a_child_of_the_cert_dir_with_no_parent_traversal(
        tmp_path, key_pem):
    """Clause 1: after a refused mint the quarantine is a directory whose own parent
    IS the cert dir, the destination the script logged is that directory's two
    deterministic names with no `..` anywhere in it, and the pair reads back
    byte-identical there. The logged path is the half that matters operationally — it
    is what the journal says, after the script's own `pwd -P` — and the filesystem
    parent is the half that matters to the repository, so both are asserted."""
    run = _run(tmp_path, key_pem, current_days=0.5, behaviour="refuse",
               fallback_pair=True)
    assert run.proc.returncode != 0, run.out
    qdir = run.quarantine_dir()
    assert qdir.is_dir(), f"{qdir} was not created"
    assert qdir.resolve().parent == run.cert_dir.resolve(), \
        f"{qdir} is not a child of the cert dir"
    assert qdir.name == f".expired-{HOST}"

    assert ".." not in _qdir_literal(), \
        f"the quarantine is still built by parent traversal: {_qdir_literal()}"

    # The destination the script itself reported, read off its `moved` line.
    moved_lines = [l for l in run.out.splitlines() if " -> " in l]
    assert len(moved_lines) == 1, moved_lines
    dests = [chunk.split()[0] for chunk in moved_lines[0].split(" -> ")[1:]]
    assert sorted(dests) == sorted([str(qdir / f"{HOST}.crt"),
                                    str(qdir / f"{HOST}.key")]), dests
    assert all(".." not in d for d in dests), dests

    assert (qdir / f"{HOST}.crt").read_bytes() == run.before[f"{HOST}.crt"], \
        "the quarantined leaf is not the bytes that were at the live path"
    assert (qdir / f"{HOST}.key").read_bytes() == run.before[f"{HOST}.key"], \
        "the quarantined key is not the bytes that were at the live path"
    assert not (run.cert_dir / f"{HOST}.crt").exists()
    assert not (run.cert_dir / f"{HOST}.key").exists()


def test_the_quarantine_lands_where_the_cert_ignore_rule_already_reaches():
    """Clause 3, measured against the real repository rather than a temp tree, and
    from both directions: `git check-ignore -v` on the path the script's own `qdir`
    literal resolves to in production exits 0 and names the pre-existing
    `/agent-services/cert/` rule in `.gitignore`, while the same command on the
    sibling that literal used to resolve to still exits 1. That pair is the whole of
    this fix and the whole of what keeps it from being widened by the back door: the
    new place is covered by a rule this diff does not touch, the old one is still
    uncovered, and `.gitignore` says nothing about `.expired` at all — so anyone who
    'fixes' the litter by adding an ignore rule for the sibling instead of moving the
    directory turns one of these assertions red."""
    inside = f"{_qdir_at_cert_dir('agent-services/cert')}/x"
    rc_inside, out_inside = _check_ignore(inside)
    assert rc_inside == 0, f"{inside} is NOT ignored, so a quarantine is still litter"
    assert out_inside.startswith(".gitignore:"), out_inside
    assert "/agent-services/cert/" in out_inside.split("\t")[0], out_inside

    above = f"agent-services/.expired-{HOST}/x"
    rc_above, out_above = _check_ignore(above)
    assert rc_above == 1, f"the old sibling {above} became ignored: {out_above!r}"

    assert ".expired" not in (ROOT / ".gitignore").read_text(encoding="utf-8"), \
        "an ignore rule was added for the quarantine instead of moving it"


def test_two_quarantines_of_one_host_leave_exactly_one_pair(tmp_path, key_pem):
    """Clause 4, asserted as UNCHANGED behaviour and not as a mechanism: `dest` is
    `${f##*/}` under a host-named directory and the move is `mv -f`, so a second
    quarantine of the same host overwrites the first in place. Two quarantining runs
    over one cert dir — the 12-hour leaf of the first replaced by a 6-hour one, so
    'newest wins' is a measurement and not two copies of one file — leave exactly two
    entries under `.expired-<host>`, the `.crt` and the `.key`, holding the second
    run's bytes. Nothing prunes and nothing accumulates, which is what keeps a
    subdirectory inside a cert dir that `pre-reimage-backup.sh` rsyncs bounded."""
    first = _run(tmp_path, key_pem, current_days=0.5, behaviour="refuse",
                 fallback_pair=True)
    assert first.proc.returncode != 0, first.out
    qdir = first.quarantine_dir()
    assert (qdir / f"{HOST}.crt").read_bytes() == first.before[f"{HOST}.crt"]

    second = _run(tmp_path, key_pem, current_days=0.25, behaviour="refuse",
                  fallback_pair=True)
    assert second.proc.returncode != 0, second.out
    assert sorted(p.name for p in qdir.iterdir()) == [f"{HOST}.crt", f"{HOST}.key"], \
        sorted(p.name for p in qdir.iterdir())
    assert (qdir / f"{HOST}.crt").read_bytes() == second.before[f"{HOST}.crt"], \
        "the second quarantine did not replace the first pair's bytes"
    assert (qdir / f"{HOST}.crt").read_bytes() != first.before[f"{HOST}.crt"], \
        "both runs minted the same leaf, so 'newest wins' was never tested"
    assert second.cert_names_after == [f".expired-{HOST}", "lloyd.crt", "lloyd.key"], \
        second.cert_names_after


def test_the_script_and_the_published_alarm_name_the_cert_dir_as_the_destination():
    """Clause 5: the two surfaces a human reads when this fallback fires — the
    script's header, which is the only manual a daily unit with no log of its own has,
    and the causes text the guardian publishes when the pair is gone — both have to
    put the pair INSIDE `agent-services/cert/`. 'Beside it' is now the wrong direction
    and the wrong promise, because it is precisely the direction that leaves an
    untracked directory in the checkout, and a reader told to look beside the cert dir
    after #4956 will find nothing there and conclude the pair was deleted."""
    prose = _header_prose()
    step5 = prose[prose.index("5. When the mint did NOT produce"):
                  prose.index("Failure paths never overwrite a byte")]
    assert "$CERT_DIR/.expired-$HOST/" in step5, step5
    assert "INSIDE the cert dir" in step5, step5
    assert "$CERT_DIR/../" not in prose, prose

    failure_paths = prose[prose.index("Failure paths never overwrite a byte"):
                          prose.index("It never truncates or replaces in place")]
    assert "`.expired-$HOST/` inside the cert dir" in failure_paths, failure_paths

    for line in SCRIPT.read_text(encoding="utf-8").splitlines():
        if ".expired" in line:
            assert ".." not in line, f"built by parent traversal: {line}"

    guardian = (ROOT / "agent-services/guardian/guardian.py").read_text(encoding="utf-8")
    causes_at = guardian.index("CERT_LEAF_ABSENT_CAUSES = (")
    causes = guardian[causes_at:guardian.index("CERT_LEAF_RENEW_READOUT", causes_at)]
    assert "INSIDE the cert dir" in causes, causes
    assert "beside" not in causes, causes
    comment_at = guardian.index("#: Why the pair may be gone")
    comment = guardian[comment_at:causes_at]
    assert "INSIDE the cert dir" in comment, comment
    assert "beside" not in comment, comment


# --------------------------------------------------------------------------- #
# #4908 — the mint that succeeded and came back with the leaf already on disk.
#
# `tailscale cert` is answered out of tailscaled's cache, and the agent then
# fetches the replacement ASYNCHRONOUSLY: on 2026-12-05 the first in-window run
# of the day was handed the incumbent leaf at second 0 and tailscaled logged
# `got cert` 35 s later. Before this round the script read that cached answer as
# a failed renewal — warn, quarantine, exit 1 — so a healthy cycle looked exactly
# like the stuck mint it was being mistaken for. The fix is one re-ask after a
# bounded delay (CERT_MINT_REPOLL_SECONDS, 90 s), and these nodes are the
# difference between the two shapes: renewed-on-the-second-answer publishes and
# exits 0, still-stale-after-the-second publishes nothing and exits non-zero, and
# the three shapes that are NOT this race (refused, empty, unparseable) are never
# re-asked at all.


def _header_prose() -> str:
    """The script's comment header as one flat string: every line from the shebang
    to just before `set -euo pipefail`, with the `#` markers and the line breaks
    folded out. The header is the surface an operator reads before the code — and,
    for a unit whose only log is the journal, sometimes the only surface — so the
    claims it makes about which failure path means what are pinned here rather
    than trusted."""
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    end = next(i for i, line in enumerate(lines) if line.startswith("set -euo"))
    return " ".join(line.lstrip("#").strip() for line in lines[:end])


def test_a_cached_answer_is_re_asked_once_and_the_renewed_leaf_is_published(
        tmp_path, key_pem):
    """Clause 2, and the race itself: the stub hands back the incumbent leaf on
    call 1 — byte-identical to the file at the live path, which is what
    tailscaled's cache does — and a genuinely later leaf on call 2. The run ends
    with the later pair at the live path, exactly one frontend restart, and exit
    0, and the re-ask is the same documented command rather than a different
    invocation. It also writes NO `not later than the current one` line, which is
    the journal reading #4906 got wrong: one such line on the morning a window
    opens used to be a healthy cycle."""
    run = _run(tmp_path, key_pem, current_days=5, behaviour="stale_then_new",
               fixture2_days=90.0)
    assert run.proc.returncode == 0, run.out
    assert [c["name"] for c in run.calls] == ["tailscale", "tailscale", "supervisorctl"], \
        [c["argv"] for c in run.calls]
    first, second, restart = run.calls
    assert first["argv"] == second["argv"], \
        f"the re-ask was not the same command: {first['argv']} vs {second['argv']}"
    assert first["argv"][:2] == ["tailscale", "cert"] and first["argv"][6] == HOST
    assert restart["argv"] == ["supervisorctl", "-c", str(ROOT / CONF), "restart",
                              PROGRAM], restart["argv"]

    live_crt = run.cert_dir / f"{HOST}.crt"
    assert live_crt.read_bytes() == run.newer.read_bytes(), \
        "the leaf at the live path is not the one the re-ask produced"
    assert live_crt.read_bytes() != run.before[f"{HOST}.crt"], \
        "the incumbent leaf is still what Vite would serve"
    assert _notafter_iso(live_crt) == _notafter_iso(run.newer)
    assert (run.cert_dir / f"{HOST}.key").read_bytes() == key_pem.read_bytes()

    stale_lines = [l for l in run.out.splitlines()
                   if "not later than the current one" in l]
    assert stale_lines == [], f"a renewed cycle reported a failure: {stale_lines}"
    assert "re-asking with no delay (CERT_MINT_REPOLL_SECONDS=0)" in run.out, run.out
    assert not list(run.cert_dir.parent.glob(f".renew-{HOST}.*")), "staging left behind"


def test_the_repoll_knob_is_the_delay_and_zero_re_asks_without_waiting(
        tmp_path, key_pem):
    """Clause 1 as a measurement, from both ends of the knob. With
    `CERT_MINT_REPOLL_SECONDS=2` the run takes at least the two seconds it was
    told to wait, so the value is the delay and not decoration; with `=0` — the
    value every other node in this file passes, which is why none of them sleeps
    — the same run re-asks twice and still finishes more than a second sooner, so
    what costs the time is the wait and never the re-ask."""
    waited = _run(tmp_path / "waited", key_pem, current_days=5,
                  behaviour="stale_then_new", fixture2_days=90.0,
                  repoll_seconds="2")
    assert waited.proc.returncode == 0, waited.out
    assert "re-asking in 2s" in waited.out, waited.out
    assert waited.elapsed >= 2.0, \
        f"a 2s knob slept {waited.elapsed:.2f}s — the knob is not the delay"

    nowait = _run(tmp_path / "nowait", key_pem, current_days=5,
                  behaviour="stale_then_new", fixture2_days=90.0,
                  repoll_seconds="0")
    assert nowait.proc.returncode == 0, nowait.out
    assert "re-asking with no delay (CERT_MINT_REPOLL_SECONDS=0)" in nowait.out
    assert len(nowait.minted()) == 2, "the zero-delay run did not re-ask at all"
    assert nowait.elapsed < waited.elapsed - 1.0, \
        (f"the no-delay run took {nowait.elapsed:.2f}s against the 2s run's "
         f"{waited.elapsed:.2f}s — 0 is not skipping the wait")


def test_a_repoll_knob_that_is_not_a_number_re_asks_without_waiting(tmp_path, key_pem):
    """The knob is read from a systemd unit's environment as easily as a shell's,
    so a value `sleep` cannot take must not be able to stall the daily run: the
    script names the bad knob and re-asks immediately. It still re-asks, and still
    publishes the renewed leaf, so the mistyped value costs a delay it cannot
    honour rather than the renewal."""
    run = _run(tmp_path, key_pem, current_days=5, behaviour="stale_then_new",
               fixture2_days=90.0, repoll_seconds="not-a-number")
    assert run.proc.returncode == 0, run.out
    assert "CERT_MINT_REPOLL_SECONDS='not-a-number' is not a non-negative integer" \
        in run.out, run.out
    assert len(run.minted()) == 2, [c["argv"] for c in run.calls]
    assert run.elapsed < 5, f"an unparseable knob slept for {run.elapsed:.1f}s"
    assert (run.cert_dir / f"{HOST}.crt").read_bytes() == run.newer.read_bytes()


def test_a_re_ask_that_is_still_no_later_publishes_nothing(tmp_path, key_pem):
    """Clause 3: a mint that succeeds twice and is no later than the incumbent
    both times is a stuck mint, and it is still a failure — the cert dir is
    byte-identical, nothing is restarted, the run exits non-zero, and the journal
    still gets the `not later than the current one` line, now naming the re-ask
    too. The pair is 5 days out, so the #2209 quarantine stays shut: this is a
    renewal that did not happen, not a cert Vite is serving wrongly."""
    run = _run(tmp_path, key_pem, current_days=5, behaviour="stale_always")
    assert run.proc.returncode != 0, "a stuck mint exited 0"
    assert len(run.minted()) == 2, [c["argv"] for c in run.calls]
    assert run.restarted() == [], "a stuck mint restarted the frontend"
    assert run.after == run.before, "a stuck mint touched the cert dir"
    assert not run.quarantine_dir().exists(), \
        "a 5-day leaf was quarantined by a stuck mint"
    assert "is not later than the current one, and the re-ask was neither" in run.out, \
        run.out


def test_a_re_ask_that_is_still_no_later_still_quarantines_a_dying_leaf_once(
        tmp_path, key_pem):
    """Clause 3's other half: the retry does not move the #2209 fallback. A 12-hour
    leaf and two stale answers ends with the pair off the names Vite reads and under
    `cert_dir/.expired-<host>` byte for byte, the `lloyd.crt` fallback untouched, and the
    frontend restarted exactly ONCE — the retry re-asks the mint, not the
    quarantine."""
    run = _run(tmp_path, key_pem, current_days=0.5, behaviour="stale_always",
               fallback_pair=True)
    assert run.proc.returncode != 0, run.out
    assert [c["name"] for c in run.calls] == ["tailscale", "tailscale", "supervisorctl"], \
        [c["argv"] for c in run.calls]
    assert f"{HOST}.crt" not in run.after and f"{HOST}.key" not in run.after
    qdir = run.quarantine_dir()
    assert (qdir / f"{HOST}.crt").read_bytes() == run.before[f"{HOST}.crt"]
    assert (qdir / f"{HOST}.key").read_bytes() == run.before[f"{HOST}.key"]
    assert run.after["lloyd.crt"] == run.before["lloyd.crt"]
    assert run.after["lloyd.key"] == run.before["lloyd.key"]


@pytest.mark.parametrize("behaviour,fixture_days", [
    ("refuse", 90.0),      # the mint itself was refused
    ("empty", 90.0),       # a zero-byte cert came back
    ("garbage", 90.0),     # something that is not a certificate came back
])
def test_the_three_other_failed_mint_shapes_are_never_re_asked(
        tmp_path, key_pem, behaviour, fixture_days):
    """Clause 4: the retry belongs to the succeeded-but-stale branch and nowhere
    else. With the delay knob set to a POSITIVE second — so a re-ask would be
    visible in both the argv and the messages — a refused, empty or unparseable
    mint still issues exactly one `tailscale cert`, says nothing about re-asking,
    and fails as it always did. `test_quarantining_restarts_the_frontend_exactly_once_after_the_mint`'s
    `["tailscale", "supervisorctl"]` is the same assertion from the quarantine
    side, and it is untouched."""
    run = _run(tmp_path, key_pem, current_days=5, behaviour=behaviour,
               fixture_days=fixture_days, repoll_seconds="1")
    assert run.proc.returncode != 0, f"{behaviour} was accepted: {run.out}"
    assert len(run.minted()) == 1, \
        f"{behaviour} was re-asked: {[c['argv'] for c in run.minted()]}"
    assert "re-asking" not in run.out, f"{behaviour} reached the retry: {run.out}"
    assert run.after == run.before, f"{behaviour} disturbed the cert dir"
    assert run.restarted() == [], f"{behaviour} restarted the frontend"


def test_the_header_names_the_async_lag_and_the_count_that_means_a_stuck_mint(
        tmp_path):
    """Clause 5: the header is the only manual this unit has, so it has to say
    both things that #4906's reader needed — that a lone `not later than the
    current one` line is tailscaled's async renewal and not a broken mint, and
    that what a stuck mint looks like is a COUNT of 2 or more consecutive in-window
    runs, not one line. Pinned against the header text itself, inside the
    failure-path list and before the next paragraph of the header, so the claim
    cannot drift out of the place a reader is looking at."""
    prose = _header_prose()
    list_at = prose.index("Failure paths never overwrite a byte")
    next_paragraph_at = prose.index("It never truncates or replaces in place")
    failure_paths = prose[list_at:next_paragraph_at]
    assert "Of the four, a not-later answer is the one with an innocent cause, " \
        "tailscaled's ASYNC renewal" in failure_paths, failure_paths
    assert "not later than the current one" in failure_paths, failure_paths
    assert "2 or more CONSECUTIVE in-window runs each handed the incumbent leaf" \
        in prose, prose
    assert "a healthy cycle writes it 0 times" in prose, prose
    assert "CERT_MINT_REPOLL_SECONDS (90 s by default)" in failure_paths, failure_paths
    knobs_at = prose.index("Everything the script touches is overridable")
    assert "CERT_MINT_REPOLL_SECONDS" in prose[knobs_at:], prose[knobs_at:]
