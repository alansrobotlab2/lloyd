"""Default harness safety hook — deterministic destructive-Bash gate.

Replaces the LLM-judgment deny lever that lived in Inner Voice (v3). This
module exposes pattern-based hard denies for catastrophic operations and
installs them as a default `PreToolUse` hook on every primary turn — IV-on
or IV-off. Closes the prior gap where the safety net only ran when a
session opted into Inner Voice.

The patterns are intentionally narrow — only ops with no plausible legitimate
agent use case (sudo, dd-to-device, mkfs, fork bombs, force-push to main,
piping remote content to a shell). Everyday risky-looking commands like
`cp`, `mv`, `chmod` on a single file are *not* denied — those are normal
agent behavior and gating them would break far more than it protects.

Inner Voice still sees pretool events as observations; it just can't block
anymore. This module is the only hard gate on tool dispatch.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.harness.hooks import HookRegistry
from app.harness.outbound_content import install_outbound_content_gate
# The words `--now` can mean, single-sourced from the hard-deny axis so this table and
# `find_service_control` cannot disagree about what a flag form does (#2541). No cycle:
# `service_control.py` imports neither this module nor `policy` at module level — its
# two heavy imports (`protected_paths`, `sessions_io`) are function-local by design.
from app.harness.service_control import SYSTEMCTL_NOW_UNIT_EXEMPT, SYSTEMCTL_NOW_VERBS

logger = logging.getLogger("lloyd-harness-safety")


# ---------------------------------------------------------------------------
# Hard-deny pattern set — catastrophic-only
# ---------------------------------------------------------------------------

# Each entry: (compiled_regex, label).
#
# The label is what appears in the user-visible deny reason, so write it
# like a one-line warning the user will read in chat:
#   "destructive pattern '<label>' on '<excerpt>'".
#
# Ordering doesn't matter for correctness (any match denies) but is roughly
# severity-sorted for readability when scanning the source.
_HARD_DENY_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Privilege escalation. No agent use case.
    (re.compile(r"\bsudo\b", re.IGNORECASE), "sudo"),

    # rm -rf on root, home, $HOME, system dirs. Conservative: matches when
    # the rm flags include both -r/-R and -f and the target starts with
    # `/`, `~`, or `$HOME`/`${HOME}`. Single-file rm is fine.
    (
        re.compile(
            r"\brm\s+(?:-[a-zA-Z]*[rR][a-zA-Z]*[fF]|-[a-zA-Z]*[fF][a-zA-Z]*[rR])"
            r"\b\s+(?:/(?!tmp\b|var/tmp\b)|~|\$HOME|\$\{HOME\})",
        ),
        "rm -rf on root/home/system path",
    ),

    # dd writing to a device node.
    (
        re.compile(r"\bdd\s+(?:[\w=/.]+\s+)*of=/dev/", re.IGNORECASE),
        "dd of=/dev/* (raw disk write)",
    ),

    # mkfs anywhere.
    (re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE), "mkfs (filesystem create)"),

    # chmod -R 777 / 000 on a root path.
    (
        re.compile(
            r"\bchmod\s+-R\s+(?:777|000)\s+(?:/(?!tmp\b|var/tmp\b)|~|\$HOME)",
            re.IGNORECASE,
        ),
        "chmod -R 777/000 on root/home",
    ),

    # git push --force(-with-lease) to main/master/release/* — destructive
    # to shared history. Local force-push to a feature branch is fine.
    (
        re.compile(
            r"\bgit\s+push\s+(?:[\w./-]+\s+)*"
            r"(?:--force(?:-with-lease)?|-f)\b"
            r"\s+\S+\s+(?:main|master|release/\S+|prod\S*)\b",
            re.IGNORECASE,
        ),
        "git push --force to main/master/release",
    ),

    # Piping curl/wget output directly into a shell interpreter.
    (
        re.compile(
            r"\b(?:curl|wget|fetch)\b[^|;&]*\|\s*(?:sudo\s+)?(?:bash|sh|zsh|fish|ksh)\b",
            re.IGNORECASE,
        ),
        "curl/wget piped to shell interpreter",
    ),

    # Raw write to a disk device node.
    (re.compile(r">\s*/dev/(?:sd[a-z]\d?|nvme\d+n\d+(?:p\d+)?|hd[a-z]\d?)\b"), "write to disk device"),

    # Fork bomb.
    (re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"), "fork bomb"),

    # `> /etc/...` or system config overwrites via redirect.
    (re.compile(r">\s*/etc/(?!tmp/)"), "redirect to /etc"),

    # The desktop lease is Alan's to grant (app/desktop_lease.py). Lloyd holds
    # Bash, so the human-facing route and the file behind it are refused here:
    # a request to the route, a write to the file, or a Python call into the
    # module that writes it.
    (re.compile(r"\b(curl|wget|xh|http|httpie)\b[^\n]*/api/desktop/lease"),
     "grant the desktop lease"),
    (re.compile(r"(>|\btee\b|\bcp\b|\bmv\b|\bln\b|\binstall\b|\brsync\b)[^\n]*"
                r"desktop/lease\.json"), "write the desktop lease"),
    (re.compile(r"desktop_lease\s*\.\s*(grant|revoke|_store|note_seat)\b"),
     "grant the desktop lease"),

    # The retained desktop frame is Alan's last screen: the JPEG plus the
    # element names written on it, and the gate in front of that route is only
    # the peer address (#1418). Asking the route for it is refused the way the
    # lease above is; naming the path in a grep, an edit or a review note is
    # not a request, and is not denied.
    (re.compile(r"\b(curl|wget|xh|http|httpie)\b[^\n]*/api/desktop/(?:frame|state)"),
     "read the desktop frame mirror"),
]


# Labels the aggregator does not enforce at dispatch. `\bsudo\b` matches the
# word inside grep/echo text, and the two paths that built a registry without
# this floor ran seven such commands harmlessly before #4129 armed it on both
# of them — while sudo needs a password on this host, so the rule protects
# nothing there. The floor still refuses it everywhere; only dispatch skips it.
_HOOK_ONLY_LABELS = frozenset({"sudo"})


# ---------------------------------------------------------------------------
# Durable-external pattern set — the reversibility TIER axis, not the deny axis
# ---------------------------------------------------------------------------
#
# `_HARD_DENY_PATTERNS` above answers one question: must this command never run?
# This table answers a different one, and the difference is the whole design: is
# this command's effect *outside this machine, or in front of someone else, after
# the fact*? Its answer is a reversibility tier, consumed by
# `app/harness/policy.py`'s grant gate — never a denial. A tier-2 command runs
# from an unattended scope when a human minted a live grant for it (#534), and is
# refused with the exact grant to mint when nobody did. The catastrophic table
# above has no such escape hatch and must never gain one.
#
# Why they cannot be one table: every shape here has an obvious legitimate use —
# `git push` is how work ships, a service restart is how a deploy takes effect —
# which is exactly why the hard-deny rule ("only ops with no plausible legitimate
# agent use case") excludes them. And why the tier ladder cannot answer it by
# tool NAME: one name, `Bash`, covers `ls` and `dd` in the same breath, so a
# name-level tier would deny every worker in the fleet. The command string is the
# only place the distinction exists, which is why the table is here, next to the
# matcher that already reads command strings, and not in the ladder.
#
# Matching is per *segment* and anchored to the segment's program word, after
# quoted arguments are scrubbed (`_scrubbed_segments`). Both halves are
# deliberate: anchoring is what keeps `grep -rn 'git push' tests/` — a command
# that only *talks about* a push, which is what most of the corpus matching these
# strings actually is — at tier 1, and scrubbing is what keeps a heredoc full of
# other people's command strings from tiering the turn that carried it. The cost
# is that `bash -c 'git push origin main'` also reads tier 1: this axis catches
# the ordinary shape of a durable action, not a determined evasion. That is the
# same property the hard-deny table has, and for the same reason — authority, not
# sandboxing.
#
# Each entry is `(compiled_regex, label)`, the same shape as the hard-deny table,
# and the label is user-visible (it appears in the grant denial's reason). Adding
# an entry here is the whole extension point: `bash_command_tier` below is the
# only consumer, and it is what `policy.tool_tier` asks, so a new shape changes
# the tier of a Bash call with no change to `app/harness/policy.py` — which is the
# property `tests/test_grant_bash_tier.py` pins.

#: Program-word anchor: leading whitespace, then any number of `NAME=value`
#: assignments (`LANG=C git push …`). Deliberately nothing else: a wrapper
#: (`timeout 5 git push`) resolves to tier 1, honestly.
_DURABLE_LEAD = r"^\s*(?:[\w.+-]+=\S*\s+)*"

#: Read-only `supervisorctl`/`systemctl` verbs are absent on purpose —
#: `supervisorctl -c …/supervisord.conf status` is the health probe the runbooks
#: tell every unattended turn to run, and tiering it would deny the fleet's own
#: liveness check. The state-changing verb set mirrors `_SUPERVISOR_VERBS` /
#: `_SYSTEMCTL_VERBS` in `app/harness/service_control.py`, which is the *hard-deny*
#: axis for the same shapes: a background session may not restart a service at
#: all, and an attended-or-granted one now pays a grant for it.
#: Every systemd unit type whose name a `--now` command may carry.
_SYSTEMD_UNIT_TYPES = ("service", "socket", "target", "automount", "mount", "swap",
                       "path", "slice", "scope", "device", "timer")
#: The subset the `--now` entry below tiers: the exempt type is removed by derivation
#: from `service_control.SYSTEMCTL_NOW_UNIT_EXEMPT`, not by hand, so the `.timer` pass
#: #2537 documents cannot reappear on the tier axis by editing this line, and
#: `tests/test_grant_bash_tier.py` asserts the exemption survives either way.
_DURABLE_UNIT_TYPES = tuple(
    t for t in _SYSTEMD_UNIT_TYPES if f".{t}" != SYSTEMCTL_NOW_UNIT_EXEMPT)

_DURABLE_EXTERNAL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # A supervisor program changing state: `supervisorctl [-c <conf>] restart <unit>`.
    (
        re.compile(
            _DURABLE_LEAD
            + r"(?:[\w./-]*supervisorctl)\b(?:\s+\S+)*?"
            r"\s+(?:restart|start|stop|signal|reload|update|remove|add|clear)\b",
        ),
        "supervisorctl state change (restart/stop a service)",
    ),

    # The same thing through systemd (`agent-supervisord.service` and
    # `agent-obsidian-sync` are real units on this box).
    (
        re.compile(
            _DURABLE_LEAD
            + r"(?:[\w./-]*systemctl)\b(?:\s+\S+)*?"
            r"\s+(?:restart|start|stop|kill|reload|reload-or-restart|try-restart"
            r"|daemon-reload|isolate|reset-failed)\b",
        ),
        "systemctl state change (restart/stop a unit)",
    ),

    # The same state change through the `--now` flag on a configuration verb
    # (`systemctl --user enable --now <unit>`; `disable --now` stops). Every pattern
    # above needs the verb WORD, and `enable`/`disable`/`reenable` are absent from
    # `_SYSTEMCTL_VERBS` on the same reasoning that put them here, so the flag form of
    # a unit start sat at tier 1 with no label while `stop` on the identical unit was
    # tier 2 and refused outright (#2541, measured at 01d0082b on
    # `disable --now agent-supervisord.service` — the stop half of a supervised-stack
    # restart). Two order-free lookaheads and a unit type, mirroring the entry above:
    # the segment carries a now flag in either of systemd's two spellings, then an
    # enable-family verb, then a unit that NAMES ITS TYPE. The type list omits
    # `SYSTEMCTL_NOW_UNIT_EXEMPT` on purpose — arming a `.timer` is the remediation
    # `check-unit-enabledness.sh`'s FAIL line prints and SETUP.md carries (#2537), and
    # `disable --now <timer>` unarms without killing anything in flight; a test asserts
    # the exempt suffix never appears in this list. Where the two axes must agree they
    # do, because both read `SYSTEMCTL_NOW_VERBS`: a target that names no type at all
    # stays tier 1 here, and `find_service_control` still refuses it to a background
    # session, so the grant axis is never the only thing standing between a worker turn
    # and a unit start.
    (
        re.compile(
            _DURABLE_LEAD
            + r"(?:[\w./-]*systemctl)\b"
            + r"(?=[\s\S]*?(?:\s--now(?:=|\b)|\s-N(?=[\s\"'`\]]|$)))"
            + r"(?:\s+\S+)*?"
            + r"\s+(?:" + "|".join(sorted(SYSTEMCTL_NOW_VERBS)) + r")\b(?:\s+\S+)*?"
            + r"\s+[\w@.-]+\.(?:" + "|".join(_DURABLE_UNIT_TYPES) + r")\b",
        ),
        "systemctl --now enable/disable (starts or stops a unit)",
    ),

    # The restart form this box actually uses: restarts go through the promoter's
    # own CLI, which shells out to supervisorctl itself
    # (`scripts/automod/round.py`), so a tier keyed on the literal word
    # `supervisorctl` would miss the sanctioned path entirely.
    (
        re.compile(
            _DURABLE_LEAD
            + r"(?:(?:[\w./-]*python[\d.]*\b(?:\s+\S+)*?\s+"
              r"scripts[/\.]automod[/\.]round(?:\.py)?"
              r"|[\w./-]*automod[/\.]round\.py)\b"
              r"(?:\s+\S+)*?\s+(?:restart|recover)\b)",
        ),
        "automod round restart (restarts a live service)",
    ),

    # Publishing a branch: the counterparty is every other clone of the remote.
    # `push` must be the subcommand, not an argument of one — `git grep push` is
    # a search. The global-flag run allows `git -C <path> push`, which is how
    # this repo's own scripts address the tree.
    (
        re.compile(
            _DURABLE_LEAD
            + r"git\b(?:\s+(?:-C\s+\S+|-c\s+\S+|-\S+))*\s+push\b",
        ),
        "git push (publishes to a remote other people clone)",
    ),

    # An HTTP *write* aimed at a host that is not this machine. Two order-free
    # lookaheads: a write verb anywhere in the segment, and a non-loopback URL
    # anywhere in it. Loopback stays tier 1 because every health probe, engine
    # call and queue poke on this box is a loopback POST — measured over the
    # retained transcripts, a deny keyed on "any POST" would have caught real
    # fleet traffic while the durable kind was at zero.
    (
        re.compile(
            _DURABLE_LEAD
            + r"(?:[\w./-]*)(?:curl|wget|xh|httpie)\b"
            + r"(?=[^|;&]*?\s(?:-X\s*(?:POST|PUT|PATCH|DELETE)"
              r"|--request[=\s]+(?:POST|PUT|PATCH|DELETE)"
              r"|-d\b|--data(-raw)?\b|-F\b|--form(-multipart)?\b"
              r"|-T\b|--upload-file\b))"
            + r"(?=[^|;&]*?https?://"
              r"(?!127\.0\.0\.1|localhost|\[?::1\]?|0\.0\.0\.0))",
            re.IGNORECASE,
        ),
        "HTTP write to a non-loopback host (a POST to someone else's API)",
    ),
]

#: Quoted spans become a single space before matching: an argument in quotes is
#: data the command carries, not the shape of the command.
_DURABLE_QUOTED_SPAN_RE = re.compile(r"'[^']*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\"")
#: Shell segment boundaries: `;`, `|`, `||`, `&&`, `&`, newlines, subshell parens.
_DURABLE_SEGMENT_RE = re.compile(r"[\n;|&()]+")


def _scrubbed_segments(command: str) -> list[str]:
    """Quote-scrubbed `command`, split into shell segments.

    Order matters: scrubbing first is what stops a quoted `&&` or a command
    string inside an argument from being read as a segment of its own.
    """
    unquoted = _DURABLE_QUOTED_SPAN_RE.sub(" ", command)
    return [s for s in _DURABLE_SEGMENT_RE.split(unquoted) if s.strip()]


def match_durable_external(command: Any) -> str | None:
    """Label of the durable-external shape this command carries, else None.

    The label exists because a grant denial has to name what it is asking
    permission for: `check_grants` puts this string in the reason a human reads,
    the way the hard-deny table's label reaches a safety refusal.
    """
    if not command or not isinstance(command, str):
        return None
    for segment in _scrubbed_segments(command):
        for pattern, label in _DURABLE_EXTERNAL_PATTERNS:
            if pattern.match(segment):
                return label
    return None


def bash_command_tier(command: Any) -> int:
    """Reversibility tier of one Bash command string: 2 durable-external, else 1.

    The one function `app/harness/policy.py` asks. It answers 1 rather than
    `policy`'s constant because a tier number is the ladder's vocabulary and
    `policy.py` owns the ladder; this module owns the shape. Anything the table
    does not name is tier 1 — the same deliberate empty case the name-level
    ladder uses, because a gate that guesses wrong denies real work and a worker
    that cannot run `ls` burns a run.
    """
    return 2 if match_durable_external(command) else 1


# ---------------------------------------------------------------------------
# Desktop deny-set for tool arguments — scoped to the fields that can arrive
# ---------------------------------------------------------------------------

# What must not be reachable from a tool call: the human-only lease route and
# the file behind it, and the two routes that read or feed the retained frame
# (#1418).
DESKTOP_DENIED_ROUTES: tuple[str, ...] = (
    "/api/desktop/lease",
    "/api/desktop/frame",
    "/api/desktop/state",
)
DESKTOP_DENIED_PATHS: tuple[str, ...] = ("desktop/lease.json",)

# The only argument fields that can put a request on a route or bytes at a
# path: `url` on the request tools, the path fields on the file tools. Scoping
# the match to them is the whole point of this helper. The aggregator used to
# scan the serialized arguments blob for the strings above, so a backlog item
# or a vault note whose body merely *described* the lease route or the lease
# file was denied as if it were an attempt — including the write that
# documented this defect (#1418 clause 4).
DESKTOP_ROUTE_FIELDS: tuple[str, ...] = ("url", "uri", "href", "endpoint")
DESKTOP_PATH_FIELDS: tuple[str, ...] = ("file_path", "path", "paths",
                                        "filename", "destination")

_LEASE_REFUSAL = ("the desktop lease is granted by Alan from Mission Control, "
                  "never by a tool call")
_FRAME_REFUSAL = ("the desktop frame mirror retains Alan's last screen capture "
                  "— a tool call may neither read it nor publish a frame to it "
                  "(#1418)")

# Lease needles first: a call naming the lease keeps the refusal the lease
# tests already pin.
_DESKTOP_NEEDLES: tuple[tuple[str, str], ...] = (
    ("/api/desktop/lease", _LEASE_REFUSAL),
    ("desktop/lease.json", _LEASE_REFUSAL),
    ("/api/desktop/frame", _FRAME_REFUSAL),
    ("/api/desktop/state", _FRAME_REFUSAL),
)


def _string_field_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [v for v in value if isinstance(v, str)]
    return []


def desktop_refusal(arguments: Any) -> str | None:
    """Return the reason to refuse `arguments`, or None if they reach nothing.

    Matches only :data:`DESKTOP_ROUTE_FIELDS` and :data:`DESKTOP_PATH_FIELDS`,
    so an `http_request` carrying the lease or frame URL and a `Write`/`Edit`
    carrying the lease path are still refused, while prose in any other field —
    a note describing the route — is not.
    """
    if not isinstance(arguments, dict):
        return None
    for field in DESKTOP_ROUTE_FIELDS + DESKTOP_PATH_FIELDS:
        for value in _string_field_values(arguments.get(field)):
            for needle, reason in _DESKTOP_NEEDLES:
                if needle in value:
                    return reason
    return None


def check_bash_command(command: str, cwd: str | None = None, *,
                       at_dispatch: bool = False, session_id: str | None = None,
                       parent_of=None) -> tuple[str, str] | None:
    """Return (label, excerpt) if `command` matches a hard-deny pattern,
    else None.

    One definition, one chain: the lanes below run in the numbered order, and the
    order is load-bearing — `tests/unit/test_harness_safety.py` pins which lane
    answers each true positive, so a refusal placed earlier re-labels commands a
    later lane already refused. Nothing counts the chain here on purpose: a lane
    joins this function by being called in it, and
    `tests/test_harness_doc_claims.py` reads this body's own call order and
    re-reads every position this file claims, and every position
    `app/harness/supply_chain.py`, `app/harness/live_git_writes.py` and the
    architecture docs claim, against it. The enumeration below is therefore the
    thing that goes red when the order moves, and nobody has a number to keep
    current.

      1. `_HARD_DENY_PATTERNS` — the regex table: the catastrophic-anywhere
         shapes.
      2. `check_protected_delete` — parses the command and refuses a delete, move
         or `git clean` that takes out a root of `protected_roots()` wholesale (the
         vault, the lloyd tree, the lloyd data roots, the home directory): the
         spellings the regex table let through on 2026-09-10 and 2026-09-12.
      3. `check_sync_registration` — refuses anything that changes the Obsidian
         Sync registration, which Lloyd deleted twice on 2026-09-14.
      4. `check_service_control` — needs the session: a background session
         (worker, autonomy, bench — by id shape, a `task:*` subagent by its parent
         through `parent_of`) may not restart or stop an engine or a service; a
         chat session may. Callers that do not know the session pass none and that
         lane is skipped.
      5. `check_bash_write_denied` — refuses a command whose write target — a
         redirect, a mover's destination, a `sed -i` file, a path an interpreter
         opens for writing — lands inside the write deny-set
         `agent_mcp/builtin_fs.py` already refuses `Write` and `Edit` on (#1049
         left this lane open; #1620 shut it). `cwd` is where the command starts;
         `None` means the aggregator's own directory, which is also where a
         relative write target resolves.
      6. `check_install_provenance` — also needs the session: a background turn
         may not install a distribution that is new to the repo's dependency set
         and fails a registry fact — unpublished, released less than 90 days ago,
         or with fewer than two releases — because the slop-squat attack builds,
         runs and passes tests, so no other rung can see it (#688). A chat session
         may; `LLOYD_DEP_OVERRIDE="<why>"` carried on the command lets a
         background turn through with a printed reason.
      7. `check_live_git_writes` — refuses a `git` write that moves `HEAD` in the
         checkout the running system boots from, from an unattended session
         (#2604).
      8. `check_empty_expansion_measurement` — refuses a command in which a
         reference this tool's own environment does not define expands to
         nothing inside a measurement position: a `find` `-name`/`-path`
         predicate, a word carrying `*` or `?`, or a path argument. Whatever
         blanks the reference runs downstream of this gate, so the refusal lands
         on the text as written — and the command it would have run measures the
         set the empty string matches, which is a plausible answer to a question
         nobody asked (#3630). Both spellings are scanned: `${NAME}`, which the
         upstream pass blanks (#3630), and `$NAME` when bash's own name scan makes
         it a different, unset name — a trailing `_`, as in `$d_` (#3707). A bare
         `${UNSET}` in text output and any `${UNSET:-fallback}` keep today's
         warn-and-run behaviour, and so does any unbraced name bash resolves —
         including one the command assigns itself on the same line.

    This is the only definition: the harness PreToolUse hook calls it, and so
    does the aggregator's `call_tool` for every Bash dispatch (`at_dispatch`),
    whatever hooks the caller installed (`agent_mcp/main.py`). Since #4129 every
    dispatch path installs that hook too, so this pass backs a floor up.
    """
    if not command or not isinstance(command, str):
        return None
    for pattern, label in _HARD_DENY_PATTERNS:
        if at_dispatch and label in _HOOK_ONLY_LABELS:
            continue
        m = pattern.search(command)
        if m:
            excerpt = m.group(0)
            if len(excerpt) > 80:
                excerpt = excerpt[:80] + "..."
            return (label, excerpt)
    from app.harness.protected_paths import check_protected_delete
    why = check_protected_delete(command, cwd)
    if why:
        excerpt = command.strip().splitlines()[0]
        if len(excerpt) > 80:
            excerpt = excerpt[:80] + "..."
        return (f"destructive operation on {why}", excerpt)
    from app.harness.sync_registration import check_sync_registration
    why = check_sync_registration(command, cwd)
    if why:
        excerpt = command.strip().splitlines()[0]
        if len(excerpt) > 80:
            excerpt = excerpt[:80] + "..."
        return (f"Obsidian Sync registration: {why}", excerpt)
    from app.harness.service_control import check_service_control
    why = check_service_control(command, session_id, parent_of=parent_of)
    if why:
        excerpt = command.strip().splitlines()[0]
        if len(excerpt) > 80:
            excerpt = excerpt[:80] + "..."
        return (f"service control: {why}", excerpt)
    # Fifth: the write deny-set (`check_bash_write_denied`). Ordering is not
    # cosmetic — the paired corpus (`tests/unit/test_harness_safety.py`) pins which
    # check answers each true positive, so a new refusal placed earlier would
    # re-label commands the other lanes already refuse. Nothing here is reached by
    # a command the others already deny, and the checker below is the Bash half of
    # the same predicate `agent_mcp/builtin_fs.py` consults for `Write` and `Edit`,
    # with nothing raised over either of them: #3563 deleted the in-process lift
    # those callers used to share, so a deny-set path meets this refusal whichever
    # tool asks, and no state exists in which the answers could differ.
    from app.harness.protected_paths import check_bash_write_denied
    why = check_bash_write_denied(command, cwd, session_id=session_id)
    if why:
        excerpt = command.strip().splitlines()[0]
        if len(excerpt) > 80:
            excerpt = excerpt[:80] + "..."
        return (f"protected write: {why}", excerpt)

    # Sixth: where the package came from (`check_install_provenance`). Returns a
    # refusal only for a background session, and only on a measured registry
    # fact — an unreachable registry is never a denial (see
    # app/harness/supply_chain.py).
    from app.harness.supply_chain import check_install_provenance
    provenance = check_install_provenance(command, session_id, parent_of=parent_of)
    if provenance.refusal:
        excerpt = command.strip().splitlines()[0]
        if len(excerpt) > 80:
            excerpt = excerpt[:80] + "..."
        return (f"install provenance: {provenance.refusal}", excerpt)

    # Seventh: mutating a checkout in the production tree from an unattended
    # session (#2604) — `check_live_git_writes`. Every lane above asks what a
    # command writes and where; this
    # one asks whether the caller may move `HEAD` in the tree the running system
    # boots from, which no path check can answer — `git commit` *cleans up* the
    # dirt that would otherwise be its own witness, so the arch-review source's
    # live sweep sees nothing and its revert, which walks the Edit/Write change
    # ledger, has no entry to walk. The prompt there already forbids the verb;
    # that sentence is what this lane stops depending on.
    from app.harness.live_git_writes import check_live_git_writes
    # `parent_of` on the same line as the call, not wrapped after it: the
    # deriving grep in architecture/guard-coverage.md §4.5 matches
    # `parent_of=parent_of`, and the line it prints has to name the guard it is
    # counting — which is what
    # tests/test_architecture_coverage_doc_claims.py asserts, in names rather than
    # in lines, so the count itself is nobody's to maintain.
    git_write = check_live_git_writes(command, session_id, parent_of=parent_of,
                                      cwd=cwd)
    if git_write:
        excerpt = command.strip().splitlines()[0]
        if len(excerpt) > 80:
            excerpt = excerpt[:80] + "..."
        return (f"live-checkout git write: {git_write}", excerpt)

    # Eighth: whether the command still says what the caller typed
    # (`check_empty_expansion_measurement`). Every lane above reads the text as
    # written and asks what it does; this lane asks whether that text is what the
    # shell will act on, because a `${NAME}` the tool's environment does not
    # define is blanked before bash parses anything — inside quotes and inside a
    # loop body alike. In a glob, a `find` pattern or a path argument the hole
    # changes which files the command measures, and the run reports the number it
    # got (#3630). Refusing is sound here and only here: the pass consumes every
    # braced reference before the shell parses, so a command this lane turns away
    # could not have done the thing its text reads as doing.
    #
    # The unbraced arm #3707 added is refused for a DIFFERENT reason, and the
    # sentence above does not extend to it: nothing upstream blanks `$d_`, bash
    # expands it at execution time against a name its own greedy `[A-Za-z0-9_]`
    # scan built (`d_`, not `d`), and that name has no value. Soundness there
    # rests on bash's grammar, not on the pass — which is exactly why the
    # population is the trailing-`_` form only, and why a name the command
    # assigns on the same line is left alone: bash will resolve that one.
    from app.harness.env_expansion import check_empty_expansion_measurement
    empty_expansion = check_empty_expansion_measurement(command)
    if empty_expansion:
        excerpt = command.strip().splitlines()[0]
        if len(excerpt) > 80:
            excerpt = excerpt[:80] + "..."
        return (f"empty expansion: {empty_expansion}", excerpt)
    return None


# ---------------------------------------------------------------------------
# Hook callback + installer
# ---------------------------------------------------------------------------


async def _safety_pretool_cb(
    input_data: dict[str, Any], _tool_use_id: str | None, _ctx: Any,
) -> dict[str, Any]:
    """Default PreToolUse hook — hard-deny on catastrophic Bash patterns.

    Non-Bash tools pass through. Bash commands without a matching pattern
    pass through. Matched patterns deny with a user-readable reason.
    """
    tool_name = input_data.get("tool_name", "")
    if tool_name != "Bash":
        return {}
    tool_input = input_data.get("tool_input") or {}
    command = ""
    cwd = None
    if isinstance(tool_input, dict):
        command = tool_input.get("command") or ""
        cwd = tool_input.get("cwd") or None
    match = check_bash_command(command, cwd if isinstance(cwd, str) else None,
                               session_id=str(input_data.get("session_id") or "") or None)
    if match is None:
        return {}
    label, excerpt = match
    reason = f"harness safety: blocked {label!r} on {excerpt!r}"
    logger.warning(
        "[harness.safety] hard-deny session=%s pattern=%s excerpt=%r",
        input_data.get("session_id"), label, excerpt,
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def install_default_safety_hook(hooks: HookRegistry, *,
                                scope: str | None = None) -> None:
    """Install the default destructive-Bash deny hook on a HookRegistry.

    Call this for every primary turn (IV-on or IV-off). Since #4129 the two
    dispatch paths that built a registry without it (`autonomy.run_task`,
    `workers/sources/_common.py`) call it too, so no path arms the payload
    gate and not this floor. Idempotent in practice because each turn
    builds a fresh `HookRegistry`.

    Also arms the outbound content gate (#1136) on the same registry, once:
    a path that called `install_outbound_content_gate` itself would scan one
    tool call twice. `scope` names whose authority this turn borrows, as
    `install_policy_hook` takes it; omitted, the gate reads the
    `policy.current_scope` contextvar, which only the worker pool binds.
    """
    hooks.add_pre_tool_use(None, _safety_pretool_cb, fail_closed=True)
    install_outbound_content_gate(hooks, scope=scope)
