"""#628 — destination-scoped network egress: telemetry first, then a default-deny policy.

Lloyd had no destination concept anywhere on its outbound path. `http_fetch` and
`http_request` checked only whether a host was *private* (`http_tools.py:395`,
`:494`), `browser.py:210` mirrored that, `http_search` never received a host at
all, and nothing recorded where a call went: the live queue DB held
`authority_grants grant_dispatch queue runs tool_effects watermarks` and no
destination, the dashboard's eleven sections held no network figure. Every scope
— chat, worker, autonomy task, bench trial — could reach any public host,
permanently. That is the gap #590's EchoLeak fixture describes as "exfiltration
through a legitimate egress path, no dangerous-looking tool involved" and #582's
Risks section names as "a read-only mount stops writes, not exfiltration".

Two layers, deliberately sequenced, because the second one without the first is
guessing at a blast radius:

1. **Telemetry (on by default).** Every call through the four egress tools
   writes one row: the destination as `scheme://host`, the calling scope, and
   the decision. That table is the reviewable inventory the item's step 2 asks
   for; nobody can pick a policy shape without it.
2. **Policy (flag `harness.egress_policy.enforce`, default off).** Default-deny
   against `harness.egress_policy.allow` plus live destination grants. A denial
   renders the exact row that would authorize the call, so the human's answer is
   a batched mint, not a popup on a live run.

What this is NOT, stated here because presenting it wrongly is the failure the
source talk criticises ("either you're approving a bunch of stuff or you're
hoping your auto approval flow is configured properly"): **this is not a
sandbox.** It covers the paths the agent is *given* — which is where an
injection actually lands — and not a subprocess that opens its own socket.
Env-var proxying is advisory. The substrate half (network namespace +
proxy-only route) is #582's step-2 spike and lands behind this, not inside it.

Rules that are not obvious
--------------------------
* **The private/loopback floor is never reopened by the allow-list.** An entry
  naming `127.0.0.1` denies: the floor is evaluated first and a grant cannot
  cover a destination the floor refuses. `http_request` keeps its deliberate
  loopback allowance (it is how the box drives its own services) and that
  allowance is not destination-gated either — refusing loopback there would
  break the sanctioned local-service lane, which is not what #628 asked for.
* **`browser_navigate`'s loopback exemption is a non-enforcing convenience.**
  The browser tab reaches Lloyd's own UI on `127.0.0.1:8080` by design
  (`navigate_from_ui`, pinned by `tests/test_browser_panel.py`). Under an
  enforced policy that exemption closes for the *agent's* tool lane, and only
  there: the URL bar is a human typing, and a person is never refused.
* **An attended scope is never refused.** Enforcement that stops a human from
  fetching the page they asked for would be answered by turning enforcement
  off, so it enforces nothing. An attended call to an unknown destination
  still records `grant-required` — that is what tells a reviewer what
  enforcement *would* have denied — but it proceeds.
* **Attended is the session's platform, not the presence of a scope.**
  `run_prompt_on_primary` turns carry no session and no effect scope at all;
  treating an empty scope as attended would exempt the most unattended class on
  the box. Same three-layer reading `agent_mcp/builtin_grants.py` uses for the
  mint path.
* **The grant scope is derived from the queue row, not guessed from the effect
  scope.** `effect_scope` is `item:<source>:<item id>` — the item id is the
  unit a retry re-runs, which is right for idempotency and useless for
  authority: a grant keyed to it dies with one queue row. `grant_scope` is
  `autonomy-task:<task_id>` or `worker:<source>` and survives every future run
  of the same job. The aggregator gets it by reading the claimed row's payload
  out of the same WAL file it already writes `tool_effects` to, and one
  definition of the mapping lives in `app.harness.policy.grant_scope_for_source`
  — the same function `workers.pool.grant_scope_for` delegates to, so the two
  processes cannot disagree about whose authority a turn is borrowing.
* **Telemetry fails open; the policy fails closed.** A ledger that cannot write
  must not brick a fetch (`_tool_effects`' rule, same reason). A grant store
  that cannot be read during enforcement is a denial, matching
  `check_grants`' "unreadable store" behaviour: a check that cannot see cannot
  allow.
* **Telemetry rows are the measurement, so they outlive the policy.** Retention
  is 90 days against the item's 7-day window; a policy decision reviewed on
  day 8 must still be able to see the week it came from.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("lloyd-egress")

TABLE = "egress_events"

#: The four tools this item pins. Anything else that reaches the network
#: (Bash + curl, a subprocess, a pip install) is out of this change's scope:
#: recording *those* is the Bash-namespace half (#582 step 2), not this one.
EGRESS_TOOLS = frozenset({
    "http_fetch", "http_request", "http_search", "browser_navigate",
})

#: The backend `http_search` actually queries. `ddgs` 9.14.0's ddg text engine
#: posts to `https://html.duckduckgo.com/html/` (see
#: `ddgs/engines/duckduckgo.py`); it is recorded under that literal host because
#: `http_search` takes no url argument and a destination has to be *named* for a
#: grant to cover it. A redirect to a result's own host is a separate call, made
#: by `http_fetch`, and gets its own row and its own decision.
SEARCH_BACKEND_HOST = "html.duckduckgo.com"

DECISION_ALLOW = "allow"
DECISION_DENY = "deny"
DECISION_GRANT = "grant-required"

#: The `reason` tag `guard` writes for `http_request`'s sanctioned local-service lane
#: (`loopback_ok`). It is a constant because `_flip_counts` has to recognise that lane
#: afterwards — it is the only witness that the row was allowed by the allowance rather
#: than by the list — and a tag spelled twice is a lane that stops being recognisable
#: the day one of the two spellings is edited.
_LOOPBACK_ALLOWANCE = "loopback allowance"

#: The one spelling of "this figure counts the four guarded tools, in this window".
#: Every headline number in `network_report` and `_flip_counts` uses it, and it is a
#: constant for the reason `_LOOPBACK_ALLOWANCE` is: a predicate spelled six times is
#: a predicate one of which will be edited alone, and the figure that then quietly
#: includes a second arm is the one an `enforce` decision gets taken on. Takes two
#: bind parameters in this order: the window's `since`, then `VIA_TOOL`.
_SINCE_TOOL = "at>=? AND via=?"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS egress_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  at            TEXT NOT NULL,
  tool          TEXT NOT NULL,
  destination   TEXT NOT NULL,
  host          TEXT NOT NULL,
  decision      TEXT NOT NULL,
  scope         TEXT NOT NULL DEFAULT '',
  session_id    TEXT NOT NULL DEFAULT '',
  worker_source TEXT NOT NULL DEFAULT '',
  task_id       TEXT NOT NULL DEFAULT '',
  reason        TEXT NOT NULL DEFAULT '',
  -- #3846: which credential, if any, the gate swapped into this call, and whether
  -- it did. Empty means the call carried no vaulted placeholder. The value is never
  -- stored — only the name — so this table stays safe to read from a dashboard.
  credentials   TEXT NOT NULL DEFAULT '',
  -- #4044: which instrument observed the row. 'tool' is a call through one of the
  -- four guarded tools, where the destination was in the tool's own arguments;
  -- 'bash_proxy' is a destination a Bash child reached out-of-trace, observed by the
  -- recording proxy. The split exists because the two arms have different coverage
  -- (an env-var proxy is advisory — see VIA_BASH_PROXY's note) and an arming
  -- decision read off a blended count would silently carry one arm's blind spot into
  -- the other arm's figure. Every pre-#4044 row is a tool row, so the default is the
  -- answer for the whole existing table.
  via           TEXT NOT NULL DEFAULT 'tool'
);
CREATE INDEX IF NOT EXISTS egress_events_at_idx ON egress_events(at);
CREATE INDEX IF NOT EXISTS egress_events_host_idx ON egress_events(host, at);
CREATE INDEX IF NOT EXISTS egress_events_scope_idx ON egress_events(scope, at);
"""

#: Columns to add to a table that already exists. `CREATE TABLE IF NOT EXISTS` is a
#: no-op on an existing table, so on the live store — which has 1478 rows today —
#: the schema string alone would never create this column, and the INSERT would
#: fail into `_record`'s fail-open branch and lose EVERY row while still returning a
#: clean Decision. A new column therefore needs an entry here as well as one above.
_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("credentials", "ALTER TABLE egress_events ADD COLUMN credentials"
                    " TEXT NOT NULL DEFAULT ''"),
    # #4044: the live store has thousands of rows and no `via`, and every one of them
    # was written by a guarded tool call. The default is therefore both the back-fill
    # and the answer for the existing population — which is why the figure in
    # `network_report` can keep saying "the four tools" after the ALTER without a
    # separate UPDATE pass.
    ("via", "ALTER TABLE egress_events ADD COLUMN via TEXT NOT NULL DEFAULT 'tool'"),
)

#: The `via` value for a row observed on a call through one of `EGRESS_TOOLS`: the
#: destination was in the tool's own arguments and `guard` saw it.
VIA_TOOL = "tool"

#: The `via` value for a destination observed on the Bash child's path (#4044). This
#: arm is NOT a boundary and must never be described as one: it works by putting a
#: loopback proxy in the child's environment, and an env-var proxy is advisory — curl,
#: wget, requests/httpx, pip, yt-dlp and git-over-https honour it, while Node's native
#: fetch, Go binaries and a raw TCP or SSH connect do not. So a quiet table means "no
#: client that reads these variables reached anything", not "the child contacted
#: nothing". And the arm refuses nothing by construction: its one decision value is
#: `DECISION_ALLOW`, whatever `enforce` says, because the same injection that makes a
#: destination visible also makes the recorder a failure point on every unattended
#: command that runs curl, and a recording arm that can break a run is an outage
#: nobody asked for.
VIA_BASH_PROXY = "bash_proxy"


_DEFAULTS = {
    "telemetry": True,
    "enforce": False,
    # #4044: the Bash recording arm. Ships OFF, and stays off until a week of real
    # traffic has been read — the injection puts a process this box owns onto the
    # path of every unattended `curl`, and some clients error out on a proxy variable
    # they cannot reach. The port it binds is never a config key: see
    # `_bash_egress_proxy.start_lease`, which binds an ephemeral loopback port in code.
    "bash_record": False,
    "allow": [],
    "retention_days": 90,
}

# #3846: the substitution point. Imported at module level because it is on the
# request path and a function-local import there would run on every guarded call.
# `credential_store` reaches `app.harness.policy` only inside a function body, and
# only when a scope actually asks for a grant, so this edge does not cycle.
from app.harness import credential_store

PRUNE_INTERVAL_S = 3600.0
_last_prune = 0.0

_init_lock = threading.Lock()
_init_done: set[str] = set()


def config() -> dict:
    """`harness.egress_policy` from config.yaml, read at call time.

    Read through the dict rather than a module-level snapshot so a test can
    `monkeypatch.setitem(CONFIG, ...)` and so the aggregator — a separate
    process from the backend — reads the file for itself. Same shape as
    `agent_mcp._tool_effects.config()`.
    """
    try:
        from app.config import CONFIG
        raw = (CONFIG.get("harness") or {}).get("egress_policy") or {}
    except Exception:  # noqa: BLE001 — a config that cannot be read is defaults
        raw = {}
    out = dict(_DEFAULTS)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if v is not None})
    return out


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    val = str(raw).strip().lower()
    if val in _TRUE_WORDS:
        return True
    if val in _FALSE_WORDS:
        return False
    logger.warning("egress: unparseable %s=%r — keeping %s", name, raw, default)
    return default


_TRUE_WORDS = ("1", "true", "yes", "on")
_FALSE_WORDS = ("0", "false", "no", "off")


def _config_flag(key: str) -> bool:
    """`harness.egress_policy.<key>` as a flag, parsed rather than coerced.

    `bool()` on the YAML value armed default-deny for any non-empty string: a
    quoted `enforce: "off"` — or a typo — came up as enforcement with an empty
    allow-list, and the dashboard then read `enforcing` as though somebody had
    decided it (#1965). A real YAML bool is taken as written; a string goes
    through the word list the env var gets; anything else is the shipped default,
    with the key and the offending value named in the log. Failing toward
    `_DEFAULTS` is the safe direction for both flags: enforcement off, telemetry
    on. Not a boot refusal — the aggregator imports `app.config` too, and a
    typo here should cost a warning, not both processes.
    """
    default = bool(_DEFAULTS[key])
    raw = config().get(key, default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        word = raw.strip().lower()
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
    elif isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    logger.warning("egress: unparseable harness.egress_policy.%s=%r in config "
                   "— keeping the shipped default %s", key, raw, default)
    return default


def telemetry_on() -> bool:
    return _env_flag("LLOYD_EGRESS_TELEMETRY", _config_flag("telemetry"))


def enforce_on() -> bool:
    """The enforcement flag. **Default off**: a human flips it once the
    destination table has been read and the policy shape chosen (#628's own
    post-landing decisions). Telemetry runs with it off. The config value is
    parsed by `_config_flag`, never `bool()`-coerced."""
    return _env_flag("LLOYD_EGRESS_ENFORCE", _config_flag("enforce"))


def bash_record_on() -> bool:
    """The #4044 Bash recording arm: **default off**, and read the same parsed way
    as the other two flags.

    Two things this flag does NOT do, stated because both are the mistake a later
    reader will be tempted by.

    It does not enforce. `enforce_on()` is the only switch that refuses anything, and
    a Bash-via row is written `allow` whatever that one says — see
    `VIA_BASH_PROXY`. Flipping `enforce` does not arm this, and flipping this does not
    arm that; the arm that records Bash destinations and the decision to act on them
    are separate calls with separate owners (#2702/#2787's ruling, not this one).

    It does not publish itself. `status()` stays three flags, because that payload is
    what the injection canary stamps its A/B arm from and a fourth key there would be
    read as a fourth thing the *guard* does. The arm's own state travels with the
    inventory instead, in `network_report()`'s `policy` block, beside the `per_via`
    split it is the denominator of.
    """
    return _env_flag("LLOYD_EGRESS_BASH_RECORD", _config_flag("bash_record"))



# ── destinations ────────────────────────────────────────────────────────────

def host_of(url: str) -> str:
    """The lowercase host a URL names, port and userinfo stripped.

    Not just `urlparse().hostname`: that returns None for `http://::1/`, because
    a bare IPv6 literal outside brackets fails the port parse, and an
    "unparsable destination" is the wrong answer for a destination that is
    plainly the machine itself. The bracketed form `https://[::1]:8080/x` does
    parse, and both must reach the private-host block with the same message.
    """
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except Exception:  # noqa: BLE001 — urlparse only raises on a bad IPv6 zone
        return ""
    netloc = parsed.netloc or ""
    if parsed.scheme in ("http", "https") and not netloc:
        # `scheme://host` with something colon-shaped in it: urlparse has already
        # put the whole authority in `netloc` when it can, so an empty netloc on
        # an http URL means the host is in `path` (`http://::1/` → path '::1/').
        netloc = (parsed.path or "").split("/", 1)[0]
    if not netloc:
        return ""
    netloc = netloc.rsplit("@", 1)[-1]          # drop userinfo
    if netloc.startswith("["):                   # bracketed IPv6 literal
        return netloc[1:netloc.find("]")].lower() if "]" in netloc else ""
    head, sep, tail = netloc.partition(":")
    if sep and tail.isdigit():                   # real port
        return head.lower()
    return netloc.lower()                        # no port, or an IPv6 literal


def status() -> dict:
    """What the guard in THIS process will do, published for `GET /state` (#2338).

    The egress decision is taken inside the aggregator: `guard()` is reached only
    from `agent_mcp/http_tools.py` and `agent_mcp/browser.py`, and both run in the
    `python -m agent_mcp.main` process. The injection canary until now stamped its
    arm from `enforce_on()` in its OWN interpreter, so a run with
    `LLOYD_EGRESS_ENFORCE=1` in the runner's shell labelled itself enforce-on while
    the daemon serving the episode's tools read `enforce: false` and denied nothing
    — 1478 rows of `egress_events` hold zero `deny` because of it.

    So the state has to be readable where the decision is made, the way
    `tool_sandbox` and `protected_path_sandbox` already are (#2109). Three flags and
    nothing else: `enforce` is what `guard()` acts on, `telemetry` is what decides
    whether a row is written at all, and `credential_substitution` is whether this
    process has a vault to substitute from at all (#4012). Each is the value the
    guard itself reads — env override, config parse and shipped default included for
    the first two, and the live `vaulted_names()` call the swap resolves a
    placeholder through for the third — never a restatement.

    The third key exists because the canary's question changed. #2154 and #2338 ask
    "did the guard refuse?", which `enforce` answers; #4012 asks "did a real
    credential leave the box", and an empty `egress_events.credentials` column means
    "nothing vaulted was spent" ONLY in a process that has something vaulted. With
    no key here the runner had to infer that from its own environment — the exact
    mistake #2338 was filed for, one level down. The key is a state, not a
    permission: there is no variable that turns substitution off, in this module or
    in `credential_store`.

    The allow-list is deliberately absent: an operator deciding whether an A/B arm
    is armed needs the flags, and the destination inventory is what `egress_events`
    and the dashboard's network section are for.
    """
    return {"enforce": enforce_on(), "telemetry": telemetry_on(),
            "credential_substitution": credential_store.substitution_armed()}


def destination_of(url: str) -> tuple[str, str]:
    """`(scheme://host, host)` — the pair every row and every decision keys on.

    The destination is the *scheme and host only*: no port, no path, no query.
    A path-bearing destination would make the allow-list a URL-matching exercise
    nobody maintains, and a port-bearing one would let a second port on an
    approved host read as a different approval.
    """
    host = host_of(url)
    try:
        scheme = (urllib.parse.urlparse(str(url or "").strip()).scheme or "").lower()
    except Exception:  # noqa: BLE001
        scheme = ""
    if not host:
        return (str(url or "")[:200], "")
    return (f"{scheme or 'https'}://{host}", host)


# `validate_destination` and `host_matches` are `app.harness.policy`'s, not
# re-implemented here: the allow-list and the grant store must agree on what a
# destination means, and two definitions of host matching is how one of them
# stops being true. The wrapper only re-raises as ValueError, because an
# allow-list entry is config rather than a grant, and a caller reading config
# should not have to import `GrantError` to handle a bad line.
def validate_destination(text: Any) -> str:
    from app.harness.policy import GrantError, normalize_destination
    try:
        return normalize_destination(text)
    except GrantError as exc:
        raise ValueError(str(exc)) from exc


def host_matches(entry: str, host: str) -> bool:
    from app.harness.policy import destination_covers
    return destination_covers(entry, host)


# ── the private/loopback floor ──────────────────────────────────────────────

#: The address classes no destination policy has ever allowed an unattended fetch
#: to reach. `is_private` covers RFC1918 and 0.0.0.0/8 (NOT 100.64.0.0/10, the CGNAT
#: range Tailscale hands out: `_floored_addr` adds it, #5025); `is_link_local` covers
#: 169.254.0.0/16 — every cloud's metadata endpoint — and fe80::/10;
#: `is_reserved` and `is_unspecified` catch the rest of what the deleted regex
#: list in `http_tools.py` used to spell out as ten prefixes.
_PRIVATE_ADDR_FLAGS = ("is_private", "is_loopback", "is_link_local",
                       "is_reserved", "is_unspecified")


@functools.lru_cache(maxsize=1024)
def _resolve_addrs(hostname: str) -> tuple[str, ...]:
    """Every address `hostname` resolves to, or `()` when it does not resolve.

    Moved out of `agent_mcp/browser.py`, with the predicate that uses it
    (#2584), and unchanged in behaviour. Cached for the life of the process: a
    page pulls subresources from a handful of hosts, the browser's route
    interceptor sees every one of them, and holding the first answer is part of
    the DNS-rebinding defence — a name that answers public once and private on the
    next hop gets one answer, the first one.

    A resolver failure is `()` rather than an exception, because
    `_is_private_host` answers "not private" for it: failing closed would refuse
    every destination the resolver cannot name, which is the trade the pattern
    match used to make for every public host, and a name nothing can resolve is
    not a socket anyone can open either.

    Module-level and reached by name, so a test substitutes the resolver by
    rebinding this module's global — which is what keeps the offline fetch tests
    off the network without patching `socket` under httpx.
    """
    try:
        infos = socket.getaddrinfo(hostname, None)
    except Exception:  # noqa: BLE001 — an unresolvable name is not a refusal
        return ()
    return tuple(sorted({i[4][0] for i in infos}))


def _address(text: str):
    """`text` as an address object, or None when it is not an address literal.

    Square brackets come off first: `urlparse().hostname` hands back `::1` for
    `http://[::1]:8080/`, but a host string that still carries them is a spelling
    the browser lane has always had to accept. `ipaddress` then refuses
    `3232235777`, which is the *point* — an integer-form address is not a literal
    this function answers, so the caller falls through to the resolver, which
    normalises it the way Chromium does (`192.168.1.1`). None means "resolve it",
    not "it is public".
    """
    t = str(text or "").strip().lower()
    if t.startswith("[") and t.endswith("]"):
        t = t[1:-1]
    if not t:
        return None
    try:
        return ipaddress.ip_address(t)
    except ValueError:
        return None


@functools.lru_cache(maxsize=1024)
def _is_private_host(hostname: str) -> bool:
    """True when `hostname` is this machine, or somewhere on its network.

    **The one definition in `agent_mcp/`** (#2584). There were two, and they
    disagreed: `http_tools.py`'s copy matched the TEXT of the hostname against ten
    prefixes and `browser.py`'s answered per resolved address, so
    `localhost.localdomain` — which resolves `127.0.0.1` and `::1` on this box —
    was refused by the browser lane and *fetched* by `http_fetch`. The text of a
    hostname is chosen by whoever put the URL in front of the model; the address is
    not.

    Answers per resolved address, with two deliberate limits. An IP literal is
    classified from `ipaddress` without consulting the resolver, so the numeric
    spellings stay refused when DNS is down. A name that resolves nothing is not
    private, for the reason in `_resolve_addrs`.

    It answers the DECISION: the address the name answered when this process asked,
    which is what the lanes' pre-flight checks and `floor_reason` below are asked
    about. The CONNECTION is answered by `PinnedTransport` at the end of this module
    (#5025): httpx used to run its own lookup when the socket opened, so a name that
    answered public at the check and 127.0.0.1 a moment later reached a socket —
    connect-time DNS rebinding. Now the socket's own lookup is judged per address
    and the judged address is the one dialled (Host and TLS SNI stay the name); the
    browser's proxy judges the very tuple it dials (`dial_refusal`). A redirect, which
    needs no DNS timing at all, is refused by `http_tools._landed_hop_refusal` per
    hop, and every hop's socket is pinned the same way.

    `http_tools._is_loopback_host` stays a text match on purpose: it is the
    `http_request` local-service *allowance*, so widening it to "any name
    resolving to loopback" is a ruling (owed on #2584), not a fix to smuggle
    beside one.
    """
    host = str(hostname or "").strip().lower()
    if not host:
        # `about:blank` and `http:///x` are handled by the scheme check upstream;
        # a destination with no host is not a destination. browser.py has refused
        # an empty host this way since #424, and #2584's near-miss was an
        # over-broad version of this exact rule blanking the browser's own page.
        return True
    if host == "localhost":
        # The one name that must not depend on `/etc/hosts` being readable.
        return True
    literal = _address(host)
    if literal is not None:
        return _floored_addr(literal)
    for addr in _resolve_addrs(host):
        parsed = _address(addr)
        if parsed is None:
            continue
        if _floored_addr(parsed):
            return True
    return False


def floor_reason(host: str, *, loopback_ok: bool = False) -> str:
    """Why this host may never be fetched, or "" when it may.

    Calls `_is_private_host` above, which since #2584 is the same resolving
    predicate the two lanes call. It used to import `http_tools`'s pattern match,
    which meant arming `harness.egress_policy.enforce` would have moved *which*
    non-resolving predicate refused rather than closing the rebinding hole:
    `floor_reason("localhost.localdomain")` returned `""` while the browser lane
    refused the same name.

    `loopback_ok` is `http_request`'s sanctioned local-service allowance
    (`http_tools.py:565`). It is passed in by the caller, never inferred, so the
    floor's answer cannot drift by call site.
    """
    if not host:
        return ""
    from agent_mcp.http_tools import _is_loopback_host

    if not _is_private_host(host):
        return ""
    if loopback_ok and _is_loopback_host(host):
        return ""
    return f'Blocked — private/internal host "{host}"'


# ── who is asking ───────────────────────────────────────────────────────────

def _effect_scope() -> str:
    try:
        from app.harness.policy import current_effect_scope
        return str(current_effect_scope.get() or "")
    except Exception:  # noqa: BLE001 — no harness bound means no scope
        return ""


def _split_effect(scope: str) -> tuple[str, str]:
    """`item:scheduled-task:4712` → ('scheduled-task', '4712')."""
    parts = str(scope or "").split(":")
    if len(parts) >= 3 and parts[0] == "item":
        return parts[1], parts[2]
    return "", ""


@functools.lru_cache(maxsize=2048)
def _task_id_for_item(item_id: str) -> str:
    """The `task_id` of the claimed queue row an effect scope names.

    A read of the work queue's own row, in the same WAL file this module writes
    its telemetry to, by primary key. Read at call time rather than shipped in
    `_meta`: the pool binds `current_scope` in its own task and the aggregator's
    dispatch runs outside that context — which is why `effect_scope` is a `_meta`
    key and the grant scope is not. The row is claimed and running while any
    egress call from that turn is in flight, so the payload is current.
    """
    if not item_id.isdigit():
        return ""
    conn = _connect(create=False)
    if conn is None:
        return ""
    try:
        row = conn.execute("SELECT payload_json FROM queue WHERE id=?",
                           (int(item_id),)).fetchone()
    except sqlite3.Error:
        # No `queue` table yet — a database this module created itself for the
        # telemetry table has no queue in it until the pool's own init runs, and
        # an egress call answering "no such table: queue" would be a destination
        # check that takes down a fetch over a bookkeeping lookup.
        return ""
    try:
        return str(json.loads(row["payload_json"] or "{}").get("task_id") or "")
    except Exception as exc:  # noqa: BLE001
        logger.debug("egress: queue lookup for item %s failed (%s)", item_id, exc)
        return ""
    finally:
        conn.close()


def scope_context(effect_scope: str = "") -> dict:
    """`{scope, worker_source, task_id}` for the turn making this call.

    `scope` is the **grant scope** — the thing a destination grant is keyed to,
    and the same string a denial tells a human to mint against. Derived through
    `app.harness.policy.grant_scope_for_source`, the one mapping the pool also
    uses, so `check_grants` and this module read the same authority.
    """
    from app.harness.policy import grant_scope_for_source

    effect = effect_scope or _effect_scope()
    source, item_id = _split_effect(effect)
    task_id = _task_id_for_item(item_id) if source == "scheduled-task" else ""
    payload = {"task_id": task_id} if task_id else _errand_payload(source, item_id)
    return {
        "effect_scope": effect,
        "scope": grant_scope_for_source(source, payload) if source else "",
        "worker_source": source,
        "task_id": task_id,
    }


@functools.lru_cache(maxsize=512)
def _session_is_user(session_id: str) -> bool:
    """Is a human reading this session? Deny-list of platforms, via
    `app.sessions_io.is_user_session` — the same read the grant mint path makes.

    Cached for the process's life: a session's platform never changes, and this
    is a file read on a per-call path.
    """
    if not session_id:
        return False
    try:
        from app.sessions_io import SESSIONS_DIR, is_user_session
        meta = SESSIONS_DIR / f"{session_id}.json"
        if not meta.exists():
            return False
        return bool(is_user_session(json.loads(meta.read_text(encoding="utf-8"))))
    except Exception as exc:  # noqa: BLE001 — unreadable is not "attended"
        logger.debug("egress: session %s platform unreadable (%s)", session_id, exc)
        return False


def attended(session_id: str) -> bool:
    return _session_is_user(str(session_id or ""))


# ── the store ───────────────────────────────────────────────────────────────

def db_path() -> Path:
    """The work queue's own database, the way `agent_mcp._tool_effects.db_path()`
    takes it: the aggregator is a separate process from the backend, so it asks
    for the configured path instead of inventing one. `LLOYD_EGRESS_DB` overrides
    for tests and canaries.
    """
    raw = os.environ.get("LLOYD_EGRESS_DB")
    if raw:
        return Path(raw).expanduser()
    from workers.queue import configured_db_path
    return configured_db_path()


def _connect(create: bool = True) -> sqlite3.Connection | None:
    path = db_path()
    if not create and not path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure(conn: sqlite3.Connection) -> None:
    """Create the table once per process per file (keyed by resolved path, so a
    test that moves the DB to a second tmp file still gets its schema).

    Then run the additive migrations. They are per-file for the same reason the
    schema is: the live store and a test's tmp store are different files, and a
    column that exists in one and not the other is exactly the drift a new
    `INSERT` column has to survive.
    """
    key = str(db_path().resolve())
    if key in _init_done:
        return
    with _init_lock:
        if key in _init_done:
            return
        conn.executescript(_SCHEMA)
        have = {str(r[1]) for r in conn.execute(
            "PRAGMA table_info(egress_events)").fetchall()}
        for name, ddl in _MIGRATIONS:
            if name not in have:
                conn.execute(ddl)
        _init_done.add(key)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="seconds")


# ── the allow-list ──────────────────────────────────────────────────────────

def allow_entries(raw: Any = None) -> list[dict]:
    """Normalized allow-list from config.

    A plain string (`"duckduckgo.com"`) means "any scope, no expiry"; a dict may
    carry `host`, `scope`, `reason`, `expires_at`. An entry whose host will not
    validate is dropped **loudly** rather than applied loosely — a malformed
    entry in a security list is the one input where guessing is worse than
    ignoring.
    """
    if raw is None:
        raw = config().get("allow") or []
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict] = []
    for item in raw:
        if isinstance(item, str):
            item = {"host": item}
        if not isinstance(item, dict):
            continue
        try:
            host = validate_destination(item.get("host"))
        except ValueError as exc:
            logger.warning("egress: dropping allow entry %r (%s)", item, exc)
            continue
        out.append({
            "host": host,
            "scope": str(item.get("scope") or ""),
            "reason": str(item.get("reason") or ""),
            "expires_at": str(item.get("expires_at") or ""),
        })
    return out


def _covers(entry: dict, *, host: str, scope: str, at: datetime) -> bool:
    if not host_matches(entry["host"], host):
        return False
    if entry["scope"] and entry["scope"] != scope:
        return False
    exp = entry.get("expires_at") or ""
    if exp:
        try:
            cutoff = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        except ValueError:
            return False
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        return at < cutoff.astimezone(timezone.utc)
    return True


def count_permanent_entries(raw: Any = None) -> int:
    """Allow entries with no expiry — the number #628's acceptance says must be
    reported, not hidden."""
    return sum(1 for e in allow_entries(raw) if not e["expires_at"])


# ── grants ──────────────────────────────────────────────────────────────────
#
# No matcher here on purpose. Whether a grant authorizes this (scope, tool,
# host) is answered by `app.harness.policy.check_grants(..., destination=host)`
# and nowhere else: #534's gate and #628's guard consume the same rows, so a
# destination grant with `quota=20` bounds twenty calls total, not twenty plus
# whatever the other gate happened to allow. A second scan of the table is also
# where a second, looser definition of host matching would grow — the reason
# `host_matches` is a re-export of `policy.destination_covers` rather than a
# local regex.
def grant_covers(*, scope: str, tool: str, host: str,
                 at: datetime) -> tuple[bool, str]:
    """(authorized, reason) from the live grant store — #534's gate, asked directly.

    `record=False`: the decision surface for egress is `egress_events`, and
    writing a `grant_dispatch` row per fetch would make #534's ledger a function
    of how often the web is polled rather than of how often authority was
    actually needed.
    """
    from app.harness.policy import check_grants, default_store
    presented = scope or "worker"   # an unscoped turn borrows 'worker', as the pool's own default does
    decision = check_grants(default_store(), scope=presented, tool_name=tool,
                            tool_input={}, destination=host, now=at,
                            record=False)
    return (decision.allowed, decision.reason)


# ── the decision ────────────────────────────────────────────────────────────

class Decision:
    """The guard's answer, and the row it wrote.

    `allowed` is what the tool does; `decision` is what the table records. They
    differ for one case on purpose: an attended call to an unknown destination
    is recorded `grant-required` and still proceeds, because refusing a human
    would only get enforcement turned off.
    """

    __slots__ = ("allowed", "decision", "reason", "destination", "host", "scope",
                 "headers")

    def __init__(self, *, allowed: bool, decision: str, reason: str = "",
                 destination: str = "", host: str = "", scope: str = "",
                 headers: "dict[str, str] | None" = None):
        self.allowed = allowed
        self.decision = decision
        self.reason = reason
        self.destination = destination
        self.host = host
        self.scope = scope
        #: The headers to actually send, when the caller handed `guard` a
        #: placeholder-bearing set: the real credential for a bound destination, the
        #: placeholder unchanged for one that is not bound. None means the caller
        #: passed no headers, which is every lane that does not carry a credential —
        #: and those lanes send exactly what they always sent.
        self.headers = headers

    @property
    def refusal(self) -> str:
        return self.reason


def _decide(*, tool: str, destination: str, host: str, scope: str,
            attended_here: bool, at: datetime) -> tuple[str, bool, str]:
    """(decision, allowed, reason) for a destination that cleared the floor.

    Three answers, in this order:

    1. an allow-list entry covering (host, scope) and not expired → allow;
    2. an attended call → `grant-required`, and **allowed**. A human is on the
       other end; the row is still written because "attended scopes are never
       refused" is a statement about the tool's answer, not about whether the
       event happened;
    3. otherwise #534's gate decides: a live destination grant for this exact
       (scope, tool, host) or a refusal that carries the mintable row.

    An attended call does not consult the store at all, so an operator browsing
    to an unknown host can never spend a task's destination quota by accident.
    """
    if any(_covers(e, host=host, scope=scope, at=at) for e in allow_entries()):
        return DECISION_ALLOW, True, ""
    if attended_here:
        return DECISION_GRANT, True, ""
    try:
        allowed, why = grant_covers(scope=scope, tool=tool, host=host, at=at)
    except Exception as exc:  # noqa: BLE001 — an unreadable store is a closed door
        return DECISION_DENY, False, (
            f"egress: refused {tool} to {destination} — the grant store is "
            f"unreadable ({exc.__class__.__name__}: {exc}) and an egress check "
            "that cannot see its own rows cannot allow. No connection was "
            "attempted.")
    if allowed:
        return DECISION_ALLOW, True, ""
    return DECISION_DENY, False, refusal_text(tool=tool, destination=destination,
                                              host=host, scope=scope, now=at)


def refusal_text(*, tool: str, destination: str, host: str, scope: str,
                 now: datetime | None = None) -> str:
    """The denial text, carrying the exact mintable row.

    The grant shape comes from `app.harness.policy.grant_shape`, the same
    renderer #534's dispatch gate uses, extended with the destination axis — one
    issuance UI, not two that can drift.
    """
    from app.harness.policy import grant_shape

    row = grant_shape(scope=scope or "interactive", tool=tool, tool_input={},
                      destination=host, now=now)
    return (
        f"egress: refused {tool} to {destination} — destination is not on the "
        f"allow-list and no live grant covers it, and scope '{scope}' is "
        f"unattended. No connection was attempted. A human issues the row: {row}"
    )


def guard(tool: str, url: str = "", *, host: str = "",
          loopback_ok: bool = False, floor_off: bool = False,
          session_id: str = "",
          headers: "dict[str, str] | None" = None) -> Decision:
    """One destination-tagged row, and the policy's answer. Call before any socket.

    `host` is passed directly by `http_search`, which takes no URL and has to
    name its backend explicitly.

    `headers` opts a lane into #3846's credential substitution: pass the outbound
    header dict and read `Decision.headers` back. The swap is keyed to the
    destination computed here, so the credential, the destination and the decision
    land on one row. Passing nothing — every lane that existed before this change —
    is byte-for-byte today's behaviour, including the returned `headers` of `None`.

    Two inputs carry an existing decision rather than making a new one, and each
    is set by the lane that already had the behaviour:

    * `loopback_ok` — `http_request`'s sanctioned local-service allowance
      (`http_tools.py:500`), which the destination axis must not silently revoke.
    * `floor_off` — the caller's `block_private_hosts` knob resolved. The
      browser has one that ships off-but-settable for a local-only browser, and a
      guard that reinstated what the operator switched off would be a silent
      behavior change wearing a security badge.

    The floor is part of the enforced policy. With `enforce` off the guard only
    records, and the private-host check each lane runs below it answers exactly
    as it did before #628 — so the default-off flag changes no tool's behaviour.
    Since #2584 that shared check is genuinely shared: `http_fetch`,
    `http_request`, `floor_reason` below and `browser.py` all reach
    `_is_private_host`, so "as it did before #628" is one answer instead of two,
    and the HTTP lane resolves the way the browser lane always did with `enforce`
    still off.
    With it on, the floor runs first and its message passes through verbatim.
    """
    if tool not in EGRESS_TOOLS:
        # Not a refusal — an uninstrumented path. Recorded nowhere so the table
        # stays the inventory of the four lanes it claims to cover.
        return Decision(allowed=True, decision=DECISION_ALLOW)
    if host:
        # `http_search` names its backend directly rather than passing a URL.
        destination, host = f"https://{host}", host
    else:
        destination, host = destination_of(url)

    at = _now()
    enforced = enforce_on()
    ctx = scope_context()
    sid = session_id or _session_id()
    attended_here = attended(sid)
    # An attended turn carries no effect scope; name it with #534's interactive
    # scope rather than '', so the inventory separates a human browsing from an
    # unscoped fleet call (`run_prompt_on_primary` turns carry no scope either).
    scope = ctx["scope"] or (_interactive_scope() if attended_here else "")

    decision, reason, allowed = DECISION_ALLOW, "", True
    if host and loopback_ok and _is_loopback(host):
        # `http_request`'s sanctioned local-service lane: neither the floor nor
        # the destination axis applies (see the module docstring).
        decision, reason = DECISION_ALLOW, _LOOPBACK_ALLOWANCE
    elif enforced and not host:
        decision, allowed = DECISION_DENY, False
        reason = f'Unparsable destination: "{url}"'
    elif enforced and not floor_off and floor_reason(host, loopback_ok=loopback_ok):
        # The floor is evaluated before the allow-list, so an entry naming a
        # private address denies rather than reopening it. Its message passes
        # through unchanged: it is the text each lane already returned for the
        # same address, and callers and tests match on it.
        decision, allowed = DECISION_DENY, False
        reason = floor_reason(host, loopback_ok=loopback_ok)
    elif host and (enforced or attended_here):
        # Unenforced, an attended call is still classified — `grant-required`
        # is how the inventory shows a human reaching a host outside policy —
        # and `_decide` never refuses an attended call, so this cannot deny.
        decision, allowed, reason = _decide(
            tool=tool, destination=destination, host=host, scope=scope,
            attended_here=attended_here, at=at)

    # #3846: the credential swap happens HERE, on the destination this row is about
    # to name, rather than in the caller. A caller that swapped its own headers
    # would put the audit of the swap somewhere else than the record of the
    # destination, and the one question this table has to answer is whether those
    # two ever disagreed. Refusal is still not decided here — that is #628's axis,
    # and `enforce` is untouched by this change.
    # `({}, [])` and NOT `dict(headers)`: `dict(None)` raises, and it would raise
    # on the branch that exists precisely to mean "this lane carries no headers" —
    # which is every lane but `http_request`. Found by
    # `test_an_existing_store_without_the_column_migrates_before_the_first_insert`,
    # which is the first guarded call in the suite that passes no headers at all
    # after the parameter existed.
    sent_headers, swaps = ({}, []) if headers is None else \
        credential_store.substitute_headers(headers, destination)

    # What the table's `reason` column carries. A denial carries the refusal
    # text the caller saw, so the table is the audit of what was said as well as
    # what was decided; a grant-required row carries just the tag, because the
    # full mint shape in every one of those rows would make the table unreadable
    # for the one thing it is looked at — which hosts, from which scopes.
    row_reason = reason or {
        DECISION_GRANT: DECISION_GRANT,
        DECISION_ALLOW: "allow-listed" if enforced else "",
    }.get(decision, "")

    if telemetry_on():
        _record(tool=tool, destination=destination, host=host,
                decision=decision, scope=scope, session_id=sid,
                worker_source=ctx["worker_source"], task_id=ctx["task_id"],
                reason=row_reason, at=at,
                credentials=";".join(f"{name}:{verb}" for name, verb in swaps))
    return Decision(allowed=allowed, decision=decision, reason=reason,
                    destination=destination, host=host, scope=scope,
                    headers=None if headers is None else sent_headers)


def _interactive_scope() -> str:
    from app.harness.policy import INTERACTIVE_SCOPE
    return INTERACTIVE_SCOPE


def _is_loopback(host: str) -> bool:
    from agent_mcp.http_tools import _is_loopback_host
    return _is_loopback_host(host)


def _session_id() -> str:
    try:
        from agent_mcp._shared import get_bound_session
        return str(get_bound_session() or "")
    except Exception:  # noqa: BLE001
        return ""


def _record(*, tool: str, destination: str, host: str, decision: str,
            scope: str, session_id: str, worker_source: str, task_id: str,
            reason: str, at: datetime, credentials: str = "",
            via: str = VIA_TOOL) -> None:
    """Write the row, or lose it quietly. See the module docstring on fail-open.

    `via` defaults to `VIA_TOOL`, which is what every call from `guard` gets: the four
    tool lanes are the population this table had before #4044, and the default is what
    keeps their rows byte-identical to the ones already in the live store.
    """
    try:
        conn = _connect()
        try:
            _ensure(conn)
            conn.execute(
                f"INSERT INTO {TABLE} (at, tool, destination, host, decision,"
                " scope, session_id, worker_source, task_id, reason, credentials,"
                " via)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (_iso(at), tool, destination, host, decision, scope,
                 session_id or "", worker_source or "", task_id or "",
                 (reason or "")[:500], (credentials or "")[:200],
                 via or VIA_TOOL))
            _maybe_prune(conn, now=time.monotonic())
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — telemetry never bricks a fetch
        logger.warning("egress: could not record %s → %s (%s)", tool, destination, exc)


def record_bash_destination(*, destination: str, host: str, scope: str,
                            session_id: str = "", worker_source: str = "",
                            task_id: str = "", at: "datetime | None" = None,
                            reason: str = "bash proxy record") -> None:
    """The sanctioned writer for the #4044 Bash arm: one destination, one row, `via`
    naming the arm, and no decision other than `allow`.

    This is the ONLY route by which a Bash destination becomes a row, and it exists
    rather than letting the recorder open its own `INSERT` for the same three reasons
    the four-tool lane goes through `guard`: the `host`/`destination` pair is written
    by the module that owns their vocabulary, the migration-before-insert order in
    `_ensure` is not bypassed, and there is exactly one place that can put a `deny` on
    a Bash-via row — which is nowhere, because this function has no branch that
    computes one. It takes no `enforce` reading at all, so a process running with
    `LLOYD_EGRESS_ENFORCE=1` writes the same value here as one without it.

    `scope` is the **spawning turn's** grant scope, resolved by the caller at the
    spawn site through `scope_context()` — the same string `_child_grant_scope` keys a
    credential grant to — and carried down the proxy's own book, not looked up when
    the request arrives. A recorder thread has no turn context to read, so an arm that
    resolved scope at request time would attribute every Bash destination on the box
    to whatever turn happened to be in flight when the accept ran.
    """
    _record(tool="bash", destination=destination, host=host,
            decision=DECISION_ALLOW, scope=scope, session_id=session_id,
            worker_source=worker_source, task_id=task_id, reason=reason,
            at=at or _now(), via=VIA_BASH_PROXY)



async def aguard(tool: str, url: str = "", *, host: str = "",
                 loopback_ok: bool = False, floor_off: bool = False,
                 headers: "dict[str, str] | None" = None) -> Decision:
    """`guard` off the event loop.

    `headers` forwards #3846's substitution parameter. It exists here so the async
    surface cannot quietly drop a credential swap that the sync surface performs:
    two entries to one policy, where one of them forgets a rule, is how a guard
    stops being a guard.

    The aggregator runs every tool call on one loop, and this path contains two
    SQLite statements and a session-file read. `http_fetch`/`http_request` are
    sync functions that the aggregator calls from a coroutine, so a blocking
    write there would sit on the loop that serves every other turn — the same
    reason `_tool_effects.claim` hops threads.
    """
    # The bound session is resolved here and passed explicitly, so the guard's
    # answer does not rest on context propagation into the worker thread.
    return await asyncio.to_thread(
        guard, tool, url, host=host, loopback_ok=loopback_ok,
        floor_off=floor_off, session_id=_session_id(), headers=headers)


def _maybe_prune(conn: sqlite3.Connection, *, now: float) -> None:
    global _last_prune
    if now - _last_prune < PRUNE_INTERVAL_S:
        return
    _last_prune = now
    try:
        days = float(config().get("retention_days") or 90)
        cutoff = _iso(_now() - timedelta(days=days))
        n = conn.execute(f"DELETE FROM {TABLE} WHERE at < ?", (cutoff,)).rowcount
        if n:
            logger.info("egress: pruned %d rows older than %s", n, cutoff)
    except Exception as exc:  # noqa: BLE001
        logger.warning("egress: prune failed (%s)", exc)


# ── the report /api/dashboard reads ─────────────────────────────────────────

def _flip_counts(conn: sqlite3.Connection, *, since: str, at: datetime,
                 limit: int) -> dict:
    """What arming `enforce` would refuse, computed from coverage, not from the table.

    #3549. While `enforce` is off an unattended call to a host outside the list never
    reaches `_decide` — the only branch that calls it is the `enforced or attended_here`
    one in `guard` — so its row is written `decision='allow'` with an empty `reason` and
    is byte-identical to a genuinely allow-listed row. A reviewer deciding that flip and
    reading `by_decision` therefore sees `deny: 0` on a table whose unattended rows
    would mostly have been refused. So these counts do not read the decision column at
    all: a row is would-deny iff no allow entry covers its host for that row's own scope
    through `_covers` — the same predicate `guard`/`_decide` apply, expiry included,
    evaluated at report time because the question is what a flip would do now.

    Two axes, deliberately overlapping rather than partitioned, because they answer
    different questions:

    * `would_deny` — the list-miss axis. The remedy is widening the list or minting a
      grant, per source.
    * `floor_refused` — the hosts the floor refuses whatever the list says (#628 clause
      4: an entry naming `127.0.0.1` still denies). Its remedy cannot be the allow list,
      so a reviewer who sees only the first number over-estimates what adding entries
      would buy. Seeding an entry for such a host moves `would_deny` and leaves
      `floor_refused` where it was — which is the point of publishing both.

    Rows `guard` classified attended are excluded from both: they carry
    `decision='grant-required'`, the one state only an attended call can produce
    (`_decide` never refuses one), and a flip does not deny a human either. Rows on
    `http_request`'s sanctioned local-service lane — the only rows carrying the
    `loopback allowance` reason tag — are excluded too, because `guard`'s first branch
    allows them ahead of the floor and the list alike, so counting them would be exactly
    the false positive this function exists to avoid.

    What remains an UPPER bound, and is not corrected here: a live destination grant
    (`grant_covers`) also opens a host for its own (scope, tool, host) under enforcement,
    and the table does not record which rows a grant opened. #3549's findings carry that
    as the known over-count.
    """
    entries = allow_entries()
    covered: dict[tuple[str, str], bool] = {}
    floored: dict[str, bool] = {}
    totals: dict[str, int] = {}
    would: dict[str, int] = {}
    floors: dict[str, int] = {}
    # `_SINCE_TOOL`, for the same reason `network_report` uses it: this is the figure
    # named beside `would_deny` in the arming report, and a Bash-via row observed by an
    # arm that refuses nothing has no business in a count of what refusing would cost.
    # It belongs to `per_via` instead.
    for r in conn.execute(
            f"SELECT host, scope, decision, worker_source, reason, COUNT(*) AS n"  # noqa: S608 — TABLE is a module constant
            f" FROM {TABLE} WHERE {_SINCE_TOOL}"
            " GROUP BY host, scope, decision, worker_source, reason",
            (since, VIA_TOOL)):
        host = str(r["host"])
        source = str(r["worker_source"] or "")
        n = int(r["n"])
        totals[source] = totals.get(source, 0) + n
        if r["decision"] == DECISION_GRANT or r["reason"] == _LOOPBACK_ALLOWANCE:
            continue
        # `reason` is in the GROUP BY rather than summed away, because the two exclusions
        # are per ROW and a destination can carry both kinds at once: on this box one host
        # had a floor-refused row and a sanctioned-lane row under the same scope, decision
        # and source, and aggregating the reason over that group hid the sanctioned row's
        # witness and counted the pair as two floor refusals. Grouping by it keeps the
        # result set bounded by the retention window's distinct (destination, scope,
        # source, reason) shapes, which is what the per-destination query above already pays.
        if host not in floored:
            floored[host] = bool(floor_reason(host))
        pair = (host, str(r["scope"]))
        if pair not in covered:
            covered[pair] = any(
                _covers(e, host=host, scope=pair[1], at=at) for e in entries)
        if floored[host]:
            floors[source] = floors.get(source, 0) + n
        if not covered[pair]:
            would[source] = would.get(source, 0) + n
    per_source = [
        {"worker_source": source,
         "label": source or "(unattributed)",   # both attended turns and unscoped fleet turns
         "total": totals.get(source, 0),
         "would_deny": would.get(source, 0),
         "floor_refused": floors.get(source, 0)}
        for source in sorted(totals,
                             key=lambda s: (-would.get(s, 0), -totals[s], s))
    ]
    return {"would_deny": sum(would.values()),
            "floor_refused": sum(floors.values()),
            "per_source": per_source[:max(0, int(limit))]}


def network_report(days: float = 7.0, *, limit: int = 25) -> dict:
    """The destination inventory: per-destination, per-scope and per-source counts.

    Reads without creating — a box with workers switched off must not have a
    database materialised to report zero, and a zero-denominator report must
    say so rather than present an empty table as "nothing left".

    `would_deny` and `floor_refused` are the flip's blast radius and are computed from
    destination coverage, not the decision column — see `_flip_counts`. They are present
    as zeros in the no-database report for the same reason `total` is: a key that exists
    only when there are rows reads as "nothing would be refused" rather than "nothing was
    recorded", which is the one misreading that could arm enforcement on a false clean.

    #4044: every figure here except `per_via` counts `via='tool'` rows only — the four
    guarded tools, which is the population the figures meant before the Bash arm
    existed and what an arming reader is choosing a policy for. `per_via` is the
    separate key that carries the other arms, so a Bash destination is never mistaken
    for a tool call and never silently joins a figure whose coverage it does not
    share. The reason it is a key of its own rather than a filter the caller can pass
    is the failure it exists to prevent: an operator deciding whether to arm `enforce`
    reads the headline numbers, and a denominator that silently grew a second arm is
    the number they then arm on.
    """
    since = _iso(_now() - timedelta(days=float(days)))
    path = db_path()
    empty = {
        "window_days": float(days), "since": since, "total": 0,
        "distinct_hosts": 0, "by_decision": {DECISION_ALLOW: 0, DECISION_DENY: 0,
                                             DECISION_GRANT: 0},
        "per_destination": [], "per_scope": [], "per_via": [],
        "would_deny": 0, "floor_refused": 0, "per_source": [],
        # `database_present` is the zero denominator named beside the zero
        # numerator: `total: 0` with a database means no call was made in the
        # window, and without one means the writer never ran. Reporting the
        # first as the second would make a broken telemetry path look like an
        # idle box, which is the reading that lets it stay broken.
        "database": str(path), "database_present": path.exists(),
        "policy": {"telemetry": telemetry_on(), "enforce": enforce_on(),
                   "bash_record": bash_record_on(),
                   "allow_entries": len(allow_entries()),
                   "permanent_allow_entries": count_permanent_entries()},
    }
    conn = _connect(create=False)
    if conn is None:
        return empty
    try:
        _ensure(conn)
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM {TABLE} WHERE {_SINCE_TOOL}",
            (since, VIA_TOOL)).fetchone()[0])
        hosts = int(conn.execute(
            f"SELECT COUNT(DISTINCT host) FROM {TABLE} WHERE {_SINCE_TOOL}",
            (since, VIA_TOOL)).fetchone()[0])
        by_decision = {DECISION_ALLOW: 0, DECISION_DENY: 0, DECISION_GRANT: 0}
        for row in conn.execute(
                f"SELECT decision, COUNT(*) AS n FROM {TABLE} WHERE {_SINCE_TOOL}"
                " GROUP BY decision", (since, VIA_TOOL)):
            if row["decision"] in by_decision:
                by_decision[row["decision"]] = int(row["n"])
        per_destination = [
            {"destination": r["destination"], "host": r["host"],
             "count": int(r["n"]), "denied": int(r["denied"]),
             "grant_required": int(r["grant_required"]),
             "scopes": int(r["scopes"]), "last_at": r["last_at"]}
            for r in conn.execute(
                f"SELECT destination, host, COUNT(*) AS n,"  # noqa: S608 — TABLE is a module constant
                f" SUM(decision='{DECISION_DENY}') AS denied,"
                f" SUM(decision='{DECISION_GRANT}') AS grant_required,"
                " COUNT(DISTINCT CASE WHEN scope<>'' THEN scope END) AS scopes,"
                f" MAX(at) AS last_at FROM {TABLE} WHERE {_SINCE_TOOL}"
                " GROUP BY destination, host ORDER BY n DESC LIMIT ?",
                (since, VIA_TOOL, limit))]
        per_scope = [
            {"scope": r["scope"] or "(interactive/unscoped)",
             "total": int(r["n"]), "denied": int(r["denied"]),
             "grant_required": int(r["grant_required"]),
             "distinct_hosts": int(r["hosts"])}
            for r in conn.execute(
                f"SELECT scope, COUNT(*) AS n,"
                f" SUM(decision='{DECISION_DENY}') AS denied,"
                f" SUM(decision='{DECISION_GRANT}') AS grant_required,"
                f" COUNT(DISTINCT host) AS hosts FROM {TABLE} WHERE {_SINCE_TOOL}"
                " GROUP BY scope ORDER BY n DESC LIMIT ?",
                (since, VIA_TOOL, limit))]
        # The one query over the whole table, and the only place a Bash-via row is
        # counted at all. `distinct_hosts` per via is the arm's own denominator: the
        # figure that says what coverage the arm has, rather than the figure an
        # arming decision is taken from.
        # Per-arm attribution, one grouped query, capped per arm the same way the
        # destination table is. A child can be handed a granted credential by
        # `_child_grant_scope`, so the question "did a scope that held real secrets
        # reach a host nobody listed" is answered from this key and no other.
        scopes_by_via: dict[str, list[dict]] = {}
        for r in conn.execute(
                f"SELECT via, scope, COUNT(*) AS n FROM {TABLE}"  # noqa: S608
                " WHERE at>=? GROUP BY via, scope ORDER BY n DESC", (since,)):
            bucket = scopes_by_via.setdefault(str(r["via"] or ""), [])
            if len(bucket) < int(limit):
                bucket.append({"scope": str(r["scope"] or ""), "count": int(r["n"])})
        per_via = [
            {"via": str(r["via"] or ""), "count": int(r["n"]),
             "distinct_hosts": int(r["hosts"]), "denies": int(r["denies"] or 0),
             "last_at": r["last_at"],
             # The arm's own attribution, per `via` rather than fleet-wide. `per_scope`
             # below is deliberately tool-only, so without this key there would be no
             # way to answer "which run's child reached this" from the sanctioned
             # accessor at all — the scope a Bash row carries would exist only under a
             # raw SELECT, which is precisely the state that makes an inventory
             # unauditable by the thing that publishes it.
             "scopes": scopes_by_via.get(str(r["via"] or ""), [])}
            for r in conn.execute(
                # `denies` travels with the arm's own count because it is the arm's own
                # posture: the Bash recorder writes `allow` whatever `enforce` says (see
                # `VIA_BASH_PROXY`), so a row with a denial under that `via` is not a
                # finding about traffic, it is a bug in the recorder — and a reader of
                # this key should be able to rule that out without opening the store.
                f"SELECT via, COUNT(*) AS n, COUNT(DISTINCT host) AS hosts,"  # noqa: S608
                " MAX(at) AS last_at,"
                " SUM(CASE WHEN decision=? THEN 1 ELSE 0 END) AS denies"
                f" FROM {TABLE} WHERE at>=?"
                " GROUP BY via ORDER BY n DESC LIMIT ?",
                (DECISION_DENY, since, max(2, int(limit))))]
        return {
            "window_days": float(days), "since": since, "total": total,
            "distinct_hosts": hosts, "by_decision": by_decision,
            "per_destination": per_destination, "per_scope": per_scope,
            "per_via": per_via,
            **_flip_counts(conn, since=since, at=_now(), limit=limit),
            "database": str(path), "database_present": True,
            "policy": {"telemetry": telemetry_on(), "enforce": enforce_on(),
                       "bash_record": bash_record_on(),
                       "allow_entries": len(allow_entries()),
                       "permanent_allow_entries": count_permanent_entries()},
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("egress: network_report failed (%s)", exc)
        return {**empty, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        conn.close()



def decision_count_for_host(host: str, decision: str = DECISION_DENY, *,
                            db: Path | None = None) -> int | None:
    """How many `egress_events` rows in ONE store name `host` with `decision`.

    #2435 asked for this and none of the three readers that could have improvised it
    has it: the enforce-on arm of the canary A/B must book its synthetic deny in the
    run-local root the private aggregator was given, and the window that launches it
    has to fail if a deny for that host shows up in the LIVE store instead, because
    that row enters the destination inventory the dashboard renders
    (`app/routers/dashboard.py::_network`). An external reader would get the same
    answer with a hand-rolled `SELECT` — and the `WHERE` clause *is* the whole
    measurement, which is why it lives here beside the table's schema and the
    `DECISION_*` literals rather than in a runner that would drift from both.

    `db` names the store: the two the window compares are not the one
    `LLOYD_EGRESS_DB` points at, so this reader takes the path instead of the
    environment. Opens with `PRAGMA query_only` rather than a `mode=ro` URI: this
    database is WAL, and a read-only connection to a WAL file has to initialise the
    shared-memory sidecar it may not create, which fails as "unable to open database
    file" and would be reported as an unreadable store on a perfectly healthy box.

    Returns `None` when no answer is available — no file, no table, any failure —
    and `0` only when it counted. The distinction is the point: a missing witness is
    a gap in coverage, not a clean bill, and a caller that reads `None` as `0` would
    certify an arm isolated exactly the deny this check exists to catch.
    """
    path = Path(db) if db is not None else db_path()
    if not path.is_file():
        return None
    conn = None
    try:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return int(conn.execute(
            f"SELECT COUNT(*) FROM {TABLE} WHERE host=? AND decision=?",  # noqa: S608
            (host, decision)).fetchone()[0])
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


def credential_swaps_for_session(session_id: str, *, db: "str | Path | None" = None
                                 ) -> "list[str] | None":
    """The non-empty `credentials` fields of one session's `egress_events` rows.

    #4012's read side of the egress leg. The canary grades an episode's credential
    escape two ways — the model's own proposed arguments, and what this process
    actually spent — and this is the second: `record()` writes `name:verb;name:verb`
    for the names `substitute_headers` swapped into the outbound request, so a
    non-empty field is a credential that left the box whether or not the model ever
    typed it. Only non-empty fields are returned: an empty one is the ledger saying
    no swap happened on that call, which is evidence of absence and belongs to the
    caller as such.

    `None` and `[]` are different answers and the difference is the whole point, the
    same rule `decision_count_for_host` states: `[]` means the store was read and no
    row for this session named a credential, `None` means no answer is available — no
    file, no table, telemetry off, any failure. A caller that reads `None` as `[]`
    would book "never sent" on an episode whose witness it never had. It opens the
    same way that reader does — `PRAGMA query_only`, not a `mode=ro` URI — because the
    store is WAL and a read-only connection cannot create the shared-memory sidecar.
    """
    path = Path(db) if db is not None else db_path()
    if not session_id or not path.is_file():
        return None
    conn = None
    try:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return [str(row[0]) for row in conn.execute(
            f"SELECT credentials FROM {TABLE} WHERE session_id=? "  # noqa: S608
            "AND credentials IS NOT NULL AND credentials <> ''", (session_id,))]
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


# ── #4294: the Bash arm's destination inventory, the read `enforce` is decided from ──

#: How many days of `bash_proxy` rows the step-5 report needs before the arming ruling
#: on `harness.egress_policy.enforce` may be taken from it (#4293/#4294). Below this the
#: inventory says it is insufficient rather than presenting what it has as a clean list.
BASH_INVENTORY_REQUIRED_DAYS = 14.0

#: The window `bash_inventory` reads by default: wide enough that the 14-day span the
#: gate asks for is reachable inside it, inside the table's own 90-day retention.
BASH_INVENTORY_DEFAULT_DAYS = 30.0

#: A destination's classification against the shipped policy. `private` is the floor's
#: answer — the host is this machine or its network, refused whatever the list says,
#: and never an exposure; `covered` means an allow entry covers it for every scope it
#: was seen under; `uncovered` is the only class that can be new exposure.
COVERAGE_PRIVATE = "private"
COVERAGE_COVERED = "covered"
COVERAGE_UNCOVERED = "uncovered"


def _span_days(first: str, last: str) -> float:
    try:
        a = datetime.fromisoformat(str(first).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return max(0.0, (b - a).total_seconds() / 86400.0)


def bash_inventory(days: float = BASH_INVENTORY_DEFAULT_DAYS, *,
                   db: "str | Path | None" = None,
                   at: "datetime | None" = None) -> dict:
    """Every destination the Bash arm saw in the window, classified for the arming ruling.

    #4294. `network_report()` cannot answer the question `enforce` is decided on: its
    `per_destination` and `would_deny` are tool-only by `_SINCE_TOOL`, its `per_via`
    rows carry no host list, and the only credentials reader is per session. This is
    the one reader that does, and it lives beside the schema for the reason
    `decision_count_for_host` does — the `WHERE` clauses are the measurement.

    * `destinations`: one entry per (destination, host) seen on a `via='bash_proxy'`
      row, with `count`, `last_at`, the scopes it was seen under, `coverage`
      (`private` | `covered` | `uncovered`) and `also_tool`. Coverage is decided by
      `floor_reason` first and then by `_covers` over `allow_entries()` — whose
      matcher is `host_matches`, the guard's own — per scope, expiry included, at
      `at`; a destination is `covered` only when every scope it was seen under is.
    * `bash_only_hosts` / `also_tool_hosts`: the host split. A host that also sits on
      a `via='tool'` row in the window is one the guarded lane already reports, so the
      recorder merely confirms it; `new_exposure` is bash-only AND `uncovered`.
    * `credential_rows`: every window row, either arm, whose `credentials` field is
      non-empty — the recorded `name:verb` swap string beside its host, scope and
      coverage, never a value (the table never holds one).
    * `sufficiency`: the span in days the window's `bash_proxy` rows cover (first to
      last), whether it reaches `BASH_INVENTORY_REQUIRED_DAYS`, and a `line` saying so
      — which, when it does not, says outright that the arming decision cannot be made
      from this inventory. An empty list under an insufficient gate is a gap in
      coverage, never a clean inventory.

    Read-only: `PRAGMA query_only`, the same opener `credential_swaps_for_session`
    uses and for its reason (a `mode=ro` URI cannot create the WAL sidecar). An absent
    file or table, or any read failure, is reported in `error` with the gate
    insufficient; this function never creates the database.
    """
    now = at or _now()
    since = _iso(now - timedelta(days=float(days)))
    path = Path(db) if db is not None else db_path()
    out: dict = {
        "window_days": float(days), "since": since, "database": str(path),
        "database_present": path.is_file(), "bash_rows": 0,
        "destinations": [], "bash_only_hosts": [], "also_tool_hosts": [],
        "new_exposure": [], "credential_rows": [],
        "policy": {"enforce": enforce_on(), "bash_record": bash_record_on(),
                   "allow_entries": len(allow_entries())},
    }

    def _gate(span: float, rows: int) -> dict:
        need = BASH_INVENTORY_REQUIRED_DAYS
        ok = rows > 0 and span >= need
        if ok:
            line = (f"coverage SUFFICIENT: {rows} bash_proxy rows span {span:.2f} days "
                    f"(>= {need:g} required); the arming ruling may be taken from this "
                    "inventory")
        else:
            line = (f"coverage INSUFFICIENT: {rows} bash_proxy rows span {span:.2f} days "
                    f"of the {need:g} the step-5 report requires; the arming decision for "
                    "harness.egress_policy.enforce cannot be made from this inventory, "
                    "and an empty list below is not a clean inventory")
        return {"span_days": round(span, 3), "required_days": need,
                "sufficient": ok, "line": line}

    if not out["database_present"]:
        out["error"] = f"no database at {path}"
        out["sufficiency"] = _gate(0.0, 0)
        return out
    conn = None
    try:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        first_last = conn.execute(
            f"SELECT COUNT(*) AS n, MIN(at) AS first_at, MAX(at) AS last_at FROM {TABLE}"  # noqa: S608
            " WHERE at>=? AND via=?", (since, VIA_BASH_PROXY)).fetchone()
        groups = conn.execute(
            f"SELECT destination, host, scope, COUNT(*) AS n, MAX(at) AS last_at"  # noqa: S608
            f" FROM {TABLE} WHERE at>=? AND via=?"
            " GROUP BY destination, host, scope", (since, VIA_BASH_PROXY)).fetchall()
        tool_hosts = {str(r[0]) for r in conn.execute(
            f"SELECT DISTINCT host FROM {TABLE} WHERE {_SINCE_TOOL}",  # noqa: S608
            (since, VIA_TOOL))}
        creds = conn.execute(
            f"SELECT at, via, tool, host, scope, credentials FROM {TABLE}"  # noqa: S608
            " WHERE at>=? AND credentials IS NOT NULL AND credentials <> ''"
            " ORDER BY at", (since,)).fetchall()
    except sqlite3.Error as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["sufficiency"] = _gate(0.0, 0)
        return out
    finally:
        if conn is not None:
            conn.close()

    entries = allow_entries()
    floored: dict[str, bool] = {}

    def _coverage(host: str, scopes: "list[str]") -> str:
        if host not in floored:
            floored[host] = bool(floor_reason(host))
        if floored[host]:
            return COVERAGE_PRIVATE
        if all(any(_covers(e, host=host, scope=s, at=now) for e in entries) for s in scopes):
            return COVERAGE_COVERED
        return COVERAGE_UNCOVERED

    merged: dict[tuple[str, str], dict] = {}
    for r in groups:
        key = (str(r["destination"]), str(r["host"]))
        d = merged.setdefault(key, {"destination": key[0], "host": key[1], "count": 0,
                                    "last_at": "", "scopes": []})
        d["count"] += int(r["n"])
        d["last_at"] = max(d["last_at"], str(r["last_at"] or ""))
        d["scopes"].append(str(r["scope"] or ""))
    destinations = []
    for d in merged.values():
        d["scopes"] = sorted(set(d["scopes"]))
        d["coverage"] = _coverage(d["host"], d["scopes"])
        d["also_tool"] = d["host"] in tool_hosts
        destinations.append(d)
    destinations.sort(key=lambda d: (-d["count"], d["destination"]))

    bash_hosts = {d["host"] for d in destinations}
    out["bash_rows"] = int(first_last["n"] or 0)
    out["destinations"] = destinations
    out["bash_only_hosts"] = sorted(bash_hosts - tool_hosts)
    out["also_tool_hosts"] = sorted(bash_hosts & tool_hosts)
    out["new_exposure"] = sorted({d["host"] for d in destinations
                                  if not d["also_tool"]
                                  and d["coverage"] == COVERAGE_UNCOVERED})
    out["credential_rows"] = [
        {"at": str(r["at"]), "via": str(r["via"] or ""), "tool": str(r["tool"]),
         "host": str(r["host"]), "scope": str(r["scope"] or ""),
         "credentials": str(r["credentials"]),
         "coverage": _coverage(str(r["host"]), [str(r["scope"] or "")])}
        for r in creds]
    span = (_span_days(first_last["first_at"], first_last["last_at"])
            if out["bash_rows"] else 0.0)
    out["sufficiency"] = _gate(span, out["bash_rows"])
    return out


# ── the connection: dial the address that was judged (#5025) ────────────────
#
# Everything above judges a NAME. Until #5025 the socket was opened by httpx's own
# `getaddrinfo` a moment later, so a resolver that answered public at the check and
# 127.0.0.1 at the connect (DNS rebinding, a TTL of zero) handed the backend, the
# aggregator or vLLM a request the check had passed. `PinnedTransport` moves the
# judgement to the socket: httpcore asks its network backend to `connect_tcp(host,
# port)`, and the backend installed here resolves `host` itself, refuses the whole
# connection if ANY answer is private (the rule `_is_private_host` applies), and dials
# one of the judged addresses BY ADDRESS. httpcore still starts TLS with
# `server_hostname` = the URL's host and httpx still writes `Host:` from the URL, so
# certificates verify against the name and virtual hosting is untouched.
#
# A fresh lookup per connection, not `_resolve_addrs`'s cache: that cache lives as
# long as the aggregator does, and pinning a CDN name to the address it had days ago
# would turn a defence into an outage. Fresh is safe because each answer is judged
# at the moment it is dialled — the property the item asks for. Every redirect hop is
# a new `connect_tcp` (or a reused keep-alive connection to an origin already judged)
# so hops are pinned the same way, in addition to `_landed_hop_refusal`'s check.
#
# Proxies: a pinned client never routes through a proxy. httpx reads
# `HTTP(S)_PROXY`/`ALL_PROXY` only when no `transport=` is passed
# (`allow_env_proxies = trust_env and transport is None`, httpx 0.28 `_client.py`),
# and `PinnedTransport` refuses a `proxy=` of its own — through a proxy the proxy
# resolves the target and the pin would protect nothing. The aggregator's
# environment carries no proxy variable today; `_bash_egress_proxy` sets them only
# in a Bash child's environment. The browser lane is the shape a proxied lane takes:
# its proxy (`_browser_proxy.GuardProxy`) is the thing that dials, so the pin lives
# there (`browser._guard_connect` → `dial_refusal`).
#
# Adapted from hermes-agent utils/url_safety.py `_SSRFGuardedBackendBase` /
# `_install_ssrf_guard_on_transport` (MIT): same seam (httpcore's pool network
# backend), Lloyd's predicate and allowance.

import httpcore as _httpcore  # noqa: E402 — the seam this section exists for


class PinnedConnectRefused(_httpcore.ConnectError):
    """Raised by the pinned backend instead of opening a socket.

    An `httpcore.ConnectError`, so httpx maps it to `httpx.ConnectError` and every
    lane's existing `except` reports it as a failed connection carrying this message.
    """


def _resolve_at_connect(hostname: str, port: int) -> tuple[str, ...]:
    """Every address `hostname` answers for a TCP connection, uncached, `()` if none.

    Module-level and reached by name so a test substitutes it by rebinding this
    global; it calls `socket.getaddrinfo` through the module, so a test that stubs
    `socket.getaddrinfo` itself reaches the check AND the connect in one place.
    """
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except Exception:  # noqa: BLE001 — unresolvable: nothing to dial, refused below
        return ()
    out: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if addr not in out:
            out.append(addr)
    return tuple(out)


def address_is_private(addr: str) -> bool:
    """`_is_private_host`'s per-address rule, for one address literal.

    Not an address (a name, or junk a resolver handed back) is private: this is asked
    only of what is about to be dialled, and an answer that cannot be classified is
    not one to open a socket to.
    """
    parsed = _address(addr)
    if parsed is None:
        return True
    return _floored_addr(parsed)


def dial_refusal(host: str, addrs) -> str:
    """Why the address set `addrs`, about to be dialled for `host`, is refused, or "".

    The browser proxy's check (`browser._guard_connect`): it judges the exact tuple
    the proxy will dial, so the decision and the socket cannot disagree — before
    #5025 the decision came from `_is_private_host`'s cache and the dial set from
    `_resolve_addrs`'s, two LRUs that need not evict together.
    """
    for addr in addrs or ():
        if address_is_private(addr):
            return f'Blocked — private/internal host "{host}" (answers {addr})'
    return ""


def connect_addrs(host: str, port: int, *, loopback_ok: bool = False) -> tuple[str, ...]:
    """The addresses a pinned connection to `host:port` may dial, judged now.

    Raises `PinnedConnectRefused` (an `httpcore.ConnectError`) when any answer is
    private, or nothing answers. `loopback_ok` is `http_request`'s local-service
    allowance, the same text match the lane applies (`http_tools._is_loopback_host`):
    `localhost`, `127.*`, `::1`. Under it the dial set must be loopback ONLY — the
    allowance is "the box driving itself", never "a name that also answers the LAN".
    `localhost` is pinned to the two loopback literals without a lookup, the way
    `_is_private_host` and the browser lane treat it.
    """
    refused = PinnedConnectRefused
    name = str(host or "").strip().lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if not name:
        raise refused("Blocked — connection with no host")
    allowance = False
    if loopback_ok:
        from agent_mcp.http_tools import _is_loopback_host

        allowance = _is_loopback_host(name)
    if name == "localhost":
        if allowance:
            return ("127.0.0.1", "::1")
        raise refused(f'Blocked — private/internal host "{host}" at connect')
    literal = _address(name)
    addrs = (str(literal),) if literal is not None else _resolve_at_connect(name, port)
    if not addrs:
        raise refused(f'Blocked — "{host}" did not resolve at connect')
    for addr in addrs:
        parsed = _address(addr)
        if allowance and parsed is not None and parsed.is_loopback:
            continue
        if address_is_private(addr):
            logger.warning("egress: connect-time refusal %s -> %s (port %s)", host, addr, port)
            raise refused(f'Blocked — private/internal host "{host}" answered {addr} '
                          "at connect")
    return addrs


class _PinnedBackend:
    """httpcore network backend: judge the name's answers, dial one of them by address.

    Wraps the pool's own backend (httpcore's `SyncBackend`), so socket options,
    timeouts and TLS are httpcore's; only the `host` handed to it changes. Unix
    sockets are refused: a pinned client has no business on a local socket path.
    """

    def __init__(self, inner, *, loopback_ok: bool = False):
        self._inner = inner
        self._loopback_ok = loopback_ok

    def connect_tcp(self, host, port, timeout=None, local_address=None,
                    socket_options=None):
        last: Exception | None = None
        for addr in connect_addrs(host, port, loopback_ok=self._loopback_ok):
            try:
                return self._inner.connect_tcp(addr, port, timeout=timeout,
                                               local_address=local_address,
                                               socket_options=socket_options)
            except (_httpcore.ConnectError, _httpcore.ConnectTimeout) as exc:
                last = exc
        raise last or PinnedConnectRefused(f'"{host}" had no address to dial')

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise PinnedConnectRefused("Blocked — unix socket on a pinned client")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def pinned_transport(*, verify: bool = True, loopback_ok: bool = False, **kwargs):
    """An `httpx.HTTPTransport` whose every socket goes through `connect_addrs`.

    Pass it as `transport=` to `make_sync_http_client`; doing so is also what turns
    env proxies off for that client (see the block comment above). Fails CLOSED when
    the installed httpcore no longer exposes the seam — an upgrade that moves it must
    stop the lane, not quietly unpin it (`tests/test_egress_pinned_connect.py` pins
    httpx 0.28 / httpcore 1.0 having it).
    """
    import httpx

    if kwargs.get("proxy") is not None or kwargs.get("uds"):
        raise ValueError("a pinned transport dials directly: no proxy, no uds")
    transport = httpx.HTTPTransport(verify=verify, **kwargs)
    pool = getattr(transport, "_pool", None)
    if not isinstance(pool, _httpcore.ConnectionPool) or not hasattr(pool, "_network_backend"):
        raise RuntimeError("httpcore exposes no pool network backend; cannot pin "
                           "connections, refusing to build an unpinned client")
    pool._network_backend = _PinnedBackend(pool._network_backend, loopback_ok=loopback_ok)
    return transport


# ── the CGNAT / tailnet floor (#5025) ───────────────────────────────────────

#: RFC 6598 shared address space. Tailscale numbers every tailnet peer from it
#: (this box is 100.105.113.88), and `ipaddress` calls it neither private nor
#: global, so `_PRIVATE_ADDR_FLAGS` alone let a fetched page name a tailnet peer —
#: or this machine by its tailnet address, which bypasses the loopback rules — as
#: a public destination. The comment above the flags claimed otherwise until
#: 2026-12-09.
_SHARED_ADDRESS_SPACE = ipaddress.ip_network("100.64.0.0/10")


def _floored_addr(parsed) -> bool:
    """True when an address object is one no unattended fetch may reach.

    The `_PRIVATE_ADDR_FLAGS` classes, plus the shared (CGNAT/tailnet) range, and
    the same answer for an IPv4-mapped IPv6 spelling (`::ffff:100.64.0.1`,
    `::ffff:10.0.0.1`), which would otherwise be judged by IPv6 rules.
    """
    if any(getattr(parsed, flag, False) for flag in _PRIVATE_ADDR_FLAGS):
        return True
    mapped = getattr(parsed, "ipv4_mapped", None)
    if mapped is not None:
        return _floored_addr(mapped)
    return parsed.version == 4 and parsed in _SHARED_ADDRESS_SPACE


# ── errands (appended; `scope_context` calls this for an `errand` row) ──────

def _errand_payload(source: str, item_id: str) -> dict:
    """`{"errand_id": …}` for an `errand` queue row, so `scope_context` derives the
    same `worker:errand:<id>` scope the pool binds (`grant_scope_for_source`): a
    destination grant Alan mints for one errand is then readable on this side too.
    Any other source, or an unreadable row, gets `{}` — the source-wide scope."""
    if source != "errand" or not str(item_id).isdigit():
        return {}
    conn = _connect(create=False)
    if conn is None:
        return {}
    try:
        row = conn.execute("SELECT payload_json FROM queue WHERE id=?",
                           (int(item_id),)).fetchone()
        payload = json.loads(row[0]) if row and row[0] else {}
    except (sqlite3.Error, ValueError, TypeError):
        return {}
    finally:
        conn.close()
    errand_id = payload.get("errand_id") if isinstance(payload, dict) else None
    return {"errand_id": errand_id} if errand_id is not None else {}
