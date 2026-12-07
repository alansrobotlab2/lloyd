"""Attribution for a research note that vanishes before it ever reaches a commit (#4865).

`cd ~/obsidian && git log --all --diff-filter=D -- knowledge/research/ | wc -l` is **0**
across every ref, against 35 tracked deletions elsewhere in the vault. That zero is not a
clean bill: eleven notes (#4388) and three more (#4860) went missing, and because none of
them had ever been committed there was no object for a deletion to name. The durability
half of that problem is already closed — `~/lloyd-data/research-note-snapshots/` copies a
note the moment `finish` settles it, and `python -m app.research_store recover <path>`
puts it back — which is exactly why every loss since has been recoverable *and
anonymous*. This module is the other half: making the next loss attributable.

Attributable means bracketed. A note's exposure runs from its last write to the sweep
commit that first tracks it, measured over the twelve newest notes in
`knowledge/research/` at 2 min 50 s to 1 h 34 min. Nothing inside that window is
observed today: `workers/fleet_watchdog._check_research_artifacts` reads the registry on
a 6 h cadence (`_RESEARCH_ARTIFACT_SCAN_SECONDS`), and `agent-services/guardian/vaultwatch.py`
trips only at ≥200 files and ≥10 % of a folder gone — against cohorts of 3 and 11. So the
sampler here runs every few minutes, records the set of `.md` files git reports as
untracked under the research directory with its timestamp and the vault HEAD, and when a
path that sample named is absent from disk at the next one it writes a loss record: the
bracket `[previous_sample_ts, this_sample_ts]`, whether the path ever reached a commit
(the thing that makes this class anonymous is `git log -- <path>` being empty), the HEAD
sha *sampled at each end* of the bracket, and the state of the `agent-obsidian-sync`
program at each end.

Why the sync client is in the record and not the conclusion: it is the one live candidate
the closed items in this family never considered. `agent-services/bin/start-obsidian-sync.sh`
runs `ob sync` for this vault under supervisord with `autostart`/`autorestart`, and that
script's own gate comment records that "`ob sync` is bidirectional and pushes local
deletions as remote ones: on 2026-09-10 and 2026-09-12 it turned two local wipes into two
cloud wipes". A sync client applying a remote-side state to the local tree deletes a
never-committed file and leaves zero git trace — the exact signature above. But two ruled
out already and are not re-opened here: the refused-land revert has kept `knowledge/` out
of its arming since `0ed02062e` (`ARMING_PATH_PREFIXES` is `autonomy/` and `skills/`,
#3375) and leaves every other untracked path on disk, and the guardian's
`preserve_evidence` / `restore_tree` pair — the stash and the scoped clean — acts on
`policy.REPO`, the code tree, which the monitor's durability block blamed until #4939. So
the probe names state over the bracket and never asserts a culprit.

What is deliberately NOT here: making the note durable at settle time (arm (b) — commit
it, so a loss becomes a `git log` deletion). That is a different change with a different
blast radius and the item excludes it. And nothing here writes to the vault: the record
lives under `DATA_ROOT`, because the tree that is losing files cannot also be the record
of the losing.

One writer: the fleet-watch seat (`workers/pool.py::_watch_fleet` →
`workers/fleet_watchdog.tick` → `_check_research_untracked`) is the only production
caller, one asyncio loop, so the append-only JSONL files need no lock. Both git and
`supervisorctl` are subprocesses, so callers run this in an executor, and every failure
raises out of `run_probe` rather than returning an empty sample — a sample that silently
read zero untracked notes would, at the next beat, look like every note in the window had
been lost at once.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app import atomic_io, paths

__all__ = [
    "RESEARCH_SUBPATH", "PROBE_DIRNAME", "SAMPLES_FILENAME", "LOSSES_FILENAME",
    "OBSIDIAN_SYNC_PROGRAM", "NEVER_TRACKED", "TRACKED", "probe_dir", "head_sha",
    "untracked_notes", "ever_committed", "obsidian_sync_state", "take_sample",
    "run_probe",
]

#: git's own pathspec for the watched directory, and the prefix every recorded path
#: carries. Spelled as git spells it, because a recorded path has to be pasteable into
#: `git log -- <path>` in the vault — the command whose emptiness is this class's
#: signature.
RESEARCH_SUBPATH = "knowledge/research"

#: Where the samples and the loss records live: beside `research.db` and
#: `research-note-snapshots/`, under the same rule #4272 states for the snapshots —
#: the nightly vault commit pass owns `~/obsidian`'s history and nothing here, so a
#: record dropped by whatever dropped the note is no record at all.
PROBE_DIRNAME = "research-untracked-probe"
SAMPLES_FILENAME = "samples.jsonl"
LOSSES_FILENAME = "losses.jsonl"

#: The one program on this box that turns a local state into a remote one and back. The
#: name is supervisord's (`agent-services/supervisor/conf.d/agent-obsidian-sync.conf`),
#: which is what `supervisorctl status` has to be asked about; asking about anything else
#: would attribute a loss to a service nobody runs.
OBSIDIAN_SYNC_PROGRAM = "agent-obsidian-sync"

#: The two answers to the only question that separates this class from an ordinary
#: deletion. `never_tracked` means `git log -- <path>` is empty, so no commit will ever
#: name a deleter and the bracket below is the whole of the evidence.
NEVER_TRACKED = "never_tracked"
TRACKED = "tracked"

#: A vault is a working tree with an index lock and someone else possibly committing in
#: it: a hung `git` must not become the reason the seat's next alarm went out late, so
#: every call is bounded and a timeout raises out to the caller that records nothing.
_GIT_TIMEOUT_SECONDS = 30
_SUPERVISOR_TIMEOUT_SECONDS = 10

#: 1440 samples at the watchdog's sampling cadence is a little under four days. The
#: bound exists because the alternative is a 240 s sampler appending forever; the newest
#: line is the baseline the next beat compares against, so pruning keeps the tail.
_MAX_SAMPLES_KEPT = 1440

#: `supervisorctl status <program>` answers `RUNNING   pid 2836, uptime 10 days,
#: 7:52:03`, `STOPPED   Not started`, or `BACKOFF`, `STARTING`, `EXITED`, `FATAL` with no
#: pid at all. Only the state word is required; pid and uptime are what make a restart
#: visible across a bracket.
_STATE_RE = re.compile(r"^(?P<state>[A-Z_]+)\b(?P<detail>.*)$")
_PID_RE = re.compile(r"pid\s+(?P<pid>\d+),\s+uptime\s+(?P<uptime>.+)$")


def _now() -> datetime:
    """Wall clock in UTC, because both timestamps and both files are machine-facing."""
    return datetime.now(timezone.utc)


def probe_dir(store_dir: Path | str | None = None) -> Path:
    """The directory holding this probe's two JSONL files.

    `store_dir` is the test seam. Read through `paths.DATA_ROOT` rather than a
    module-level constant so a canary booting from a worktree, or a test that points
    `LLOYD_DATA` at a scratch tree, writes beside its own data root instead of the
    production one.
    """
    if store_dir is not None:
        return Path(store_dir)
    return paths.DATA_ROOT / PROBE_DIRNAME


def _git(vault: Path, *args: str, timeout: int = _GIT_TIMEOUT_SECONDS) -> str:
    """Run git in `vault` and return stdout, raising with the command and its stderr.

    Every reader below is git's own answer and not a reimplementation: the untracked set
    is `ls-files`', the tracked-ness test is `git log`'s, and the sha is `rev-parse`'s. A
    second definition of "untracked" is precisely how a probe starts calling a
    `.gitignore` rule a deletion.
    """
    proc = subprocess.run(["git", *args], cwd=str(vault), capture_output=True,
                          text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} in {vault} exited {proc.returncode}: "
            f"{(proc.stderr or proc.stdout).strip()[:200]}")
    return proc.stdout


def head_sha(vault: Path | str) -> str:
    """The vault's HEAD as a short sha — short because it goes in an alert body."""
    return _git(Path(vault), "rev-parse", "--short", "HEAD").strip()


def untracked_notes(vault: Path | str) -> list[str]:
    """The `.md` files git reports as untracked under the research directory, sorted.

    `--exclude-standard` is what makes this "what git reports" in the same sense
    `git status` does: an ignored file is not a note at risk of being swept into a
    commit, and listing one would add a bucket that only ever holds build junk. Sorted,
    because the set is compared between samples and a set-difference order that changed
    between beats would read as movement.
    """
    out = _git(Path(vault), "ls-files", "--others", "--exclude-standard", "--",
               RESEARCH_SUBPATH)
    return sorted(p for p in out.splitlines() if p.endswith(".md"))


def ever_committed(vault: Path | str, rel_path: str) -> bool:
    """Whether `rel_path` has ANY commit in this repo's history (`git log -- <path>`).

    The clause's own command, HEAD history only: a path whose only commit sits on a ref
    nobody has merged reads `never_tracked` here and would read the same to a human
    running the check. It is also why a note restored by `research_store recover` is
    `tracked` — its bytes are untracked, but the path has commits, so the loss is a
    question `git log` can answer, which is the whole distinction the alert turns on.
    """
    return bool(_git(Path(vault), "log", "--format=%H", "-1", "--", rel_path).strip())


def _supervisorctl_argv(program: str) -> list[str]:
    """The health-probe form: `supervisorctl -c <conf> status <program>` (read-only)."""
    conf = paths.LLOYD_HOME / "agent-services" / "supervisor" / "supervisord.conf"
    return [shutil.which("supervisorctl")
            or str(Path.home() / ".local/share/uv/tools/supervisor/bin/supervisorctl"),
            "-c", str(conf), "status", program]


def obsidian_sync_state(*, program: str = OBSIDIAN_SYNC_PROGRAM,
                        runner: Callable[..., Any] | None = None,
                        timeout: int = _SUPERVISOR_TIMEOUT_SECONDS) -> dict:
    """The Obsidian sync client's supervisord state, for one instant.

    `{"program", "state", "pid", "uptime", "raw"}` on a good read;
    `{"program", "state": "UNKNOWN", "pid": None, "reason"}` when supervisor will not
    answer. `UNKNOWN` is a real value and not a gap to paper over: a bracket whose sync
    state is unknown at either end cannot be attributed to the sync client, and a reader
    has to be able to see that. The failure is never reported as `STOPPED` either —
    "could not ask" and "asked, and it was not running" are different findings, and
    collapsing them into one word would let an outage of the questioner read as an
    absence of the suspect.

    `runner` is `subprocess.run` by default and the test seam; it receives the argv plus
    the capture/timeout kwargs.
    """
    argv = _supervisorctl_argv(program)
    run = runner or subprocess.run
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout)
    except Exception as e:  # missing binary, a timeout, an unstartable child
        return {"program": program, "state": "UNKNOWN", "pid": None,
                "reason": f"{type(e).__name__}: {e}"}
    if getattr(proc, "returncode", 0) != 0:
        return {"program": program, "state": "UNKNOWN", "pid": None,
                "reason": f"exit {proc.returncode}: "
                          f"{((proc.stdout or '') + (proc.stderr or '')).strip()[:200]}"}
    line = next((ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()), "")
    name, _, rest = line.partition(" ")
    if name != program:
        return {"program": program, "state": "UNKNOWN", "pid": None,
                "reason": f"asked about {program}, supervisor answered {line[:80]!r}"}
    state = _STATE_RE.match(rest.strip())
    if not state:
        return {"program": program, "state": "UNKNOWN", "pid": None,
                "reason": f"unreadable status line {line[:80]!r}"}
    pid, uptime = None, None
    if (found := _PID_RE.search(state["detail"].strip())):
        pid, uptime = int(found["pid"]), found["uptime"].strip().rstrip(".").strip()
    return {"program": program, "state": state["state"], "pid": pid, "uptime": uptime,
            "raw": line}


def take_sample(vault: Path | str, *, now: datetime | None = None,
                sync_reader: Callable[[], dict] | None = None) -> dict:
    """One observation of the vault: HEAD, the untracked notes, and the sync client.

    All three are read at the same instant on purpose. The loss record quotes the HEAD
    and the sync state *of the samples*, so a beat that read them at detection time
    would report the world after the deletion and call it the world before it.
    """
    vault = Path(vault)
    notes = untracked_notes(vault)
    return {
        "at": (now or _now()).isoformat(),
        "vault": str(vault),
        "head": head_sha(vault),
        "untracked": notes,
        "count": len(notes),
        "sync": (sync_reader or obsidian_sync_state)(),
    }


def _seconds_between(earlier_iso: str, later_iso: str) -> int | None:
    """The bracket's length, or None if a stored timestamp is not readable."""
    try:
        return int((datetime.fromisoformat(later_iso)
                    - datetime.fromisoformat(earlier_iso)).total_seconds())
    except (TypeError, ValueError):
        return None


def _loss_record(vault: Path, rel_path: str, previous: dict, sample: dict) -> dict:
    """The attribution record for one note that was untracked at the last sample.

    `never_tracked` plus a bracket measured in minutes is what the closed items in this
    family never had: with those two facts a reader can ask "which process had a window
    that overlapped 21:14:55→21:18:55", instead of inheriting the current silence.
    """
    sync_before = previous.get("sync") or {}
    sync_after = sample.get("sync") or {}
    pid_before, pid_after = sync_before.get("pid"), sync_after.get("pid")
    # A pid on both ends is the only pair that can answer the restart question. Either
    # end UNKNOWN means the client's behaviour over the bracket is unknown — not
    # "unchanged", which is the wrong reassurance to write into a durable record.
    changed = (None if pid_before is None or pid_after is None
               else bool(pid_before != pid_after))
    return {
        "path": rel_path,
        "absolute_path": str(vault / rel_path),
        "first_detected_missing_at": sample["at"],
        "bracket_start": previous.get("at"),
        "bracket_end": sample["at"],
        "bracket_seconds": _seconds_between(previous.get("at") or "", sample["at"]),
        "tracked": TRACKED if ever_committed(vault, rel_path) else NEVER_TRACKED,
        "head_at_bracket_start": previous.get("head"),
        "head_at_bracket_end": sample.get("head"),
        "sync_at_bracket_start": sync_before,
        "sync_at_bracket_end": sync_after,
        "sync_pid_changed_over_bracket": changed,
    }


def _read_records(path: Path) -> list[dict]:
    """Every parseable line of one of the probe's JSONL files, oldest first."""
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _last_sample(directory: Path) -> dict | None:
    """The newest readable sample, or None where there is no baseline yet.

    Scan-backwards-to-parseable rather than "last line or nothing": a truncated final
    line from a killed beat must not reset the baseline, because a reset baseline is a
    skipped comparison, and a skipped comparison is the silence this module exists to
    end. A genuinely absent file is the first-run case.
    """
    records = _read_records(directory / SAMPLES_FILENAME)
    for rec in reversed(records):
        if isinstance(rec.get("untracked"), list) and rec.get("at"):
            return rec
    return None


def _append(path: Path, *records: dict, keep: int | None = None) -> None:
    """Append one or more records, then bound the file by keeping its tail.

    Append-then-prune rather than rewrite-in-place: the sample log is written every beat
    and the loss log almost never, and a rewrite of the samples on every beat would put a
    torn write in front of the reader that runs four minutes later. `write_text_durable`
    in the prune path leaves no sidecar in the tree it prunes.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        # The bracket is the whole deliverable, and the machine's own history is that a
        # record found only in page cache is a record that can be lost with the note it
        # documents: #4860's cohort went in one minute at 14:09, mid-afternoon, not on a
        # quiet night. A loss record is written almost never, so this sync costs nothing.
        fh.flush()
        os.fsync(fh.fileno())
    if keep is not None:
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if len(lines) > keep:
            atomic_io.write_text_durable(path, "\n".join(lines[-keep:]) + "\n")


def run_probe(vault: Path | str | None = None, *, store_dir: Path | str | None = None,
              now: datetime | None = None,
              sync_reader: Callable[[], dict] | None = None) -> dict:
    """Take a sample, compare it with the previous one, and persist both.

    Three outcomes for a path that left the untracked set between two samples, and the
    distinction is the whole point of comparing sets instead of watching files:

    - absent from disk -> a `losses.jsonl` record, classified `never_tracked`/`tracked`;
    - still standing, now with commits -> `settled`: the sweep commit that was going to
      track it did, which looks *identical* to a deletion from the untracked set alone.
      Calling that a loss would put an alarm on every successful commit — a red
      instrument is worse than no instrument;
    - still standing, no commits, no longer untracked -> `dropped`: an ignore rule
      covered it in the interval. Recorded, not alerted, because a note that is neither
      lost nor tracked is a finding nobody has a category for yet.

    The first beat has no baseline and reports nothing, which is also why the seat runs
    it every few minutes rather than on demand: a baseline has to predate the loss.
    """
    vault = Path(vault) if vault is not None else paths.VAULT_ROOT
    sample = take_sample(vault, now=now, sync_reader=sync_reader)
    directory = probe_dir(store_dir)
    previous = _last_sample(directory)

    losses: list[dict] = []
    settled: list[str] = []
    dropped: list[str] = []
    if previous is not None:
        before = set(previous["untracked"])
        for rel_path in sorted(before - set(sample["untracked"])):
            if not (vault / rel_path).exists():
                losses.append(_loss_record(vault, rel_path, previous, sample))
            elif ever_committed(vault, rel_path):
                settled.append(rel_path)
            else:
                dropped.append(rel_path)

    _append(directory / SAMPLES_FILENAME, sample, keep=_MAX_SAMPLES_KEPT)
    if losses:
        _append(directory / LOSSES_FILENAME, *losses)

    return {
        "vault": sample["vault"],
        "at": sample["at"],
        "head": sample["head"],
        "count": sample["count"],
        "untracked": sample["untracked"],
        "sync": sample["sync"],
        "previous_at": previous.get("at") if previous else None,
        "first_sample": previous is None,
        "losses": losses,
        "settled": settled,
        "dropped": dropped,
        "store": str(directory),
    }
