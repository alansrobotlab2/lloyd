"""Client for talking to supervisord over its Unix socket.

Provides the XML-RPC transport that speaks the abstract HTTP-over-AF_UNIX
protocol supervisord uses, plus a handful of read-side helpers that
services routes use to project process state into the UI.

Two things here are load-bearing for the self-modification loop and are
easy to get wrong:

  * **Names must be group-qualified.** `lloyd-backend`, `lloyd-frontend` and
    `lloyd-mcp` live in supervisord group `lloyd-mc` (see
    `agent-services/supervisor/conf.d/lloyd-mc.conf`). supervisord's XML-RPC
    name resolution requires `lloyd-mc:lloyd-backend` for those; passing the
    bare name returns `Fault 10 BAD_NAME`. Before 2026-09-06 every write call
    here used bare names, so `POST /api/services/action` had been returning
    HTTP 500 for all three Lloyd services. `qualify()` is the fix, and it
    derives the group from supervisord's own `group` field rather than
    hardcoding it, so a conf.d regrouping cannot silently break it again.

  * **An unreachable supervisord is not an empty supervisord.** `_supervisor_all`
    used to swallow every exception and return `{}`, which made "the socket is
    gone" indistinguishable from "no processes are configured". Those have
    opposite remediations, so it now raises `SupervisordUnreachable` and
    callers that genuinely want the lenient behavior catch it.
"""

import configparser
import os
import time
import xmlrpc.client as _xmlrpc
import http.client as _http
import socket as _socket
from pathlib import Path


# Overridable so a canary can be pointed at a throwaway supervisord (or at a
# path that does not exist, which is how `_sync_llm_slots` is kept
# from reaching the live socket during a gate run).
_SUPERVISOR_SOCK = os.environ.get("LLOYD_SUPERVISOR_SOCK", "/tmp/agent-supervisor.sock")

# service_id → (display_name, port_or_None)
#
# THIS IS THE FULL REGISTRY, including slots that are switched off. Read it
# through `infra_services()` / `lloyd_services()` below, which drop the slots
# config.yaml has disabled — a raw read reports a deliberately-stopped engine
# as a stopped service forever.
_INFRA_SERVICES = {
    "agent-llm-primary":    ("LLM Primary",     8096),
    "agent-llm-secondary":  ("LLM Secondary",   8091),
    # djev serves vLLM on 8010 and the structured decision API on 8011, and
    # 8011 is the health signal: start-djev.sh only launches it after vLLM
    # answers /health, so an open 8011 implies both are up, while an open 8010
    # during the ~2 minute cold boot does not.
    "agent-djev":           ("djev (DiffusionGemma)", 8011),
    "agent-qmd-daemon":     ("QMD Daemon",      8181),
    "agent-qmd-watcher":    ("QMD Watcher",     None),
    # The TTS voice speaks through (vLLM-Omni, :8093). Was the vendored `agent-tts`
    # until 2026-11-10, a month after it stopped speaking anything; retired then.
    "agent-tts-omni":       ("TTS",             8093),
    "agent-livekit-server": ("LiveKit Server",  7880),
    "lloyd-agent-worker":   ("Voice Worker",    None),
}

_LLOYD_SERVICES = {
    "lloyd-backend":    ("Lloyd Backend",  8080),
    "lloyd-frontend":   ("Lloyd Frontend", 5173),
    "lloyd-mcp":        ("Lloyd MCP",      8500),
}

#: service_id → the model alias whose endpoint this row's port must follow. Only
#: these two rows are model engines, and each row tracks ITS OWN alias — read
#: directly, not through `model.default` and not through `resolve_model_alias`,
#: because `models.primary.base_url` is the source of truth for the primary
#: whether or not it is the default, and the secondary keeps its own port even
#: while `secondary_enabled: false` hides the row (`app/llm_slots.py`).
_MODEL_ROW_ALIASES = {
    "agent-llm-primary": "primary",
    "agent-llm-secondary": "secondary",
}

#: Where a row's port came from, recorded by `_model_row_port` on every call so a
#: surface can say "8096, and that is the fallback, not config". A module-level
#: marker rather than a third tuple slot because five callers unpack
#: `(display, port)` as a 2-tuple — `app/routers/mc_ui.py`, `app/routers/services.py`
#: twice, `app/routers/dashboard.py` and `workers/service_probe.py` — and widening
#: the value to carry provenance would break all five to inform one.
_MODEL_PORT_SOURCES: dict[str, str] = {}

#: Names the fallback answer as such, the way `app/config.py` names its own
#: (`DEFAULT_MODEL_BASE_URL_FALLBACK_KEY`). Same reason: an alert that says
#: "not serving :8096" has to be able to say whether 8096 is where the engine
#: lives or just where this file was written.
MODEL_PORT_FALLBACK_SOURCE = "app/supervisor_client.py fallback literal (config unreadable)"


def _model_row_port(service_id: str, display: str, literal_port):
    """The port for one model row: config's endpoint if it has one, else the literal.

    Resolved at CALL time, not once at import, for the same reason `llm_slots.visible`
    filters at read time — the registry is a module-level constant and a port move is
    a config edit plus a restart of whatever reads it. The two model rows are the only
    rows whose port another module already derives: `workers/service_probe.py` ticks a
    streak off this table while `workers/sources/scheduled_task.py` re-derives the
    dispatch gate's probe URL from `models.<alias>.base_url`, so after a move the gate
    answers on the new port while the probe holds a streak on the old one that can
    never end — a false 'not serving :8096 closed' at the 30-minute grace, the row in
    `mc_ui`'s `unhealthy_services` on every poll, and an elapsed figure from the dead
    streak that pages on the first blip of the live port (#1684's owed-check, which
    ruled this registry as the second owner). One config value now moves both.
    """
    alias = _MODEL_ROW_ALIASES.get(service_id)
    if alias is None:
        return (display, literal_port)
    try:
        from app.config import _get_model_cfg
        cfg = _get_model_cfg(alias) or {}
        endpoint = cfg.get("base_url") or (cfg.get("env") or {}).get("ANTHROPIC_BASE_URL")
    except Exception:
        endpoint = None
    port = _port_of(endpoint) if endpoint else None
    if port is None:
        _MODEL_PORT_SOURCES[service_id] = MODEL_PORT_FALLBACK_SOURCE
        return (display, literal_port)
    _MODEL_PORT_SOURCES[service_id] = f"models.{alias}.base_url"
    return (display, port)


def _port_of(endpoint) -> int | None:
    """Port from a base URL string, or None if it does not state one.

    Deliberately narrow: this answers "which port does the registry probe", not "is
    this a sane URL". Anything unparseable lands on the fallback with the source
    marker set, which is the answer a caller can act on.
    """
    try:
        text = str(endpoint)
        body = text.split("://", 1)[-1].split("/", 1)[0]
        host, _, tail = body.rpartition(":")
        if ":" in body and tail.isdigit():
            return int(tail)
        return None
    except Exception:
        return None


def model_port_source(service_id: str) -> str | None:
    """Provenance of the last port this module answered for a model row.

    `MODEL_PORT_FALLBACK_SOURCE` means the row printed its literal because config had
    no endpoint for that alias; anything else names the config key. None for a row
    that has not been asked for, and for a non-model row, which has no derivation to
    have come from anywhere but the table.
    """
    return _MODEL_PORT_SOURCES.get(service_id)


def infra_services() -> dict:
    """`_INFRA_SERVICES` minus the LLM slots config.yaml has switched off.

    Every surface that LISTS, COUNTS or AUDITS services goes through this.
    `app/llm_slots.py` says why there is one definition rather than six.

    The two model rows carry their port from config (`_model_row_port`), so the probe
    that counts an outage and the gate that pauses dispatch on it cannot be looking at
    different ports. The value stays a `(display, port)` 2-tuple either way;
    `model_port_source()` is how a caller learns which one it got.
    """
    from app import llm_slots

    visible = llm_slots.visible(_INFRA_SERVICES)
    return {sid: _model_row_port(sid, display, port)
            for sid, (display, port) in visible.items()}


def lloyd_services() -> dict:
    """The lloyd process table. Nothing in it is optional today, but callers
    pair it with `infra_services()` and should not have to know which of the
    two can hide a row."""
    from app import llm_slots

    return llm_slots.visible(_LLOYD_SERVICES)


def all_services() -> dict:
    """Both tables, filtered — what a caller may act on or report."""
    return {**infra_services(), **lloyd_services()}

# Fallback used only when supervisord cannot be reached to ask. Kept in sync
# with conf.d/lloyd-mc.conf by `tests/test_supervisor_client.py`.
_FALLBACK_GROUPS = {
    "lloyd-backend":  "lloyd-mc",
    "lloyd-frontend": "lloyd-mc",
    "lloyd-mcp":      "lloyd-mc",
}


class SupervisordUnreachable(RuntimeError):
    """The supervisord socket could not be reached or spoke gibberish.

    Distinct from "supervisord answered and has no processes" — that returns
    an empty dict. A watchdog must tell these apart: the first is remediated
    by restarting supervisord, the second by starting programs.
    """


class _UnixSocketHTTPConn(_http.HTTPConnection):
    def __init__(self, sock_path: str):
        super().__init__("localhost")
        self._sock_path = sock_path
    def connect(self):
        self.sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        self.sock.connect(self._sock_path)


class _UnixSocketTransport(_xmlrpc.Transport):
    def __init__(self, sock_path: str):
        super().__init__()
        self._sock_path = sock_path
    def make_connection(self, host):
        return _UnixSocketHTTPConn(self._sock_path)


def _supervisor_proxy() -> _xmlrpc.ServerProxy:
    """Return an XML-RPC proxy talking to supervisord over its Unix socket."""
    return _xmlrpc.ServerProxy("http://localhost/RPC2", transport=_UnixSocketTransport(_SUPERVISOR_SOCK))


def _supervisor_all() -> dict:
    """Return {program_name: process_info_dict} from supervisord.

    Raises `SupervisordUnreachable` if the socket cannot be reached. An
    answering supervisord with no programs returns `{}`.
    """
    try:
        procs = _supervisor_proxy().supervisor.getAllProcessInfo()
    except Exception as exc:
        raise SupervisordUnreachable(str(exc)) from exc
    return {p["name"]: p for p in procs}


def _supervisor_all_lenient() -> dict:
    """`_supervisor_all` with the pre-2026-09 behavior: {} on any failure.

    For UI routes, where "cannot reach supervisord" and "nothing configured"
    render the same way anyway.
    """
    try:
        return _supervisor_all()
    except SupervisordUnreachable:
        return {}


def _group_map() -> dict[str, str]:
    """{program_name: group_name} as supervisord itself reports it."""
    try:
        procs = _supervisor_proxy().supervisor.getAllProcessInfo()
    except Exception:
        return dict(_FALLBACK_GROUPS)
    out = {}
    for p in procs:
        name, group = p.get("name"), p.get("group")
        if name and group:
            out[name] = group
    return out or dict(_FALLBACK_GROUPS)


def qualify(name: str) -> str:
    """Return the group-qualified supervisord name for `name`.

    `lloyd-backend` → `lloyd-mc:lloyd-backend`; `agent-llm-secondary`
    (ungrouped, i.e. its group equals its name) is returned unchanged. An
    already-qualified name passes straight through.
    """
    if not name or ":" in name:
        return name
    group = _group_map().get(name) or _FALLBACK_GROUPS.get(name)
    if not group or group == name:
        return name
    return f"{group}:{name}"


def process_info(name: str) -> dict:
    """getProcessInfo for `name`, qualifying it first. Raises on failure."""
    try:
        return _supervisor_proxy().supervisor.getProcessInfo(qualify(name))
    except _xmlrpc.Fault:
        raise
    except Exception as exc:
        raise SupervisordUnreachable(str(exc)) from exc


def _port_open(port: int) -> bool:
    for host in ("127.0.0.1", "::1"):
        try:
            with _socket.create_connection((host, port), timeout=0.3):
                return True
        except Exception:
            pass
    return False


def _sup_state(proc: dict | None) -> tuple[str, str]:
    """Return (activeState, subState) from a supervisord process dict."""
    if not proc:
        return "unknown", "unknown"
    state = proc.get("statename", "UNKNOWN").lower()
    if state == "running":
        return "active", "running"
    if state in ("stopped", "exited"):
        return "inactive", state
    if state == "fatal":
        return "failed", "fatal"
    return "unknown", state


def _health(active: str, port_healthy: bool | None) -> str:
    """Project (supervisord state, port probe) into a UI health string.

    NOTE: port-open deliberately wins over supervisord state here, because for
    the Services page a process whose port answers is useful regardless of what
    supervisord thinks. That inversion makes this function **unsuitable for a
    watchdog** — a FATAL backend whose port is still held by a zombie reads
    "healthy". `agent-services/guardian/detect.py` implements its own predicate
    and asserts the divergence in `tests/test_guardian_predicates.py`.
    """
    if port_healthy is True:
        return "healthy"
    if active != "active":
        return "stopped"
    if port_healthy is False:
        return "degraded"
    return "healthy"


def _read_log_tail(log_path: str, lines: int = 50) -> list[str]:
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            return f.readlines()[-lines:]
    except Exception:
        return []


# supervisord fault codes we want to treat as no-ops (idempotent calls).
# 60 ALREADY_STARTED, 70 NOT_RUNNING, 80 SUCCESS
_FAULT_ALREADY_STARTED = 60
_FAULT_NOT_RUNNING = 70


# ---------------------------------------------------------------- startup budget --
#
# How long a restart waits for a program to reach RUNNING. This used to be the
# single `start_timeout: float = 90.0` default on `restart_process`, which no caller
# overrode — so every program whose conf declares a longer boot was reported as a
# FAILED restart while it was booting normally. `agent-llm-primary` (startsecs=900)
# has been in that state for months, and #5227's move of `agent-llm-secondary` onto a
# vLLM engine (startsecs=180) extended the defect to a second engine:
# `app/routers/services.py` turns the timeout string into an HTTP 500 on Mission
# Control's restart button, and `scripts/automod/promote.py::_restart_program` reads
# it as a failed restart leg. Neither passes a timeout, and
# `tests/test_supervisor_client.py` now refuses either ever doing so again.
#
# The deadline therefore comes from the conf, the same file supervisord reads, so
# there is one number rather than two that can disagree. `app/harness/` already reads
# conf.d this way for the same reason (`supply_chain_inventory.SCOPE_FILES`,
# `service_control._LAUNCHERS`).

#: The programs' own definitions, beside the `supervisord.conf` that includes them.
#: Resolved from this module's location, so a round's worktree and the candidate venv
#: read their own confs and not the live checkout's.
_CONF_D = Path(__file__).resolve().parent.parent / "agent-services" / "supervisor" / "conf.d"

#: Floor for a program whose conf sets no threshold, or none readable: the old
#: hard-coded default, kept so an ordinary 5 s service still fails fast.
DEFAULT_START_TIMEOUT_S = 90.0

#: Added to a conf's `startsecs` before a wait is called a failure. The threshold is
#: when supervisord calls the process RUNNING; a boot that lands *exactly* on it
#: still needs a poll cycle to be observed, and `start_process(wait=False)` plus the
#: stop leg's own SIGKILL path sit in front of this wait.
STARTSECS_MARGIN_S = 60.0


def conf_startsecs(name: str) -> float | None:
    """The `startsecs` the program's own conf declares, or None if unreadable.

    Read with `configparser` rather than a line regex, matching
    `tests/test_supervisor_client.py`: a `;` comment beside the value is legal
    supervisord and a regex sees it as the value. Returns None — not 0 — when the
    conf, the key or the number is missing, so an unreadable conf falls back to
    `DEFAULT_START_TIMEOUT_S` instead of collapsing the wait to nothing.
    """
    conf = _CONF_D / f"{name.split(':')[-1]}.conf"
    try:
        cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
        cp.read(conf)
        return float(cp[f"program:{conf.stem}"]["startsecs"])
    except Exception:
        return None


def start_deadline(name: str) -> float:
    """Seconds `restart_process` should wait for `name` to reach RUNNING."""
    declared = conf_startsecs(name)
    if declared is None:
        return DEFAULT_START_TIMEOUT_S
    return max(DEFAULT_START_TIMEOUT_S, declared + STARTSECS_MARGIN_S)


def start_process(name: str, wait: bool = False) -> tuple[bool, str]:
    """Start a supervisord-managed process by name. Idempotent.

    Returns (ok, message). ok=True if the process is running (or was already).
    """
    try:
        _supervisor_proxy().supervisor.startProcess(qualify(name), wait)
        return True, "started"
    except _xmlrpc.Fault as fault:
        if fault.faultCode == _FAULT_ALREADY_STARTED:
            return True, "already running"
        return False, f"fault {fault.faultCode}: {fault.faultString}"
    except Exception as exc:
        return False, f"error: {exc}"


def stop_process(name: str, wait: bool = False) -> tuple[bool, str]:
    """Stop a supervisord-managed process by name. Idempotent.

    Returns (ok, message). ok=True if the process is stopped (or was already).
    """
    try:
        _supervisor_proxy().supervisor.stopProcess(qualify(name), wait)
        return True, "stopped"
    except _xmlrpc.Fault as fault:
        if fault.faultCode == _FAULT_NOT_RUNNING:
            return True, "already stopped"
        return False, f"fault {fault.faultCode}: {fault.faultString}"
    except Exception as exc:
        return False, f"error: {exc}"


_STOPPED_STATES = {"STOPPED", "EXITED", "FATAL"}


def restart_process(
    name: str,
    *,
    stop_timeout: float = 25.0,
    start_timeout: float | None = None,
    poll_interval: float = 0.5,
) -> tuple[bool, str]:
    """Stop then start a process, polling rather than blocking on supervisord.

    `wait=False` on both legs is deliberate. `lloyd-backend` may carry a large
    `startsecs`, and a blocking `startProcess` would leave the caller (and any
    watchdog sharing its thread) blind for that whole window. We poll
    `getProcessInfo` instead, which is also how `agent-llm-primary.conf`
    advises handling its 300s `startsecs`.

    `start_timeout=None` — what both shipped callers pass — takes the wait from
    the program's own conf via `start_deadline()`. A fixed default here is the
    bug #5227 is about: at 90 s, restarting either model engine reported
    "did not reach RUNNING within 90.0s" over a boot that was proceeding, and
    `app/routers/services.py` answers that with HTTP 500 while
    `scripts/automod/promote.py` books a failed restart leg. Pass a number to
    override the derivation.

    If the process has not reached a stopped state by `stop_timeout` we SIGKILL
    its pid directly — `lloyd-backend.conf` sets `stopwaitsecs=15`, so a hung
    shutdown is a real possibility and leaving it half-stopped would wedge the
    restart. Returns (ok, message).
    """
    qualified = qualify(name)
    if start_timeout is None:
        start_timeout = start_deadline(name)

    stop_process(name, wait=False)
    deadline = time.monotonic() + stop_timeout
    while time.monotonic() < deadline:
        try:
            info = process_info(name)
        except Exception:
            break
        if info.get("statename", "").upper() in _STOPPED_STATES:
            break
        time.sleep(poll_interval)
    else:
        # Still not stopped. Kill the pid supervisord reported.
        try:
            info = process_info(name)
            pid = int(info.get("pid") or 0)
            if pid > 0:
                os.kill(pid, 9)
        except Exception:
            pass
        time.sleep(poll_interval)

    ok, msg = start_process(name, wait=False)
    if not ok:
        return False, f"start failed: {msg}"

    deadline = time.monotonic() + start_timeout
    last = "?"
    while time.monotonic() < deadline:
        try:
            info = process_info(name)
        except Exception as exc:
            return False, f"cannot read state after start: {exc}"
        last = info.get("statename", "?").upper()
        if last == "RUNNING":
            return True, f"restarted {qualified}"
        if last == "FATAL":
            return False, f"{qualified} entered FATAL: {info.get('spawnerr') or ''}".strip()
        time.sleep(poll_interval)
    return False, f"{qualified} did not reach RUNNING within {start_timeout}s (last={last})"
