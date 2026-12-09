"""Pre-images of the files a foreground Bash command writes, fed into the change ledger (#5035).

`agent_mcp/_change_ledger.py` records what a turn changed and how to put it back,
but only `Write` and `Edit` fed it: a `sed -i`, a `> file` redirect, a `tee` or a
`cp` over an existing file changed bytes no ledger saw, and `change_ledger_revert`
could not put them back. `_bash_edit_diagnostics.snapshot` already took pre-images
before the shell starts — of `.py` files only, and for pyflakes, not for undo. This
module is the undo half, for any regular file. Adapted in idea from hermes-agent
`agent/tool_executor.py` (a checkpoint before a destructive command) and
`checkpoints/manager.py` (MIT); the storage is this repo's own ledger.

Two halves, both off the event loop and neither able to fail the command:

- `snapshot(command, cwd, session_id)` runs before the shell starts. A command
  with no write shape costs one regex. The write shapes parsed are: `sed -i` /
  `--in-place` and `perl -i` file operands; `>`, `>>`, `>|`, `&>`, `&>>` (and
  `N>`) redirection targets; `tee` operands; and the destination of `cp`, `mv`
  and `install` (`-t DIR`, or a destination directory, resolve to
  `DIR/<basename of each source>`). Each segment's relative paths resolve against
  the cwd as moved by the `cd`s before it; a glob operand expands against it, the
  way the shell will. Heredoc bodies are dropped before parsing, so a script's
  text is never read as a target.
- `record(snap)` runs after the command (exit 0 or not, timed out or cancelled).
  A target whose bytes changed opens a ledger entry with `op: "bash"` and its
  pre-image; a target that did not exist and does now opens one with `op:
  "create"`, which reverts by unlinking. An unchanged target records nothing.

The ledger's own rules hold because they are the ledger's: `begin` keeps the FIRST
writer per realpath per turn (an `Edit` earlier in the turn keeps its pre-image and
the Bash write only moves the entry's post-image forward), and revert refuses a file
whose bytes moved since the recorded post-image.

Bounds (`harness.change_ledger.bash_*`, defaults in `_change_ledger._DEFAULTS`):
`bash_max_targets` targets per call, `bash_max_bytes` per pre-image. A target over
the size bound is skipped whole — not snapshotted and not recorded — and if this turn
already held an entry for it, that entry's post-image is now stale, so revert
refuses it rather than restoring over the Bash write: the conservative answer.

Not covered, deliberately: background Bash (it outlives the call that could record
it), sandboxed sessions (read-only by construction), writes the shell text does not
name (`python - <<EOF … write_text`, `make`, `git checkout`, `xargs sed -i`, a
`$(…)` target), the source a `mv` removes (the ledger has no delete op), and paths
under `/dev`, `/proc`, `/sys`, `/run`, the temp directories and the ledger's own root.
"""

from __future__ import annotations

import glob as _glob
import logging
import os
import re
import shlex
import tempfile
from dataclasses import dataclass, field

logger = logging.getLogger("lloyd-builtin-bash")

#: Cheap prefilter: nothing without one of these can write a file this module parses.
_MAYBE_WRITE = re.compile(r">|\b(?:sed|perl|tee|cp|mv|install)\b")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>"})
_WRAPPERS = frozenset({"sudo", "env", "nohup", "command", "builtin", "exec", "time",
                       "nice", "ionice", "stdbuf"})
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_GLOB_CHARS = re.compile(r"[*?\[]")
_EXCLUDED_ROOTS = ("/dev", "/proc", "/sys", "/run", "/tmp", "/var/tmp")


@dataclass
class Target:
    path: str                    # as resolved from the command, before realpath
    real: str
    pre: bytes | None            # None: did not exist before the command


@dataclass
class LedgerSnapshot:
    scope: tuple[str, str]
    session_id: str
    call_id: str = ""
    targets: dict[str, Target] = field(default_factory=dict)
    skipped_too_large: list[str] = field(default_factory=list)


# ── parsing ───────────────────────────────────────────────────────────────


def _strip_heredocs(command: str) -> str:
    out: list[str] = []
    delims: list[str] = []
    for line in command.split("\n"):
        if delims:
            if line.strip() == delims[0]:
                delims.pop(0)
            continue
        out.append(line)
        delims.extend(m.group(2) for m in _HEREDOC.finditer(line))
    return "\n".join(out)


def _unquoted_newlines_to_semicolons(command: str) -> str:
    """A newline outside quotes ends a command, as `;` does; shlex would read it as
    whitespace and glue two commands' words together. `\\<newline>` continues."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        c = command[i]
        if c == "\\" and quote != "'" and i + 1 < len(command):
            nxt = command[i + 1]
            out.append(" " if nxt == "\n" else c + nxt)
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "\n":
            c = ";"
        out.append(c)
        i += 1
    return "".join(out)


def _tokens(command: str) -> list[str]:
    lex = shlex.shlex(_unquoted_newlines_to_semicolons(command), posix=True,
                      punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:  # unbalanced quotes: the shell will refuse it too
        return []


def _is_op(tok: str) -> bool:
    return bool(tok) and all(c in ";&|()<>" for c in tok)


def _segments(tokens: list[str]) -> list[tuple[list[str], list[str]]]:
    """[(words, redirect_targets)] per simple command."""
    segs: list[tuple[list[str], list[str]]] = []
    words: list[str] = []
    redirs: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _is_op(tok):
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if tok in _REDIRECTS or (tok == ">&" and nxt and not nxt.isdigit() and nxt != "-"):
                if words and words[-1].isdigit():
                    words.pop()           # `2>` arrives as `2`, `>`
                if nxt and not _is_op(nxt):
                    redirs.append(nxt)
                i += 2
                continue
            if tok in ("<", "<<", "<<<", ">&", "<&", "<>"):
                if words and words[-1].isdigit() and tok in (">&", "<&"):
                    words.pop()
                i += 2                    # the operand is an input or an fd, not a target
                continue
            if words or redirs:
                segs.append((words, redirs))
            words, redirs = [], []
            i += 1
            continue
        words.append(tok)
        i += 1
    if words or redirs:
        segs.append((words, redirs))
    return segs


def _command_words(words: list[str]) -> list[str]:
    i = 0
    while i < len(words):
        w = words[i]
        if _ASSIGN.match(w):
            i += 1
        elif w in _WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or _ASSIGN.match(words[i])):
                i += 1
        elif w == "timeout":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1
            i += 1                        # the duration
        else:
            break
    return words[i:]


def _sed_files(args: list[str]) -> list[str]:
    inplace = script = False
    rest: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            rest.extend(args[i + 1:])
            break
        if a.startswith("--"):
            name = a[2:].split("=", 1)[0]
            if name == "in-place":
                inplace = True
            elif name in ("expression", "file"):
                script = True
                if "=" not in a:
                    i += 1
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                c = a[j]
                if c == "i":
                    inplace = True
                    break                 # the rest of the cluster is the suffix
                if c in "ef":
                    script = True
                    if j == len(a) - 1:
                        i += 1
                    break
                if c == "l":
                    if j == len(a) - 1:
                        i += 1
                    break
                j += 1
            i += 1
            continue
        rest.append(a)
        i += 1
    if not inplace:
        return []
    return rest if script else rest[1:]


def _perl_files(args: list[str]) -> list[str]:
    inplace = script = False
    rest: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            rest.extend(args[i + 1:])
            break
        if a.startswith("-") and len(a) > 1 and not rest:
            j = 1
            while j < len(a):
                c = a[j]
                if c == "i":
                    inplace = True
                    break
                if c in "eE":
                    script = True
                    if j == len(a) - 1:
                        i += 1
                    break
                if c in "MmIx0lCdD":
                    break
                j += 1
            i += 1
            continue
        rest.append(a)
        i += 1
    if not inplace:
        return []
    return rest if script else rest[1:]


def _copy_dests(args: list[str], base: str, *, tool: str) -> list[str]:
    target_dir = None
    no_target_dir = False
    operands: list[str] = []
    takes_arg = {"-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group",
                 "-t", "--target-directory"}
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            operands.extend(args[i + 1:])
            break
        if a.startswith("-") and len(a) > 1:
            name = a.split("=", 1)[0]
            val = a.split("=", 1)[1] if "=" in a else None
            if name in ("-t", "--target-directory"):
                if val is None:
                    i += 1
                    val = args[i] if i < len(args) else None
                target_dir = val
            elif name in ("-T", "--no-target-directory"):
                no_target_dir = True
            elif tool == "install" and name in ("-d", "--directory"):
                return []
            elif name in takes_arg and val is None:
                i += 1
            i += 1
            continue
        operands.append(a)
        i += 1
    if target_dir is not None:
        d = _abs(target_dir, base)
        return [os.path.join(d, os.path.basename(s.rstrip("/"))) for s in operands]
    if len(operands) < 2:
        return []
    dest, sources = operands[-1], operands[:-1]
    d = _abs(dest, base)
    if not no_target_dir and (os.path.isdir(d) or dest.endswith("/")):
        return [os.path.join(d, os.path.basename(s.rstrip("/"))) for s in sources]
    return [dest]


def _abs(tok: str, base: str) -> str:
    t = os.path.expanduser(os.path.expandvars(tok))
    return os.path.normpath(t if os.path.isabs(t) else os.path.join(base, t))


def _expand(tok: str, base: str) -> list[str]:
    if "$(" in tok or "`" in tok or "$" in os.path.expandvars(tok):
        return []                         # an unexpandable target is not guessed at
    p = _abs(tok, base)
    if _GLOB_CHARS.search(tok):
        return sorted(_glob.glob(p))
    return [p]


def targets(command: str, cwd: str | None) -> list[str]:
    """Absolute paths this command's text says it writes, in order, deduplicated."""
    if not command or not _MAYBE_WRITE.search(command):
        return []
    base = cwd or os.getcwd()
    out: list[str] = []
    for words, redirs in _segments(_tokens(_strip_heredocs(command))):
        cmd = _command_words(words)
        raw: list[str] = list(redirs)
        if cmd:
            name, args = os.path.basename(cmd[0]), cmd[1:]
            if name == "cd":
                if args and not args[0].startswith("-"):
                    d = _abs(args[0], base)
                    if os.path.isdir(d):
                        base = d
                elif not args:
                    base = os.path.expanduser("~")
            elif name == "sed":
                raw.extend(_sed_files(args))
            elif name == "perl":
                raw.extend(_perl_files(args))
            elif name == "tee":
                raw.extend(a for a in args if not a.startswith("-"))
            elif name in ("cp", "mv", "install"):
                raw.extend(_copy_dests(args, base, tool=name))
        for tok in raw:
            for p in _expand(tok, base):
                if p not in out:
                    out.append(p)
    return out


# ── the two halves ────────────────────────────────────────────────────────


def _excluded(real: str) -> bool:
    roots = list(_EXCLUDED_ROOTS)
    try:
        roots.append(os.path.realpath(tempfile.gettempdir()))
    except Exception:  # noqa: BLE001
        pass
    if os.environ.get("TMPDIR"):
        roots.append(os.path.realpath(os.environ["TMPDIR"]))
    try:
        from agent_mcp import _change_ledger
        roots.append(os.path.realpath(str(_change_ledger.CHANGES_ROOT)))
    except Exception:  # noqa: BLE001
        pass
    return any(real == r or real.startswith(r.rstrip("/") + "/") for r in roots)


def _bounds() -> tuple[bool, int, int]:
    from agent_mcp import _change_ledger
    cfg = _change_ledger.config()
    return (bool(cfg.get("enabled")) and bool(cfg.get("bash", True)),
            int(cfg.get("bash_max_targets", 16)), int(cfg.get("bash_max_bytes", 2 << 20)))


def snapshot(command: str, cwd: str | None, session_id: str, *,
             turn_id: str = "", call_id: str = "") -> LedgerSnapshot | None:
    """Pre-images of this command's write targets, or None. Never raises."""
    try:
        if not _MAYBE_WRITE.search(command or ""):
            return None
        on, max_targets, max_bytes = _bounds()
        if not on:
            return None
        from agent_mcp import _change_ledger
        scope = _change_ledger.scope(session_id or "", turn_id or "")
        if scope is None:
            return None
        snap = LedgerSnapshot(scope=scope, session_id=session_id or "", call_id=call_id)
        for path in targets(command, cwd):
            if len(snap.targets) >= max_targets:
                break
            real = os.path.realpath(path)
            if real in snap.targets or _excluded(real):
                continue
            if os.path.exists(real) and not os.path.isfile(real):
                continue                  # a directory or a device is not a file write
            if not os.path.exists(real):
                snap.targets[real] = Target(path=path, real=real, pre=None)
                continue
            try:
                if os.path.getsize(real) > max_bytes:
                    snap.skipped_too_large.append(path)
                    continue
                with open(real, "rb") as fh:
                    snap.targets[real] = Target(path=path, real=real, pre=fh.read())
            except OSError:
                continue
        return snap if snap.targets else None
    except Exception:  # noqa: BLE001
        logger.warning("bash change ledger: snapshot failed", exc_info=True)
        return None


def record(snap: LedgerSnapshot | None) -> list[dict]:
    """Ledger entries for the targets the command changed. Never raises.

    Returns `[{path, op}]` of what was recorded (for tests and logs)."""
    if snap is None:
        return []
    done: list[dict] = []
    try:
        from agent_mcp import _change_ledger as CL
        for t in snap.targets.values():
            try:
                exists = os.path.isfile(t.real)
                if t.pre is None:
                    if not exists:
                        continue          # never created
                    op = "create"
                else:
                    if exists:
                        with open(t.real, "rb") as fh:
                            post = fh.read()
                        if post == t.pre:
                            continue      # read, not written
                    op = "bash"
                entry = CL.begin(snap.scope, real=t.real, path=t.path, op=op,
                                 call_id=snap.call_id,
                                 via_session=(snap.session_id
                                              if snap.session_id.startswith("task:") else ""))
                if entry is None:
                    continue
                CL.snapshot_pre(snap.scope, entry, t.pre)
                CL.commit(snap.scope, entry, CL.sha256_file(t.real) if exists else "")
                done.append({"path": t.path, "op": entry.op})
            except Exception:  # noqa: BLE001 — one file's bookkeeping never stops the rest
                logger.warning("bash change ledger: record failed for %s", t.path,
                               exc_info=True)
    except Exception:  # noqa: BLE001
        logger.warning("bash change ledger: record failed", exc_info=True)
    return done
