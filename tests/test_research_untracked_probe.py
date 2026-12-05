"""A never-committed research note that vanishes is now bracketed by two samples (#4865).

`cd ~/obsidian && git log --all --diff-filter=D -- knowledge/research/ | wc -l` is **0**
across every ref while 35 deletions show up elsewhere in the vault: eleven notes (#4388)
and three more (#4860) went missing without ever producing a git object, so no commit
names a deleter and the 6 h registry watch (`_check_research_artifacts`) can only say
hours later that a registry row's note is gone. The measured exposure is minutes —
mtime to first-tracking commit, over the twelve newest notes in `knowledge/research/`,
runs from 2 min 50 s to 1 h 34 min.

`app.research_untracked_probe` is the attribution half: every sample records the set of
`.md` files git reports as untracked under `knowledge/research/` with its timestamp and
the vault HEAD to `~/lloyd-data/research-untracked-probe/samples.jsonl`, and a path that
was in the previous sample and is now absent from disk is written to `losses.jsonl` with
the bracket `[previous_sample_ts, this_sample_ts]`, whether the path ever reached a
commit, the HEAD sha at both bracketing samples, and the Obsidian sync client's state at
both. The two shas and two sync states are read AT the samples, never re-read at
detection time, because the point of the record is what was true inside the window.

Every node here runs the real `git`: the scratch repo is a real repo, so the untracked
set, the `git log -- <path>` emptiness test and the HEAD shas are git's own answers and
not a stub's. The sync client is the one input stood in for, and its real reader is
pinned separately against a recorded `supervisorctl status` line.
"""
import datetime as dt
import json
import subprocess
from pathlib import Path

import pytest

from app import research_untracked_probe as probe

T0 = dt.datetime(2026, 12, 4, 21, 14, 55, tzinfo=dt.timezone.utc)
BRACKET = dt.timedelta(seconds=240)

SYNC_ALIVE = {"program": probe.OBSIDIAN_SYNC_PROGRAM, "state": "RUNNING",
              "pid": 2836, "uptime": "10 days, 7:52:03"}


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                         check=True)
    return out.stdout


def _commit(repo: Path, msg: str) -> str:
    """`git add -A` + commit — the vault sweep's own shape, all paths at once.

    The vault's sweep commits with the machine's identity; a scratch repo must not
    inherit whatever `user.email` this box happens to carry, or the node fails on a host
    with no git identity at all.
    """
    return _commit_paths(repo, ["-A"], msg)


def _commit_paths(repo: Path, paths: list[str], msg: str) -> str:
    """Commit only the named pathspecs, so a node can commit one note and leave another
    untracked — which is the state a real exposure window is in."""
    _git(repo, "-c", "user.email=probe@test.invalid", "-c", "user.name=probe",
         "add", *paths)
    _git(repo, "-c", "user.email=probe@test.invalid", "-c", "user.name=probe",
         "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "--short", "HEAD").strip()


@pytest.fixture
def vault(tmp_path):
    """A scratch vault with `knowledge/research/` and one committed note, so HEAD exists."""
    repo = tmp_path / "vault"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "knowledge" / "research").mkdir(parents=True)
    (repo / "knowledge" / "research" / "tracked.md").write_text("# settled earlier\n",
                                                                encoding="utf-8")
    _commit(repo, "seed")
    return repo


@pytest.fixture
def store(tmp_path):
    return tmp_path / "probe-store"


def _note(vault: Path, name: str = "settled-today.md") -> str:
    """Write a note into the research directory and return its vault-relative path."""
    (vault / "knowledge" / "research" / name).write_text(f"# {name}\n", encoding="utf-8")
    return f"knowledge/research/{name}"


def _lines(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip()]


def _sync_at(*states):
    """A sync reader that answers once per call, in order, repeating the last."""
    calls = {"n": 0}

    def reader():
        i = min(calls["n"], len(states) - 1)
        calls["n"] += 1
        return states[i]
    return reader


# ── clause 1: the sampler records the untracked set, and a gone path is newly missing ──

def test_a_sample_records_the_md_files_git_calls_untracked_with_its_timestamp(vault,
                                                                              store):
    """Clause 1, first half: the recorded set is git's own `--others --exclude-standard`
    answer for the research directory, `.md` only, tagged with the sample's timestamp."""
    lost = _note(vault, "gone-later.md")
    (vault / "knowledge" / "research" / "notes.txt").write_text("not a note\n",
                                                                encoding="utf-8")
    (vault / "knowledge" / "research" / "sub").mkdir()
    (vault / "knowledge" / "research" / "sub" / "nested.md").write_text("# nested\n",
                                                                        encoding="utf-8")
    sample = probe.take_sample(vault, now=T0, sync_reader=lambda: SYNC_ALIVE)

    assert sample["at"] == T0.isoformat(), sample["at"]
    assert sample["untracked"] == ["knowledge/research/gone-later.md",
                                   "knowledge/research/sub/nested.md"], (
        "the set is not git's untracked `.md` answer for the research directory — "
        f"tracked.md and notes.txt must not be in it, a nested note must: {sample}")
    assert sample["count"] == len(sample["untracked"])
    assert sample["head"] == _git(vault, "rev-parse", "--short", "HEAD").strip()

    probe.run_probe(vault, store_dir=store, now=T0, sync_reader=lambda: SYNC_ALIVE)
    records = _lines(store / probe.SAMPLES_FILENAME)
    assert len(records) == 1, records
    assert records[0]["at"] == T0.isoformat()
    assert lost in records[0]["untracked"]
    assert records[0]["head"] == sample["head"]
    assert records[0]["sync"] == SYNC_ALIVE


def test_the_store_is_a_durable_file_under_the_data_root_named_by_the_module(store):
    """Clause 1, the store's location: a directory under `DATA_ROOT`, not inside the
    vault — the vault is the tree that is losing these files, so its own directory
    cannot be the record that survives a loss."""
    from app import paths

    default = probe.probe_dir()
    assert default == paths.DATA_ROOT / probe.PROBE_DIRNAME, default
    assert paths.VAULT_ROOT not in default.parents, (
        f"the probe's own record lives inside the vault ({default}), so whatever wiped "
        "the note can wipe the record of it")
    assert probe.SAMPLES_FILENAME == "samples.jsonl"
    assert probe.LOSSES_FILENAME == "losses.jsonl"


async def test_a_note_gone_between_two_samples_is_recorded_newly_missing_with_its_bracket(
        vault, store):
    """Clause 1, second half: the disappearance is bracketed by the two sample
    timestamps, and the bracket is the interval the deleter's window has to sit in."""
    lost = _note(vault)
    first = await _run(vault, store, T0)
    assert first["first_sample"] is True and first["losses"] == [], (
        f"the first sample has no previous sample to compare with, so it can name no "
        f"loss: {first}")

    (vault / lost).unlink()
    second = await _run(vault, store, T0 + BRACKET)

    assert len(second["losses"]) == 1, second
    loss = second["losses"][0]
    assert loss["path"] == lost
    assert loss["absolute_path"] == str(vault / lost)
    assert loss["bracket_start"] == T0.isoformat(), loss
    assert loss["bracket_end"] == (T0 + BRACKET).isoformat(), loss
    assert loss["bracket_seconds"] == int(BRACKET.total_seconds())
    assert loss["first_detected_missing_at"] == (T0 + BRACKET).isoformat()

    written = _lines(store / probe.LOSSES_FILENAME)
    assert written == [loss], "the record is only durable if the file holds it whole"
    assert _lines(store / probe.SAMPLES_FILENAME)[0]["untracked"] == [lost]


async def test_a_path_still_on_disk_that_left_the_untracked_set_is_a_settle_not_a_loss(
        vault, store):
    """The one false-positive the sampler must not produce: the sweep commit that
    tracks a note removes it from the untracked set exactly like a deletion looks. A
    note that is committed and still standing is recorded as settled, and alerts
    nothing — a probe that cried wolf inside the window would be a red instrument."""
    note = _note(vault)
    await _run(vault, store, T0)
    _commit(vault, "nightly-reflection: pre-flight sweep")
    assert (vault / note).exists()

    second = await _run(vault, store, T0 + BRACKET)
    assert second["losses"] == [], second
    assert second["settled"] == [note], second
    assert not (store / probe.LOSSES_FILENAME).exists() or \
        _lines(store / probe.LOSSES_FILENAME) == []


async def test_a_note_that_became_git_ignored_is_recorded_as_dropped_not_as_a_loss(
        vault, store):
    """The third way a path leaves the untracked set: still standing on disk, never
    committed, and newly covered by an ignore rule. Neither a loss nor a settle, and a
    bucket that names nothing would hide it, so it is recorded — and alerts nothing."""
    note = _note(vault)
    await _run(vault, store, T0)
    (vault / ".gitignore").write_text(f"/{note}\n", encoding="utf-8")
    _commit(vault, "gitignore: park a working file")
    assert (vault / note).exists(), "this node's premise is a note that is still there"

    second = await _run(vault, store, T0 + BRACKET)
    assert second["dropped"] == [note], second
    assert second["settled"] == [] and second["losses"] == [], second


async def test_a_healthy_sample_after_a_loss_does_not_report_the_same_path_twice(
        vault, store):
    """The loss is a transition, not a state: once reported, the path is gone from the
    previous sample too, so the next beat reports nothing and the alert fires once."""
    lost = _note(vault)
    await _run(vault, store, T0)
    (vault / lost).unlink()
    assert len((await _run(vault, store, T0 + BRACKET))["losses"]) == 1
    assert (await _run(vault, store, T0 + 2 * BRACKET))["losses"] == []


# ── clause 2: never_tracked vs tracked, and HEAD at both bracketing samples ──────────

async def test_a_newly_missing_path_is_recorded_never_tracked_with_both_head_shas(
        vault, store):
    """Clause 2: `git log -- <path>` empty is what makes this class anonymous, so the
    record says so explicitly and carries the HEAD sha sampled at EACH end of the
    bracket — read at the samples, not twice at detection, which is why the sweep commit
    between them shows up as a different sha."""
    lost = _note(vault)
    head_before = _git(vault, "rev-parse", "--short", "HEAD").strip()
    await _run(vault, store, T0)

    _note(vault, "another.md")
    # Only the other note is swept: this is what a real window looks like — one commit
    # lands and the note under watch is still untracked after it. A `git add -A` sweep
    # would track it too and turn this node into the `tracked` case by accident.
    head_after = _commit_paths(vault, ["knowledge/research/another.md"],
                               "nightly-reflection: pre-flight sweep")
    assert head_after != head_before, "the two samples must be able to disagree"
    (vault / lost).unlink()
    loss = (await _run(vault, store, T0 + BRACKET))["losses"][0]

    assert loss["tracked"] == probe.NEVER_TRACKED, loss
    assert _git(vault, "log", "--format=%H", "--", lost).strip() == "", (
        "this node's premise is a path with no commit history — git says otherwise")
    assert loss["head_at_bracket_start"] == head_before, loss
    assert loss["head_at_bracket_end"] == head_after, loss


async def test_a_loss_whose_path_has_commit_history_is_recorded_tracked(vault, store):
    """Clause 2's other arm, and the shape that makes the two distinguishable: a note
    restored by `research_store recover` is an untracked file at a path that DOES have
    commits (its #4860-style tracked copy was deleted in one). `git log -- <path>` is
    non-empty there, so the loss is a `git log` question and not an anonymous one."""
    name = "restored-by-recover.md"
    _note(vault, name)
    _commit(vault, "research: settle a note")
    _git(vault, "-c", "user.email=probe@test.invalid", "-c", "user.name=probe",
         "rm", "-q", "--cached", f"knowledge/research/{name}")
    _git(vault, "-c", "user.email=probe@test.invalid", "-c", "user.name=probe",
         "commit", "-q", "-m", "research: drop it again")
    # The file is now tracked-and-deleted; `recover` puts the bytes back untracked.
    (vault / "knowledge" / "research" / name).write_text(f"# {name}\n", encoding="utf-8")

    first = await _run(vault, store, T0)
    assert first["untracked"] == [f"knowledge/research/{name}"], first
    (vault / "knowledge" / "research" / name).unlink()
    loss = (await _run(vault, store, T0 + BRACKET))["losses"][0]

    assert loss["tracked"] == probe.TRACKED, loss
    assert loss["path"] == f"knowledge/research/{name}"


# ── the sync client's state over the bracket, recorded at each sample ────────────────

async def test_the_sync_state_of_both_bracketing_samples_rides_on_the_loss_record(
        vault, store):
    """The item's first live candidate is the bidirectional Obsidian sync client, and its
    state is only evidence if it was sampled INSIDE the window. `pid_alive` -> `pid_alive`
    with a changed pid is a restart overlapping the bracket; the same pid through it is a
    client that was live the whole time."""
    lost = _note(vault)
    restarted = {**SYNC_ALIVE, "pid": 3001, "uptime": "0:01:12"}
    # ONE reader over both beats, answering per sample: each `run_probe` calls it once,
    # so a reader built fresh for the second beat would hand back its FIRST answer and
    # the record would say the client never moved.
    reader = _sync_at(SYNC_ALIVE, restarted)
    await _run(vault, store, T0, sync_reader=reader)
    (vault / lost).unlink()
    loss = (await _run(vault, store, T0 + BRACKET, sync_reader=reader))["losses"][0]

    assert loss["sync_at_bracket_start"] == SYNC_ALIVE, loss
    assert loss["sync_at_bracket_end"] == restarted, loss
    assert loss["sync_pid_changed_over_bracket"] is True, loss


async def test_an_unchanged_pid_across_the_bracket_is_recorded_as_no_restart(vault,
                                                                             store):
    lost = _note(vault)
    await _run(vault, store, T0, sync_reader=lambda: SYNC_ALIVE)
    (vault / lost).unlink()
    loss = (await _run(vault, store, T0 + BRACKET,
                       sync_reader=lambda: SYNC_ALIVE))["losses"][0]
    assert loss["sync_pid_changed_over_bracket"] is False, loss


def test_the_sync_state_reader_asks_supervisor_about_the_obsidian_sync_program():
    """The one input the bracket names a writer from is read for real, and the shape is
    `supervisorctl`'s own status line — parsed here from the recorded live output
    (`agent-obsidian-sync RUNNING pid 2836, uptime 10 days, 7:52:03`), with the argv
    pinned because a reader that asks supervisor about the wrong program attributes the
    loss to a service nobody runs."""
    seen: list[list[str]] = []

    class Proc:
        returncode = 0
        stderr = ""
        stdout = ("agent-obsidian-sync              RUNNING   "
                  "pid 2836, uptime 10 days, 7:52:03\n")

    def runner(argv, **kw):
        seen.append(argv)
        return Proc()

    state = probe.obsidian_sync_state(runner=runner)
    assert seen and seen[0][-2:] == ["status", probe.OBSIDIAN_SYNC_PROGRAM], seen
    assert "-c" in seen[0], seen
    assert state["state"] == "RUNNING" and state["pid"] == 2836, state
    assert state["uptime"] == "10 days, 7:52:03", state
    assert state["program"] == probe.OBSIDIAN_SYNC_PROGRAM

    class Stopped(Proc):
        stdout = "agent-obsidian-sync              STOPPED   Not started\n"

    assert probe.obsidian_sync_state(runner=lambda a, **k: Stopped())["pid"] is None

    class Broken(Proc):
        returncode = 4
        stdout = "unix:///run/supervisor/supervisor.sock refused connection\n"

    unknown = probe.obsidian_sync_state(runner=lambda a, **k: Broken())
    assert unknown["state"] == "UNKNOWN", unknown
    assert unknown["pid"] is None


def test_an_unreadable_supervisor_is_recorded_as_unknown_and_not_as_running():
    """The reader swallows nothing: an exception from the runner, which is what a
    missing binary or a timeout raises, must become `UNKNOWN` — the alert then says the
    bracket is not attributable, instead of the silence that reads as `wasn't running`."""
    def runner(argv, **kw):
        raise OSError("supervisorctl: command not found")

    state = probe.obsidian_sync_state(runner=runner)
    assert state["state"] == "UNKNOWN", state
    assert state["reason"], state


# ── the store cannot grow without bound ─────────────────────────────────────────────

async def test_the_sample_log_is_pruned_to_its_bound_and_keeps_the_newest_line(vault,
                                                                              store,
                                                                              monkeypatch):
    """A 240 s sampler writes 360 lines a day forever unless something bounds it, and a
    bounded log that loses the NEWEST line would lose the bracket in progress."""
    monkeypatch.setattr(probe, "_MAX_SAMPLES_KEPT", 3)
    for i in range(7):
        await _run(vault, store, T0 + dt.timedelta(seconds=240 * i))
    kept = _lines(store / probe.SAMPLES_FILENAME)
    assert len(kept) == 3, kept
    assert [r["at"] for r in kept] == [(T0 + dt.timedelta(seconds=240 * i)).isoformat()
                                       for i in (4, 5, 6)], kept


# ── helpers ──────────────────────────────────────────────────────────────────────────

async def _run(vault, store, now, sync_reader=None):
    """`run_probe` is synchronous (git and `supervisorctl` are subprocesses), and the
    watchdog runs it in an executor; the tests call it directly and await it so the same
    call shape serves both."""
    import asyncio

    return await asyncio.get_event_loop().run_in_executor(
        None, lambda: probe.run_probe(vault, store_dir=store, now=now,
                                      sync_reader=sync_reader))


async def test_a_loss_record_is_synced_to_storage_as_it_is_appended(vault, store,
                                                                   monkeypatch):
    """The bracket is the deliverable, so it does not live in page cache: `_append` syncs
    the file it just wrote. The honest form of this node counts the sync against the
    appended file's own descriptor — the file landing at the storage layer is the claim
    under test, and a power loss with the bracket unwritten would reproduce the exact
    silence this module was built to end.
    """
    import os

    synced: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(fd))

    lost = _note(vault)
    await _run(vault, store, T0)
    (vault / lost).unlink()
    await _run(vault, store, T0 + BRACKET)

    assert synced, "no file was synced, so the loss record stays in page cache"
    assert (store / probe.LOSSES_FILENAME).is_file()
