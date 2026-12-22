"""A background turn may not restart, stop, or hand-boot an engine or a service.

Hand-booting covers the launcher script: `bash agent-services/bin/start-djev.sh`
is how supervisorctl itself starts that program, and the env prefix a caller
adds (`MOE_BACKEND=triton … `) is the lever set, so a hand-boot is a bespoke
restart of a live engine and not a new command. #1363, 2026-09-22: the djev
kernel sweep (#1361) is person-attended precisely because every trial boots a
variant into the GPU 2 ranker, and until then this guard named one of the seven
launchers supervisor owns — the sweep was unblocked only because the ports were
busy, which is an accident, not an enforcement.

On 2026-09-17 at 00:37Z an autocode turn, continued by hand after its round
had been reaped, ran `round restart --only agent-llm-primary` from Bash to
fix a grader that had returned empty output. The restart was the right
diagnosis and the wrong actor: it took the primary down for five minutes,
killed every turn in flight including the one that issued it, and left the
round it had just reopened with no owner. The loop then read that round as
open until a human aborted it.

Service control belongs to a person or to the promoter, both of which go
through the guardian's pause lease. A worker, autonomy or bench session gets
a refusal here instead, at both enforcement points `safety.check_bash_command`
has (the harness hook and the aggregator's dispatch), keyed on the session id
the way `_tool_sandbox` keys its read-only rule: a four-part id
(`20260916_165238_autocode_1b1a`) is a background run, a `task:*` id is
whatever its parent is, and a chat's three-part id is never refused.

The flag form is the same act, and now counts as it (#2541, 2026-10-11): systemd's
`enable --now` and `reenable --now` START a unit and `disable --now` STOPS one, so the
label is the operation performed — `systemctl start` for the first two, `systemctl stop`
for the third — one predicate in `now_unit_operation` behind all three axes. Every axis
used to key on the literal verb word — `enable` and `disable` are not in
`_SYSTEMCTL_VERBS` and `--now` is a flag — so `systemctl --user disable --now
agent-supervisord.service` answered tier 1 with no label and no refusal while
`systemctl --user stop agent-supervisord.service` was refused. That is the stop half
of a supervised-stack restart, which is exactly what the hardening above exists to
stop, arriving through a hyphen. The pass that survives is the one #2537 documents:
`--now` against a `.timer` ARMS a schedule rather than starting a unit, so
`systemctl --user enable --now <name>.timer` stays reachable for an unattended turn —
it is the command `scripts/maintenance/check-unit-enabledness.sh`'s FAIL line and
SETUP.md print for it. A bare `enable`/`disable` without `--now` changes only unit-file
state and is untouched.

Read-only forms stay allowed — `supervisorctl status`, `systemctl status`,
`round status` — so a turn can still see what is running.
"""

from __future__ import annotations

import logging
import re
from typing import Callable

logger = logging.getLogger("lloyd-harness-service-control")

#: The three answers `classify_session` gives. A `task:*` id is NOT a chat id, so
#: a resolver that cannot say who its parent is has not established that it is
#: attended; collapsing that to "attended" is what let one registry miss grant a
#: worker subagent the chat surface (#1961).
ATTENDED = "attended"
BACKGROUND = "background"
UNKNOWN = "unknown"

#: One shared spelling for the miss, because four guards ask the same question and
#: a per-guard wording would let a systematic miss look like four clean windows.
MISS_EVENT = "guard_parent_unresolved"

# The verbs that change a service's state. `status`, `tail`, `pid`, `maintail`
# and the like are not here on purpose.
_SUPERVISOR_VERBS = frozenset({"restart", "stop", "start", "signal", "shutdown", "reload",
                               "update", "remove", "add", "clear"})
_SYSTEMCTL_VERBS = frozenset({"restart", "stop", "start", "kill", "reload", "reload-or-restart",
                              "try-restart", "daemon-reload", "isolate", "reset-failed"})
#: The three systemctl verbs that change a unit's configuration — and therefore absent
#: from `_SYSTEMCTL_VERBS` — together with what each one becomes when `--now` sits on
#: the same command line: systemd starts or stops the unit as well. #2541, measured at
#: 01d0082b: `systemctl --user disable --now agent-supervisord.service` answered tier 1
#: with no label and no refusal, which is the stop half of a supervised-stack restart
#: the bare `stop` verb is refused for. Public because the durable-external tier table
#: in `app/harness/safety.py` builds its pattern from this map: one set of words, so
#: the grant axis and the hard-deny axis cannot disagree about what `--now` means.
SYSTEMCTL_NOW_VERBS = {"enable": "start", "reenable": "start", "disable": "stop"}
#: Every systemd unit type that can name itself in a command. Only a token carrying one
#: of these suffixes can claim the exemption below, on either axis.
_SYSTEMD_UNIT_TYPES = ("service", "socket", "target", "automount", "mount", "swap",
                       "path", "slice", "scope", "device", "timer")
#: The unit type whose `--now` is not a unit operation worth denying. Arming a timer IS
#: the remediation: `check-unit-enabledness.sh`'s FAIL line prints `systemctl --user
#: enable --now <name>.timer` and SETUP.md carries the route, so denying it would have
#: a watchdog print a command its own reader cannot run (#2537, and the scope call the
#: item settles — `enable --now <service>` is needed by nothing unattended, while
#: `install-services.sh` and SETUP.md name the service form only as an echoed line a
#: person runs, and a chat session is never refused here). `disable --now <timer>`
#: unarms and kills nothing in flight, which is what this guard exists to stop. The
#: tier table omits exactly this suffix from its unit-type list; a test pins that.
SYSTEMCTL_NOW_UNIT_EXEMPT = ".timer"
#: systemd's own two spellings of the flag (`-N` is its short form). A bundled
#: `-Nf` is the same limit the tier table documents for every other flag shape.
SYSTEMCTL_NOW_FLAGS = frozenset({"--now", "-N"})


def _now_flag_present(tokens: list[str]) -> bool:
    """Whether a `--now` flag is among these argv tokens."""
    return any(t in SYSTEMCTL_NOW_FLAGS or t.startswith("--now=") for t in tokens)


def now_unit_operation(verb: str | None, units: list[str]) -> str | None:
    """What a `--now` command line performs: `start`, `stop`, or None.

    None means this is not a `--now` unit operation — no verb from
    `SYSTEMCTL_NOW_VERBS`, no `--now` verb at all — or that every unit named on it is
    the exempt type (`SYSTEMCTL_NOW_UNIT_EXEMPT`), which is arming, not a unit start.
    A command naming no unit is the operation, not the exemption: the guard's own
    docstring says `UNKNOWN` is refused because attended must be evidenced, and a
    half-typed command line is not evidence of an arming.

    ONE predicate for all three axes. The argv parser (`_segment_label`), the
    interpreter one-liner scan (`_interpreter_now_form`) and the durable-external tier
    table in `safety.py` all read the same map, because #2541's defect was precisely
    that three places each keyed on the literal word `start` and none on the flag.
    """
    if verb not in SYSTEMCTL_NOW_VERBS:
        return None
    # Only a token that SAYS WHICH KIND of systemd unit it is can grant the exemption.
    # The argv axis rarely needs this (its tokens are real argv), but on the one-liner
    # axis the window after `systemctl` is arbitrary source text, and reading every
    # non-flag token as a unit made `['…','enable','--now','lloyd-cert-renew.timer'])
    # followed by any trailing code` carry a second "unit" that was not a unit at all —
    # the exempt arming route over-refused, which is the failure mode #2537 exists to
    # prevent. A name with no type suffix still cannot claim it: `systemctl enable --now
    # foo` has no unit proven, so it stays the operation.
    named = [u for u in units if any(u.endswith(f".{t}") for t in _SYSTEMD_UNIT_TYPES)]
    if named and all(u.endswith(SYSTEMCTL_NOW_UNIT_EXEMPT) for u in named):
        return None
    return SYSTEMCTL_NOW_VERBS[verb]


def _systemctl_now_argv(argv: list[str]) -> str | None:
    """The `--now` form of one `systemctl` argv, as the verb it performs."""
    if not _now_flag_present(argv[1:]):
        return None
    verb = next((a for a in argv[1:] if a in SYSTEMCTL_NOW_VERBS), None)
    # Anything on the command line that is not a flag and not the verb is a unit this
    # invocation acts on. systemd flags that take a separate value (`--root /path`) can
    # land in here and read as a unit, which can only cost the exemption, never grant
    # it — the conservative side for a guard.
    units = [a for a in argv[1:] if not a.startswith("-") and a not in SYSTEMCTL_NOW_VERBS]
    return now_unit_operation(verb, units)
_ROUND_VERBS = frozenset({"restart", "recover"})
# `round land` in the foreground of a worker turn. Not a service verb, and
# refused for a different reason: the landing waits for the backend to go
# idle, and the turn that ran it IS what keeps it busy, under a Bash timeout
# that then kills it. On 2026-09-17 #1179's turn ran `timeout 120 … round
# land`; the promoter died at 120 s waiting for that very turn, the reaper
# closed a round with nine green rungs, and the item read as `spent`.
# `automod_land` spawns it detached and the turn ends.
_ROUND_LAND_VERB = "land"
_ENGINE_PROCESS_WORDS = ("vllm", "llama-server", "llama_server", "uvicorn", "server.py",
                         "supervisord", "lloyd-mcp", "agent_mcp")
# Every launcher the supervisor itself owns, plus the armed-boot wrapper for
# the primary. Hand-running one of these IS service control: the program is
# already running under supervisorctl, and the script carries the environment
# the boot will use. The corpus is `command=` in
# `agent-services/supervisor/conf.d/*.conf` — and
# tests/test_service_control_guard.py enumerates those confs and refuses this
# list for falling behind, which is the point: measured 2026-09-22 the confs
# named 7 launchers and this set named one of them, so a background turn asking
# `bash agent-services/bin/start-djev.sh` was answered ALLOWED and #1361's
# kernel sweep was unguarded only because :8010/:8011 were already occupied.
# A hand-boot of `start-djev.sh` is also the route by which a round could put a
# *chosen kernel variant* onto the single-tenant GPU 2 ranker, which is the
# restart an attended window owns (#1363).
_LAUNCHERS = frozenset({
    "flash-next-run-arm.sh",        # armed boot of agent-llm-primary (not a conf target)
    "start-qwen38-flash-next.sh", "start-nemochonk-primary.sh", "start-nemochonk.sh",  # agent-llm-primary: revert target, launcher, its engine half
    "start-secondary.sh",           # agent-llm-secondary
    "start-djev.sh",                # agent-djev — the GPU 2 recall ranker
    "start-qwen3-tts.sh",           # agent-tts
    "start-qwen3-tts-omni.sh",      # agent-tts-omni — :8093, GPU 3 (conf added by 11fedc3d)
    "start-livekit-server.sh",      # agent-livekit-server
    "start-obsidian-sync.sh",       # agent-obsidian-sync
    "qmd-watcher.sh",               # agent-qmd-watcher
})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
_PYTHONS = frozenset({"python", "python3"})
_MAX_DEPTH = 3
#: Shell flags that parse a script without running it. The launcher rule below
#: refuses `bash <launcher>`, and until #1363's review it refused it only when
#: the path came first: the recursion that finds the launcher name was reached
#: with `-e`/`-x`/`-o` sitting in argv[0], which matches nothing, so any flag
#: that *does* execute the script was a way round the rule. Anything not on this
#: list is assumed to execute, because the non-executing set is the one thing
#: about a shell flag that is knowable — `bash -n` (a round lints the script with
#: it, and the #1361 window reads these files) and nothing else here.
_NOEXEC_SHELL_FLAGS = frozenset({"-n", "--noexec"})
#: Launcher names without the extension: a supervised launcher's own shell stays
#: running while its engine lives (`/bin/bash /home/…/start-djev.sh`, pid 465455
#: on this host at 09:22Z), so killing that shell leaves supervisor watching a
#: corpse while the vLLM child keeps holding :8010.
_LAUNCHER_STEMS = tuple(n[:-3] for n in sorted(_LAUNCHERS) if n.endswith(".sh"))
_INTERPRETER_FORM = re.compile(
    r"\b(supervisorctl|systemctl|scripts\.automod\.round|round\.py)\b\W+(?:[\w.:/-]+\W+){0,6}?"
    r"(restart|stop|start|signal|shutdown|reload|update|kill|daemon-reload|recover)\b")
#: The `--now` counterpart, for when the command is data rather than argv:
#: `subprocess.run(['systemctl','--user','enable','--now','lloyd-egress-window.service'])`
#: (#2541). `_INTERPRETER_FORM` needs a verb WORD, so the flag form walked through this
#: branch unlabelled while the same list carrying `start` was refused. It captures the
#: window after the program word and lets `now_unit_operation` decide, so the `.timer`
#: exemption is applied to a one-liner exactly as it is to an argv.
_INTERPRETER_NOW_FORM = re.compile(r"\b(systemctl)\b([\s\S]{0,160})")
#: An argv-ish token inside source text: quotes, brackets and commas are separators, so
#: `'--now'` and `'lloyd-egress-window.service'` come out as the tokens they are.
_SOURCE_TOKEN = re.compile(r"[A-Za-z0-9_@./:+-]+")


def _interpreter_now_form(text: str) -> str | None:
    """A `--now` unit operation hidden inside another language's source text."""
    for m in _INTERPRETER_NOW_FORM.finditer(text):
        tokens = _SOURCE_TOKEN.findall(m.group(2))
        if not _now_flag_present(tokens):
            continue
        verb = next((t for t in tokens if t in SYSTEMCTL_NOW_VERBS), None)
        units = [t for t in tokens if not t.startswith("-") and t not in SYSTEMCTL_NOW_VERBS]
        operation = now_unit_operation(verb, units)
        if operation:
            return f"systemctl {operation} (in a one-liner)"
    return None


def _proc_identity(cmdline: str) -> str:
    """The part of a `/proc/<pid>/cmdline` that says what the process *is*: the
    interpreter and what it was pointed at, or, for `python -m pkg.mod`, the
    module. The primary engine runs as `.venvs/.../python -m
    vllm.entrypoints.openai.api_server --port 8096`, the djev engine as
    `.venvs/vllm-djev/bin/vllm serve … --port 8010`, and its structured front as
    `python …/server/structured_server.py --upstream http://127.0.0.1:8010`, so
    the two-word window is what names all three without dragging in the prompt
    text of whatever process happens to mention them."""
    fields = [f for f in cmdline.split("\0") if f]
    if len(fields) >= 3 and fields[1] == "-m":
        return f"{fields[0]} {fields[2]}"
    return " ".join(fields[:2])


def _is_engine_identity(identity: str) -> bool:
    """Whether a process identity names an engine or a supervised launcher.

    Matched against what the process *is* (`_proc_identity`), not its whole
    command line, so `kill <pid>` of a turn that happens to be running
    `grep -r vllm logs/` is not read as killing the ranker. It deliberately
    reuses `_ENGINE_PROCESS_WORDS`, the same set `pkill`/`killall` are matched
    against below: those words already count `server.py` and `agent_mcp` as
    processes a background turn may not pattern-kill, and `kill <pid>` is the
    same act through a different door — one list, so the two doors cannot
    disagree about what an engine is."""
    import os
    if any(n in identity for n in _ENGINE_PROCESS_WORDS):
        return True
    words = identity.split()
    if not words:
        return False
    return (os.path.basename(words[-1]) in _LAUNCHERS
            or any(stem in identity for stem in _LAUNCHER_STEMS))


def _read_cmdline(pid: str) -> str | None:
    """`/proc/<pid>/cmdline`, NULs intact, or None if it cannot be read."""
    from pathlib import Path
    try:
        return Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode("utf-8", "replace")
    except (OSError, ValueError):
        return None


def _pid_is_engine(pid: str) -> bool:
    """Whether the live process with this pid is an engine. A pid that cannot be
    read is not refused: no such process, one owned by someone else's namespace,
    or a job-control spec — refusing those would turn a guard that names its
    evidence into a guard that refuses arithmetic."""
    cmdline = _read_cmdline(pid)
    return cmdline is not None and _is_engine_identity(_proc_identity(cmdline))


def _segment_label(argv: list[str], depth: int) -> str | None:
    """The service-control form one simple command is, or None. Parsed with
    `protected_paths`' tokeniser so a quoted mention (`grep 'supervisorctl
    restart' CLAUDE.md`) is an argument to grep, not a command."""
    import os
    from app.harness.protected_paths import _strip_wrappers
    argv, _ = _strip_wrappers(list(argv))
    if not argv:
        return None
    base = os.path.basename(argv[0])
    if base in _SHELLS:
        if "-c" in argv[1:]:
            i = argv.index("-c", 1)
            inner = argv[i + 1] if i + 1 < len(argv) else ""
            return find_service_control(inner, _depth=depth + 1)
        operands = [t for t in argv[1:] if not t.startswith("-")]
        flags = [t for t in argv[1:] if t.startswith("-")]
        if flags and all(f in _NOEXEC_SHELL_FLAGS for f in flags):
            # `bash -n launcher.sh` parses and exits, which is how a round lints
            # a script it has just read. Only the wholly-inert flag set gets this:
            # the recursion below used to be reached with whatever flag was in
            # argv[1], so `-e`, `-x` and `-o pipefail` — all of which run the
            # script — were indistinguishable from `-n` and answered ALLOWED
            # (#1363's review named the shape).
            return None
        launched = next((t for t in operands if os.path.basename(t) in _LAUNCHERS), None)
        if launched is not None:
            return f"engine launcher {os.path.basename(launched)}"
        return _segment_label(argv[1:], depth) if len(argv) > 1 else None
    if base == "supervisorctl":
        verb = next((a for a in argv[1:] if a in _SUPERVISOR_VERBS), None)
        return f"supervisorctl {verb}" if verb else None
    if base == "systemctl":
        verb = next((a for a in argv[1:] if a in _SYSTEMCTL_VERBS), None)
        if verb:
            return f"systemctl {verb}"
        # No verb word: the flag form of the same operation (#2541).
        operation = _systemctl_now_argv(argv)
        return f"systemctl {operation}" if operation else None
    if base in _PYTHONS or base.startswith("python3.") or base.endswith("round.py"):
        rest = argv[1:] if not base.endswith("round.py") else argv
        if "-c" in rest:
            i = rest.index("-c")
            return find_service_control(rest[i + 1] if i + 1 < len(rest) else "", _depth=depth + 1)
        is_round = base.endswith("round.py") or any(
            a == "scripts.automod.round" or a.endswith("/round.py") for a in rest)
        if is_round:
            verb = next((a for a in rest if a in _ROUND_VERBS), None)
            if verb is None and _ROUND_LAND_VERB in rest and "--dry-run" not in rest:
                verb = _ROUND_LAND_VERB
            return f"round {verb}" if verb else None
        return None
    if base in ("pkill", "killall"):
        for a in argv[1:]:
            if any(w in a for w in _ENGINE_PROCESS_WORDS) or any(
                    s in a for s in _LAUNCHER_STEMS):
                return f"{base} {a[:40]}"
        return None
    if base == "kill":
        # The other door to the same process (#1363's review): `pkill -f
        # 'vllm.entrypoints'` was refused while `kill 465524` — the pid of that
        # very engine — was answered ALLOWED, and a worker turn learns pids from
        # `pgrep`, which stays allowed. The target is resolved from its own
        # `/proc/<pid>/cmdline` rather than guessed at, so the refusal can name
        # what it is protecting and an ordinary `kill` of a stray build process
        # is not caught.
        for a in argv[1:]:
            if a.isdigit() and _pid_is_engine(a):
                return f"kill engine pid {a}"
        return None
    if base in _LAUNCHERS:
        return f"engine launcher {base}"
    return None


def is_background_session_id(session_id: str) -> bool:
    """The id-shape rule `sessions_io` uses for its listings: four parts,
    an 8-digit date and a 6-digit time. A chat id has three parts."""
    from app.sessions_io import is_background_session_name
    return is_background_session_name(str(session_id or ""))


def is_background_session(session_id: str, *,
                          parent_of: Callable[[str], str | None] | None = None) -> bool:
    """`is_background_session_id`, plus a `task:*` subagent classified by its
    parent (`parent_of` resolves it; without a resolver a subagent is not
    refused — the parent's own Bash still is)."""
    sid = str(session_id or "")
    if not sid:
        return False
    if sid.startswith("task:"):
        if parent_of is None:
            return False
        parent = parent_of(sid)
        return bool(parent and parent != sid and is_background_session(parent, parent_of=parent_of))
    return is_background_session_id(sid)


def classify_session(session_id: str, *,
                     parent_of: Callable[[str], str | None] | None = None,
                     guard: str = "") -> str:
    """`ATTENDED`, `BACKGROUND` or `UNKNOWN` for this session id (#1961).

    The three-way form exists because one boolean was handed to four guards that
    want opposite things on a miss. `is_background_session` answers "is this an
    unattended turn", and its False covers both "a person is reading this" and "I
    could not tell" — so a `task:*` id whose parent does not resolve read as a
    chat session and was handed the desktop surface, the engine-restart pass, and
    an unattended install-provenance bypass, all from one registry row.

    `UNKNOWN` is the third answer and it is only ever a `task:*` id: a `task:`
    session is minted by the Task tool and is never the attended surface, so when
    no resolver was supplied, the resolver returns None, it returns the id itself
    (a self-parent is not an ancestry), or it raises, the guard picks its own side
    instead of inheriting the fail-open. A non-`task:` id resolves from its own
    shape and can therefore never be unknown.

    `guard` names the caller in the miss record, so a systematic miss is
    attributable rather than reading as four clean windows.
    """
    sid = str(session_id or "")
    if not sid:
        # No id at all is not a session anyone can attribute privileges to, and
        # every call site already treats an empty id as "no guard applies".
        return ATTENDED
    if not sid.startswith("task:"):
        return BACKGROUND if is_background_session_id(sid) else ATTENDED
    if parent_of is None:
        _record_miss(sid, guard, "no resolver supplied")
        return UNKNOWN
    try:
        parent = parent_of(sid)
    except Exception as exc:  # noqa: BLE001 - a raising resolver is a miss
        _record_miss(sid, guard, f"resolver raised {type(exc).__name__}")
        return UNKNOWN
    if not parent or parent == sid:
        _record_miss(sid, guard, "resolver returned no parent" if not parent
                     else "resolver returned the id itself")
        return UNKNOWN
    return classify_session(parent, parent_of=parent_of, guard=guard)


def _record_miss(session_id: str, guard: str, why: str) -> None:
    """Say out loud that a guard could not classify a subagent.

    Silent today, which is the epistemic half of the bug: a resolver that misses
    on every dispatch looks exactly like a window with no misses. One WARNING per
    lookup, naming the id, the guard that asked and why the resolution failed —
    countable from `server.err` with
    `grep -c guard_parent_unresolved`, and the reason is in the same line so a
    `no resolver supplied` (a call site that forgot to pass one) is not confused
    with a registry eviction.
    """
    logger.warning("[guards] %s session=%s guard=%s: %s — the guard has to pick "
                   "its own side; a desktop or service-control guard refuses",
                   MISS_EVENT, session_id, guard or "unspecified", why)


def find_service_control(command: str, *, _depth: int = 0) -> str | None:
    """The first service-control form in `command`, as a short label, or None.

    Every simple command in the string is checked (pipes, `&&`, `;`, `&`,
    subshells), wrappers are peeled (`sudo`, `nohup`, `timeout`, env
    assignments), and a `bash -c` / `python -c` one-liner is scanned inside,
    three levels deep."""
    text = str(command or "")
    if not text or _depth > _MAX_DEPTH:
        return None
    from app.harness.protected_paths import _segments, _tokens
    for argv in _segments(_tokens(text)):
        label = _segment_label(argv, _depth)
        if label:
            return label
    if _depth > 0:
        # Inside an interpreter one-liner the command is data, not argv:
        # `subprocess.run(["supervisorctl", "restart", ...])`. A word-distance
        # match on the program name and a verb is the best reading there.
        m = _INTERPRETER_FORM.search(text)
        if m:
            return f"{m.group(1)} {m.group(2)} (in a one-liner)"
        # Same branch, flag form: the verb word is absent, so `_INTERPRETER_FORM` above
        # cannot see it (#2541). Read after it, never instead of it, so a one-liner
        # carrying a real verb keeps the label it has always had.
        now = _interpreter_now_form(text)
        if now:
            return now
    return None


def check_service_control(command: str, session_id: str | None, *,
                          parent_of: Callable[[str], str | None] | None = None) -> str | None:
    """Reason to refuse `command` for `session_id`, or None.

    A background session is refused, and only for a state-changing service verb.
    A chat session is never refused here: a person restarting the stack from
    Mission Control is the intended operator.

    An `UNKNOWN` `task:*` id is refused too (#1961). The rule exists to stop an
    unattended turn killing the engine, and a subagent whose parent row cannot be
    read is not the attended surface — it is a `Task:` child, which is only ever
    reached from a worker, a schedule or a pool. Attended is a claim this function
    now requires evidence for, not a default it grants on a miss.
    """
    if not session_id or classify_session(session_id, parent_of=parent_of,
                                          guard="service_control") is ATTENDED:
        return None
    label = find_service_control(command)
    if not label:
        return None
    if label.startswith("engine launcher "):
        # Not the generic sentence: a launcher is not a restart or a stop, and
        # the turn reading this one was about to start a second engine. Saying
        # "may not restart a service" to a turn that typed `bash start-djev.sh`
        # leaves it believing the rule is about supervisorctl and the script is
        # still a way to do the same thing.
        return (f"{label} from background session {session_id}: that script boots a "
                f"program supervisorctl already owns, so hand-running it races the live "
                f"process — and with an environment of your choosing, it is an unattended "
                f"engine restart on whatever card that engine holds (GPU 2 is "
                f"single-tenant). Report the need on the item and leave the boot to a "
                f"person or the promoter")
    if label == f"round {_ROUND_LAND_VERB}":
        return (f"round land from background session {session_id}: a landing run in the "
                f"foreground of your own turn waits for that turn to end and is killed by "
                f"the Bash timeout first. Call the `automod_land` tool — it spawns the "
                f"landing detached — and END YOUR TURN")
    return (f"{label} from background session {session_id}: a worker turn may not restart "
            f"or stop an engine or a service (it kills every turn in flight, its own "
            f"included); report the need on the item and leave the restart to a person "
            f"or the promoter")
