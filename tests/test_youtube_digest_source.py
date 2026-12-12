"""youtube-digest — one video per visible session, and what makes it trustworthy.

The digest and the Lloyd eval moved out of a script that POSTed to the model
into a real session so the transcript is reviewable. Pinned here: the prompt
carries the paths and Alan's adoption rules; disk decides whether a note was
written; a `FILED:` claim is verified; a failed turn is reported to the
script's state (which owns the retry) and a drain is not; the toolbox denies
the shell and the automod loop; and the producer interleaves channels under a
bounded queue depth.

Since #737 the protocol itself is not in this file: `build_prompt` loads the
vault's `youtube-digest` skill and renders it with the per-bundle `<video>`
task block, so the last section pins the loader, the one brace-free placeholder
surface, and the failure when the skill is gone.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from workers.queue import QueueItem, WorkQueue
from workers.sources import youtube_digest as Y
from workers.sources._common import DrainActive, TurnTimeout, WORKER_AUTOMOD_BAN


def _item(payload: dict, item_id: int = 1) -> QueueItem:
    return QueueItem(id=item_id, source=Y.NAME, kind="video", priority=60, payload=payload,
                     dedup_key=None, state="running", attempts=1, enqueued_at="",
                     claimed_at=None, claimed_by=None, completed_at=None, error=None)


#: A string that exists ONLY inside the bundle's third-party text files, so that
#: "this prompt carries no raw bundle text" is a measurement and not a proxy. The
#: review rung's advisory on the previous round was that
#: `assert "words\n" not in prompt` — the string a transcript happens to contain —
#: "would pass on a transcript inlined without a line ending in that word". A probe
#: the producer plants is the form that cannot be accidentally absent.
BUNDLE_PROBE = "THIRD-PARTY-BUNDLE-TEXT-PROBE-9f2c"


def _meta(tmp_path: Path, *, existing: str | None = None) -> dict:
    bdir = tmp_path / "bundles" / "abc123"
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "transcript.txt").write_text(f"{BUNDLE_PROBE}\n" + "words\n" * 50)
    (bdir / "meta.json").write_text(f'{{"probe": "{BUNDLE_PROBE}"}}')
    (bdir / "measurements.json").write_text(f'{{"probe": "{BUNDLE_PROBE}"}}')
    # #3905: `build_prompt` brackets an enrichment entry only when the note its
    # `note_path` names is actually on disk, so the fixture is a PAIR and every
    # prompt rendered from `_meta` crosses both sides of that branch. The file
    # below is real under tmp_path; `ghost-widget.md` is deliberately never
    # created. That mirrors the way a bundle comes to name a note that does not
    # exist: `register_paper` (`scripts/youtube_channel_monitor.py:1803-1808`)
    # writes the stub only for a row that already carries a summary, yet passes
    # the path through on a `pending` row, and `--fetch` reuses an on-disk bundle
    # (`:2667`), so a note removed after the fetch is still listed next time.
    notes_dir = tmp_path / "vault" / "github"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "acme-harness.md").write_text(
        "---\nsegment: knowledge\n---\n# acme-harness\n")
    target = existing or str(tmp_path / "vault" / "20260904-second-harness.md")
    return {
        "channel_key": "discover-ai", "channel_handle": "code4AI", "channel_name": "Discover AI",
        "video_id": "abc123", "url": "https://www.youtube.com/watch?v=abc123",
        "title": "Claude Code Improves Massively w/ 2nd Harness", "published": "20260904",
        "bundle_dir": str(bdir), "meta_path": str(bdir / "meta.json"),
        "transcript_path": str(bdir / "transcript.txt"), "transcript_words": 6000,
        "transcript_lines": 420, "entities": {}, "existing_note": existing, "target_note": target,
        "enrichment": {"github": [{"note_path": str(notes_dir / "acme-harness.md")},
                                  {"note_path": str(notes_dir / "ghost-widget.md")}],
                       "papers": []},
        "measurements_path": str(bdir / "measurements.json"),
        "measurements_summary": "prefix-cache hit rate since boot 68.7%; KV cache 79% used",
    }


class _Script:
    """Stand-in for the monitor script: records calls, answers by mode."""

    def __init__(self, fetch: dict, pending: dict[str, list] | None = None):
        self.fetch = fetch
        self.pending = pending or {}
        self.calls: list[tuple] = []

    async def __call__(self, channel, *args, timeout):
        self.calls.append((channel, *args))
        mode = args[0].split("=", 1)[0]
        if mode == "--fetch":
            return self.fetch
        if mode == "--register-new":
            return {"ok": True, "pending": self.pending.get(channel, [])}
        return {"ok": True}

    def modes(self):
        return [c[1].split("=", 1)[0] for c in self.calls]

    def opt(self, call_index, name):
        """The value of `--name` on one recorded call, which rides attached
        to its option — see `_script`. Returns None when it is absent."""
        for arg in self.calls[call_index][1:]:
            if arg.startswith(f"{name}="):
                return arg[len(name) + 1:]
        return None


def _turn(text: str, *, writes: Path | None = None, video_id: str = "abc123",
          raises: Exception | None = None, stop_reason: str = "stop",
          structured: dict | None = None, structured_error: str = ""):
    """A stand-in digest turn. `writes=` means THE TURN ITSELF put the note on disk.

    That is what it meant before the #2932 pilot and what it means again after #3201
    reverted it: the video path is one session and that session holds `Write`. While
    the pilot was live, `writes=` meant "stage B lands this" and the reader's reply
    carried the note inside a `## NOTE_DOCUMENT` fence — the shape whose absence, 79
    times in six days, is why the path came back (`handoff_missing_field:note_document`).
    The fenced handoff is still exercised, as a unit, by
    `test_the_two_stage_machinery_is_intact_for_a_reattempt`.
    """
    async def run(prompt, **kwargs):
        run.prompt = prompt
        run.kwargs = kwargs
        if raises is not None:
            raise raises
        if writes is not None:
            writes.parent.mkdir(parents=True, exist_ok=True)
            writes.write_text(f"---\nsegment: knowledge\nvideo_id: {video_id}\n---\n# Note\n\n" + "body " * 200)
        return {"text": text, "session_id": "20260908_youtubed_ab12", "stop_reason": stop_reason,
                "num_turns": 9, "errors": [], "structured": structured,
                "structured_error": structured_error}
    run.prompt = ""
    run.kwargs = {}
    return run


BLOCK = """\
Done. Here is the summary.

RESULT: written
NOTE: {note}
RELEVANCE: 82
VERDICT: actionable
AREAS: harness, automod
SOURCE_KIND: open-source
APPROACH: adopt
IDEA: Run a second, cheaper harness that reviews the primary's tool plan before dispatch
DUPLICATE_OF: none
FILED: #523
"""


@pytest.fixture
def backlog(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "obsidian" / "backlog"
    d.mkdir(parents=True)
    monkeypatch.setattr(Y, "BACKLOG_DIR", d)
    monkeypatch.setattr(Y, "_vault_dirty_paths", lambda: set())
    return d


def _filed(backlog: Path, item_id: int, video_id: str = "abc123", tag: str = "youtube-eval") -> Path:
    p = backlog / f"{item_id}-second-harness.md"
    p.write_text(f"---\nstatus: draft\nboard: lloyd\ntags:\n- {tag}\n- discover-ai\n---\n\n"
                 f"# Evaluate a second harness\n\nSource: https://www.youtube.com/watch?v={video_id}\n")
    return p


# ---------------------------------------------------------------------------
# The RESULT block
# ---------------------------------------------------------------------------


def test_a_well_formed_block_parses():
    p = Y.parse_result(BLOCK.format(note="/v/n.md"))
    assert p["result"] == "written" and p["note"] == "/v/n.md"
    assert p["relevance"] == 82 and p["verdict"] == "actionable"
    assert p["areas"] == ["harness", "automod"]
    assert p["source_kind"] == "open-source" and p["approach"] == "adopt"
    assert p["idea"].startswith("Run a second")
    assert p["duplicate_of"] is None and p["filed"] == 523


def test_the_last_block_wins_and_vocabulary_is_enforced():
    text = BLOCK.format(note="/v/a.md") + "\nOn reflection:\n\nRESULT: kept\nNOTE: /v/b.md\nRELEVANCE: 130\nVERDICT: Worth a look\nAREAS: harness, cooking\nSOURCE_KIND: proprietary\nAPPROACH: none\nIDEA: none\nDUPLICATE_OF: #12\nFILED: none\n"
    p = Y.parse_result(text)
    assert p["result"] == "kept" and p["note"] == "/v/b.md"
    assert p["relevance"] == 100, "clamped"
    assert p["verdict"] == "worth_a_look"
    assert p["areas"] == ["harness"], "unknown areas dropped, not failed"
    assert p["source_kind"] is None and p["approach"] == "none"
    assert p["idea"] == "" and p["duplicate_of"] == 12 and p["filed"] is None
    assert Y.parse_result("no block here") is None


# ---------------------------------------------------------------------------
# The prompt
# ---------------------------------------------------------------------------


def test_prompt_carries_the_paths_the_rules_and_the_tracked_items(tmp_path):
    meta = _meta(tmp_path)
    prompt = Y.build_prompt(meta, [{"id": 500, "title": "Adopt WIKISKILL-style skill compilation"}])
    assert meta["transcript_path"] in prompt and meta["meta_path"] in prompt
    assert meta["target_note"] in prompt and str(Y.PROFILE_PATH) in prompt
    assert "channel: code4AI" in prompt and "video_id: abc123" in prompt
    assert "#500 Adopt WIKISKILL" in prompt
    # Bracketed because the fixture CREATED `acme-harness.md` on disk (#3905);
    # the same render leaves `ghost-widget`, whose file does not exist, bare.
    # So this line pins the link half of the pair rule, not unconditional
    # bracketing — see the node below for the other half.
    assert "[[acme-harness]]" in prompt
    assert "ghost-widget" in prompt and "[[ghost-widget]]" not in prompt
    assert "No note exists" in prompt
    # Alan's rule: open source may be adopted, commercial is recreated.
    assert "open-source" in prompt and "direct adoption" in prompt
    assert "commercial" in prompt and "never adopted" in prompt and "recreating locally" in prompt
    assert "backlog_write_task" in prompt and "youtube-eval" in prompt and "discover-ai" in prompt
    # The first session rated a talk on the assumption that the prefix stayed
    # cached while the live counter read 68.7%: measured claims get checked.
    assert "check the live number first" in prompt
    assert meta["measurements_path"] in prompt and "68.7%" in prompt
    assert "cannot reach loopback" in prompt
    assert prompt.rstrip().endswith("say why in one line before the block.")
    assert "RESULT: <written|kept|failed>" in prompt


def test_an_enrichment_entry_is_bracketed_only_when_its_note_is_on_disk(tmp_path):
    """#3905: a wikilink is emitted only where the vault file exists.

    This one render is the emission surface for every wikilink a digest note
    can carry, and a bracket around a name that has no note behind it is an
    orphan the referential-integrity pass has to explain afterwards —
    `enrichment=` in `workers/sources/youtube_digest.py` used to bracket every
    stem unconditionally.

    The fixture is the pair, so this node IS the branch: restore unconditional
    bracketing and `[[ghost-widget]]` appears and the second assert fails;
    make the renderer skip an off-disk entry instead of naming it plainly and
    the third assert fails.
    """
    prompt = Y.build_prompt(_meta(tmp_path), [])
    assert "[[acme-harness]]" in prompt, "the on-disk note keeps its wikilink"
    assert "[[ghost-widget]]" not in prompt, (
        "an entry with no note at its note_path was rendered as a link")
    assert "ghost-widget" in prompt, (
        "the name still has to reach the session; only the brackets were wrong")


def test_the_task_block_says_a_plainly_named_entry_is_a_name_not_a_link():
    """#3905: the session copies the brackets it is given, so the block labels them.

    A digest turn reproduces the enrichment list verbatim into the note's
    `## Related Resources` section: line 68 of the Discover AI note for
    "Post-Train Your Local AI" under knowledge/youtube/Discover_AI/ reads
    `- https://github.com/siyan-zhao/OPSD — [[siyan-zhao-OPSD]]`, brackets and
    all. A bare name in the prompt only stays bare in the note if the protocol
    says what a bare name means.
    """
    line = next(ln for ln in Y.TASK_BLOCK.splitlines() if "None detected" in ln)
    assert "not a link" in line and "bracket" in line, (
        "the Related Resources line must state that an enrichment entry printed "
        "without brackets is a name, so brackets are copied only where given")


def test_prompt_tells_the_session_about_an_existing_note(tmp_path):
    existing = str(tmp_path / "vault" / "20260904-old.md")
    prompt = Y.build_prompt(_meta(tmp_path, existing=existing), [])
    assert "already exists at that path" in prompt and "RESULT: kept" in prompt
    assert prompt.count(existing) >= 2, "existing_note field and the target path"
    assert "- none yet" in prompt


def test_the_toolbox_denies_the_shell_and_the_loop_but_keeps_the_job():
    for tool in WORKER_AUTOMOD_BAN:
        assert tool in Y.DISALLOWED
    for tool in ("Bash", "Edit", "Task", "autonomy_write_task", "research_propose", "http_request"):
        assert tool in Y.DISALLOWED
    for tool in ("Read", "Write", "backlog_write_task", "backlog_tasks", "vault_recall", "http_fetch"):
        assert tool not in Y.DISALLOWED, f"{tool} is the job"


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


async def test_a_good_turn_is_recorded_with_a_verified_filing(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])
    script = _Script({"ok": True, "meta": meta})
    turn = _turn(BLOCK.format(note=note), writes=note)
    _filed(backlog, 523)
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", turn)

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123", "max_turns": 33}))

    assert result["status"] == "success", result
    assert result["artifact_path"] == str(note)
    assert "actionable (82)" in result["summary"] and "filed #523" in result["summary"]
    assert script.modes() == ["--fetch", "--complete", "--eval-report"]
    assert script.opt(1, "--complete") == "abc123" and script.opt(1, "--note") == str(note)
    ev = json.loads(script.opt(1, "--eval-json"))
    assert ev["filed"] == 523 and ev["verdict"] == "actionable" and ev["session_id"] == "20260908_youtubed_ab12"
    # Resolved from `workers.sources.youtube-digest.inner_voice`, not passed
    # by the source — one reader for the switch, or the config is decoration.
    assert "inner_voice" not in turn.kwargs
    from workers.sources._common import source_inner_voice
    # Off since cut 1 of senses-not-supervision: the turn is still a real,
    # recorded session — that was the point, and it holds — but the observer
    # no longer watches unattended turns. The source passes no override, so
    # config is the whole of it.
    assert source_inner_voice(Y.NAME) is False
    assert turn.kwargs["max_turns"] == 33 and turn.kwargs["source"] == Y.NAME
    assert set(Y.DISALLOWED) <= set(turn.kwargs["extra_disallowed"])
    assert turn.kwargs["title"].startswith("Discover AI: Claude Code")


async def test_an_unverifiable_filing_claim_is_not_recorded_as_filed(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn(BLOCK.format(note=note), writes=note))
    _filed(backlog, 523, video_id="someotherv1d")   # exists, but not about this video

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))

    assert result["status"] == "success"
    ev = json.loads(script.opt(1, "--eval-json"))
    assert "filed" not in ev and ev["filed_unverified"] == 523
    assert "unverified" in result["summary"]


async def test_no_note_on_disk_is_a_failure_reported_to_the_script(tmp_path, backlog, monkeypatch):
    """The model's text says written; the path is empty. Disk decides, and
    the script's state — which owns the retry — hears about it."""
    meta = _meta(tmp_path)
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session",
                        _turn(BLOCK.format(note=meta["target_note"]), stop_reason="max_turns"))

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))

    assert result["status"] == "failed"
    assert script.modes() == ["--fetch", "--fail"]
    reason = script.opt(1, "--reason")
    assert "max_turns" in reason and "without a note" in reason
    assert result["meta"]["empty_response"] is False and result["meta"]["stop_reason"] == "max_turns"


async def test_a_note_for_a_different_video_does_not_count(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session",
                        _turn(BLOCK.format(note=note), writes=note, video_id="zzz999"))
    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))
    assert result["status"] == "failed" and "--fail" in script.modes()


async def test_a_fetch_failure_is_reported_without_a_session(tmp_path, backlog, monkeypatch):
    script = _Script({"ok": False, "video_id": "abc123", "error": "Could not fetch transcript: none", "failure_count": 2})
    ran = []

    async def never(*a, **k):
        ran.append(1)

    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", never)
    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))
    assert result["status"] == "failed" and "transcript" in result["summary"]
    assert ran == [] and script.modes() == ["--fetch"], "the script already counted the attempt"
    assert result["meta"]["failure_count"] == 2


async def test_a_fetch_crash_is_counted_so_the_row_cannot_spin_forever(tmp_path, backlog, monkeypatch):
    """An `ok: False` was already counted by the script. A *crash* was not —
    the script exited before it marked anything — so the row stays `pending`
    and `pending_entries` re-offers it every tick with nothing about the next
    attempt different. Counting it puts the row behind the retry bound."""
    calls = []

    async def script(channel, *args, timeout):
        calls.append((channel, *args))
        if args[0].startswith("--fetch"):
            raise Y.ScriptError("--fetch rc=2: expected one argument")
        return {"ok": True}

    ran = []

    async def never(*a, **k):
        ran.append(1)

    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", never)
    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))

    assert result["status"] == "failed" and result["meta"]["fetch_crashed"] is True
    assert ran == [], "no session for a video whose bundle does not exist"
    assert [c[1].split("=", 1)[0] for c in calls] == ["--fetch", "--fail"]
    assert "fetch crashed" in calls[1][2]


class _Subprocess:
    """Stand-in for the monitor script as a *process*, so the real `_script`
    builds the argv. Records every command line it is handed."""

    def __init__(self, fetch: dict):
        self.fetch = fetch
        self.cmds: list[list[str]] = []

    async def __call__(self, *cmd, stdout=None, stderr=None):
        self.cmds.append(list(cmd))
        payload = self.fetch if any(a.startswith("--fetch") for a in cmd) else {"ok": True}

        class _Proc:
            returncode = 0

            async def communicate(self):
                return (f"{Y.JSON_MARK}{json.dumps(payload)}\n".encode(), b"")

        return _Proc()

    def dashed(self) -> list[str]:
        """Every argument argparse would read as a flag rather than a value."""
        return [a for cmd in self.cmds for a in cmd
                if a.startswith("-") and not a.startswith("--")]

    def modes(self) -> list[str]:
        return [a.split("=", 1)[0] for cmd in self.cmds for a in cmd
                if a.startswith("--") and a not in ("--channel", "--json")
                and not a.startswith(("--note", "--reason", "--eval-json"))]


async def test_a_video_id_starting_with_a_dash_reaches_the_script(tmp_path, backlog, monkeypatch):
    """YouTube ids are base64url, so roughly one in forty begins with `-`. As
    its own argv token argparse reads it as a flag and the script exits 2 with
    its usage text — the video is not failed, it is unattemptable. Seven such
    ids sat at the head of the two channels' newest-first queues on
    2026-09-09 and burned 89 runs; Discover AI stopped draining entirely.

    The real `_script` builds the argv here, so this covers every option it
    hands a value: `--fetch` on the way in and `--fail` on the way out.
    """
    proc = _Subprocess({"ok": True, "meta": _meta(tmp_path)})
    monkeypatch.setattr(Y.asyncio, "create_subprocess_exec", proc)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("", raises=TurnTimeout("1800s")))

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "-f_iTetjgvE"}))

    assert result["status"] == "failed" and result["meta"]["turn_timeout"] is True
    assert proc.modes() == ["--fetch", "--fail"]
    assert any("--fetch=-f_iTetjgvE" in cmd for cmd in proc.cmds), proc.cmds
    assert any("--fail=-f_iTetjgvE" in cmd for cmd in proc.cmds), proc.cmds
    assert proc.dashed() == [], f"argparse reads these as flags: {proc.dashed()}"


async def test_a_drain_is_skipped_and_not_counted_against_the_video(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("", raises=DrainActive("landing")))
    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))
    assert result["status"] == "skipped"
    assert script.modes() == ["--fetch"], "no --fail: the entry stays fetched and is re-offered"


async def test_a_turn_timeout_is_a_counted_failure(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("", raises=TurnTimeout("1800s")))
    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))
    assert result["status"] == "failed" and result["meta"]["turn_timeout"] is True
    assert script.modes() == ["--fetch", "--fail"] and "timeout" in script.opt(1, "--reason")


async def test_an_infra_shaped_turn_is_not_counted_against_the_video(tmp_path, backlog, monkeypatch):
    """No text and no stop reason: the engine was unreachable. The row stays
    fetched (no --fail), and the run is recorded as an infra failure."""
    existing = tmp_path / "vault" / "20260904-old.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\nsegment: knowledge\nvideo_id: abc123\n---\n# Old\n\n" + "body " * 200)
    meta = _meta(tmp_path, existing=str(existing))
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("", stop_reason=None))
    result = await Y.execute(_item({"channel": "ai-engineer", "video_id": "abc123"}))
    assert result["status"] == "failed" and result["meta"]["infra"] is True
    assert script.modes() == ["--fetch"], "an outage must not burn the video's retries"


async def test_a_pre_existing_note_is_not_proof_the_turn_ran(tmp_path, backlog, monkeypatch):
    """The 2026-09-09 misrecording: the engine was down, the turn returned
    prose with no RESULT block over an old note, and the source called it
    completed because the file was there."""
    existing = tmp_path / "vault" / "20260904-old.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\nsegment: knowledge\nvideo_id: abc123\n---\n# Old\n\n" + "body " * 200)
    meta = _meta(tmp_path, existing=str(existing))
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session",
                        _turn("I could not finish.", stop_reason="max_turns"))
    result = await Y.execute(_item({"channel": "ai-engineer", "video_id": "abc123"}))
    assert result["status"] == "failed"
    assert script.modes() == ["--fetch", "--fail"] and "pre-existing note" in script.opt(1, "--reason")


async def test_a_kept_note_is_a_success(tmp_path, backlog, monkeypatch):
    existing = tmp_path / "vault" / "20260904-old.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\nsegment: knowledge\nvideo_id: abc123\n---\n# Old\n\n" + "body " * 200)
    meta = _meta(tmp_path, existing=str(existing))
    script = _Script({"ok": True, "meta": meta})
    text = BLOCK.format(note=existing).replace("RESULT: written", "RESULT: kept").replace("FILED: #523", "FILED: none")
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn(text))
    result = await Y.execute(_item({"channel": "ai-engineer", "video_id": "abc123"}))
    assert result["status"] == "success" and "note kept" in result["summary"]
    assert json.loads(script.opt(1, "--eval-json"))["note_result"] == "kept"


# ---------------------------------------------------------------------------
# The measurement pointer a re-digest must not lose
#
# The carry-across rule is the vault skill's prose; what is pinned here is the
# mechanical notice that a rewrite lost the section, on both edges of it. HEAD's
# copy is not a commit a test can make in the live vault, so it is handed over as
# the answer to the one `git show` the guard issues, and the argv is asserted: a
# guard that read the working tree instead of HEAD would compare a file with
# itself and pass on every loss.
#
# `Y.VAULT_ROOT` is patched so the note sits INSIDE a vault root at all (every
# other node in this file writes under `tmp_path/vault`, outside it, which is why
# they never reach the compare). The file already names a vault root — its
# `backlog` fixture writes under `tmp_path / "obsidian"` — so it is already in
# `scripts.automod.vault_guards.guard_selection`'s selection (measured 2026-12-12:
# 375 files, this one among them), and these nodes add nothing to what a vault
# land already pays for.
# ---------------------------------------------------------------------------


def _digest_note(*, measured: str) -> str:
    """A note the digest turn could hand back, with the section where we want it.

    `in_slot` is the shape the live video notes carry — the heading between
    `## Related Resources` and `## Open Questions`. `absent` is a rewrite that
    stopped emitting it; `out_of_slot` is one that emitted it after the questions,
    which is where a re-ordered tail puts it and where the schema's tail check
    stops reading it. Every variant clears `_note_is_real`'s floor.
    """
    section = ("## Measured in Lloyd\n\n"
               "- Tool-error rate over the last 40 runs: 11.2% to 4.1% "
               "(measured 2026-11-30 from `runs.meta_json`).\n")
    head = ("---\nsegment: knowledge\nvideo_id: abc123\n---\n"
            "# Second Harness\n\nIntro prose about the harness.\n\n"
            "## Related Resources\n\n- https://github.com/acme/harness\n\n")
    tail = ("## Open Questions\n\n- Does the second harness cut tool errors on a "
            "cold cache?\n\nClosing prose. " + "body " * 200 + "\n")
    if measured == "absent":
        return head + "\n" + tail
    if measured == "in_slot":
        return head + section + "\n" + tail
    return head + "\n" + tail + "\n" + section


class _ShowResult:
    def __init__(self, returncode: int, stdout: str):
        self.returncode = returncode
        self.stdout = stdout


def _git_show(head_text: str | None, *, committed: bool = True):
    """A `subprocess` stand-in whose `run` answers one `git show HEAD:<rel>`.

    `committed=False` is the never-committed note: exit 128 and an empty stdout,
    which is what git really answers for a path HEAD has no blob for.
    """
    state = {"cmds": []}

    def run(cmd, *, capture_output, text, timeout, check):
        state["cmds"].append(list(cmd))
        if not committed:
            return _ShowResult(128, "")
        return _ShowResult(0, head_text or "")

    return type("subprocess_stub", (), {
        "SubprocessError": subprocess.SubprocessError,
        "run": staticmethod(run),
        "cmds": state["cmds"],
    })()


def _rewrite_turn(disk: str, *, note: Path):
    """A digest turn that re-emits `note` with exactly `disk` bytes, and counts itself.

    The count is the clause it serves: a lost section is recorded, not undone, so
    the session launcher must still have been called exactly once when the run
    comes back failed — a guard that re-ran the digest would show up here.
    """
    async def run(prompt, **kwargs):
        run.calls += 1
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(disk)
        return {"text": BLOCK.format(note=note).replace("FILED: #523", "FILED: none"),
                "session_id": "20261204_youtubed_ab12", "stop_reason": "stop",
                "num_turns": 9, "errors": [], "structured": None, "structured_error": ""}
    run.calls = 0
    return run


async def _redigest(tmp_path, monkeypatch, backlog, *, head: str | None, disk: str,
                    committed: bool = True, claims_existing: bool = True):
    """Run one re-digest: HEAD holds `head`, the turn rewrites the note to `disk`.

    The bundle claims a pre-existing note (the `--requeue` shape: `register_since`
    re-pends a `completed` row and preserves its `existing_note`), and the note
    path sits under a vault root so the guard's `git show HEAD:<rel>` resolves.
    `claims_existing=False` leaves the key unset, which is a fresh note.
    """
    root = tmp_path / "vault"
    note = root / "knowledge" / "youtube" / "20260904-second-harness.md"
    meta = _meta(tmp_path, existing=str(note))
    if not claims_existing:
        meta["existing_note"] = None
    git = _git_show(head, committed=committed)
    turn = _rewrite_turn(disk, note=note)
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "VAULT_ROOT", root)
    monkeypatch.setattr(Y, "subprocess", git)
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", turn)
    result = await Y.execute(_item({"channel": "ai-engineer", "video_id": "abc123"}))
    return SimpleNamespace(result=result, script=script, git=git, turn=turn,
                           note=note, root=root)


async def test_a_measured_section_dropped_by_a_redigest_fails_the_run(tmp_path, monkeypatch, backlog):
    """HEAD carries the pointer, the rewrite does not: the run is failed, and the
    summary says which note lost it."""
    case = await _redigest(tmp_path, monkeypatch, backlog,
                           head=_digest_note(measured="in_slot"),
                           disk=_digest_note(measured="absent"))
    assert case.result["status"] == "failed"
    assert Y.MEASURED_HEADING in case.result["summary"], "the summary names the lost heading"
    assert str(case.note) in case.result["summary"]
    assert "dropped" in case.result["summary"]
    assert case.script.modes() == ["--fetch", "--fail"], "the failure rides the existing _fail call"
    assert Y.MEASURED_HEADING in case.script.opt(1, "--reason")


async def test_a_measured_section_moved_out_of_its_slot_fails_the_run(tmp_path, monkeypatch, backlog):
    """A rewrite that keeps the heading but pushes it past `## Open Questions`
    loses it just as far as the tail check is concerned, and fails the same way."""
    case = await _redigest(tmp_path, monkeypatch, backlog,
                           head=_digest_note(measured="in_slot"),
                           disk=_digest_note(measured="out_of_slot"))
    assert case.result["status"] == "failed"
    assert Y.MEASURED_HEADING in case.result["summary"] and "slot" in case.result["summary"]
    assert str(case.note) in case.result["summary"]
    assert case.script.modes() == ["--fetch", "--fail"]


async def test_a_measured_section_loss_records_the_flag_and_nothing_else(tmp_path, monkeypatch, backlog):
    """Record only: the flag is in the run meta, the note keeps the bytes the turn
    wrote, HEAD is read by the one route and no second session is started."""
    disk = _digest_note(measured="absent")
    case = await _redigest(tmp_path, monkeypatch, backlog,
                           head=_digest_note(measured="in_slot"), disk=disk)
    assert case.result["meta"]["measured_section_lost"] is True
    assert case.result["meta"]["note"] == str(case.note)
    assert case.note.read_text() == disk, "the note is left exactly as the turn wrote it"
    assert case.turn.calls == 1, "the session is not re-run"
    assert case.git.cmds == [["git", "-C", str(case.root), "show",
                              "HEAD:knowledge/youtube/20260904-second-harness.md"]], \
        "HEAD's copy, read once, through git -C <vault> show HEAD:<rel>"


async def test_a_measured_section_carried_across_still_completes(tmp_path, monkeypatch, backlog):
    """The compliant re-digest: the section survives in its slot, so the run
    completes and the note is marked complete by the script as it always was."""
    case = await _redigest(tmp_path, monkeypatch, backlog,
                           head=_digest_note(measured="in_slot"),
                           disk=_digest_note(measured="in_slot"))
    assert case.result["status"] == "success"
    assert "measured_section_lost" not in case.result["meta"]
    assert case.script.modes() == ["--fetch", "--complete", "--eval-report"]


async def test_a_measured_section_guard_is_inert_on_a_fresh_note(tmp_path, monkeypatch, backlog):
    """No `existing_note` in the bundle means nothing pre-existed to lose, so the
    guard is not entered at all — HEAD would have said 'section dropped', and the
    run completes exactly as it did before this check existed."""
    case = await _redigest(tmp_path, monkeypatch, backlog,
                           head=_digest_note(measured="in_slot"),
                           disk=_digest_note(measured="absent"),
                           claims_existing=False)
    assert case.result["status"] == "success"
    assert "measured_section_lost" not in case.result["meta"]
    assert case.git.cmds == [], "no HEAD read for a note the bundle does not claim pre-existed"
    assert case.script.modes() == ["--fetch", "--complete", "--eval-report"]


async def test_a_measured_section_guard_is_inert_when_head_has_no_blob(tmp_path, monkeypatch, backlog):
    """A note HEAD has no commit for — never committed, or committed nowhere yet —
    has no prior state to preserve, so a nonzero `git show` leaves the run alone."""
    case = await _redigest(tmp_path, monkeypatch, backlog,
                           head=_digest_note(measured="in_slot"),
                           disk=_digest_note(measured="absent"),
                           committed=False)
    assert case.result["status"] == "success"
    assert "measured_section_lost" not in case.result["meta"]
    assert case.script.modes() == ["--fetch", "--complete", "--eval-report"]


async def test_a_measured_section_guard_is_inert_when_head_never_carried_it(tmp_path, monkeypatch, backlog):
    """A note written before the convention, re-digested without the section, is
    not a loss this run caused: HEAD is the only thing this guard preserves."""
    case = await _redigest(tmp_path, monkeypatch, backlog,
                           head=_digest_note(measured="absent"),
                           disk=_digest_note(measured="absent"))
    assert case.result["status"] == "success"
    assert "measured_section_lost" not in case.result["meta"]
    assert case.script.modes() == ["--fetch", "--complete", "--eval-report"]


# ---------------------------------------------------------------------------
# Tracked items and the producer
# ---------------------------------------------------------------------------


def test_tracked_items_reads_only_this_evals_items(backlog):
    _filed(backlog, 510)
    _filed(backlog, 511, tag="spawned-by-triage")
    (backlog / "512-unrelated.md").write_text("---\ntags: [youtube-eval, harness]\n---\n\n# Flow style tags\n")
    got = Y.tracked_items()
    assert [t["id"] for t in got] == [510, 512]
    assert got[0]["title"] == "Evaluate a second harness"
    assert Y._filed_item_exists(510, "abc123") and not Y._filed_item_exists(510, "other")
    assert not Y._filed_item_exists(999, "abc123")


async def test_the_producer_interleaves_channels_under_a_bounded_depth(tmp_path, monkeypatch):
    queue = WorkQueue(tmp_path / "workers.db")
    pending = {
        "ai-engineer": [{"video_id": f"ae{i}", "title": f"AE {i}", "published": "20260908"} for i in range(20)],
        "discover-ai": [{"video_id": f"da{i}", "title": f"DA {i}", "published": "20260908"} for i in range(5)],
    }
    script = _Script({}, pending=pending)
    monkeypatch.setattr(Y, "_script", script)
    cfg = {"batch": 4, "channels": ["ai-engineer", "discover-ai"], "max_turns": 40}

    await Y.enqueue_if_due(queue, cfg)
    items = queue.list_items(source=Y.NAME)
    ids = [i.payload["video_id"] for i in items]
    assert sorted(ids) == ["ae0", "ae1", "da0", "da1"], "two each, not four AI Engineer"
    assert all(i.dedup_key == f"youtube-digest:{i.payload['channel']}:{i.payload['video_id']}" for i in items)
    assert all(i.payload["max_turns"] == 40 for i in items)

    # Full: the next tick adds nothing and does not even list the channels.
    calls_before = len(script.calls)
    await Y.enqueue_if_due(queue, cfg)
    assert len(queue.list_items(source=Y.NAME)) == 4
    assert len(script.calls) == calls_before


def test_execute_does_not_block_the_event_loop():
    import inspect
    src = inspect.getsource(Y.execute) + inspect.getsource(Y.enqueue_if_due)
    for pattern in ("subprocess.run", "subprocess.check_output", "time.sleep(", "urlopen("):
        assert pattern not in src


def test_a_filing_merged_into_an_existing_item_still_verifies(tmp_path):
    """`youtube-eval` writes merge like the loop's own since 2026-09-14. The
    item merged into need not carry the eval tag, and the merged text is at
    the end of the file, past the 20 kB head the check read — so a merged
    filing was recorded `filed_unverified`, "no such item on disk"."""
    d = tmp_path
    (d / "10-existing.md").write_text(
        "---\nstatus: draft\ntags: [backlog]\n---\n\n# Existing\n\n" + "x" * 30_000
        + "\n\n## Merged finding — 2026-09-14\n\nFrom video abc123XYZ: the idea.\n")
    assert Y._filed_item_exists(10, "abc123XYZ", backlog_dir=d)
    assert not Y._filed_item_exists(10, "other0video", backlog_dir=d)
    (d / "11-plain.md").write_text("---\nstatus: draft\ntags: [backlog]\n---\n\n# P\n\nabc123XYZ\n")
    assert not Y._filed_item_exists(11, "abc123XYZ", backlog_dir=d), "neither the tag nor a merge"


# ---------------------------------------------------------------------------
# The structured verdict (#710): the finalizer's object first, the block after
# ---------------------------------------------------------------------------


def _obj(result="written", **kw):
    base = {"result": result, "note": "n.md", "relevance": 140, "verdict": "worth_a_look",
            "areas": ["memory", "retrieval"], "source_kind": "paper",
            "approach": "experiment", "idea": "none", "duplicate_of": "none",
            "filed": "none"}
    base.update(kw)
    return base


def _old_note(tmp_path: Path) -> Path:
    existing = tmp_path / "vault" / "20260904-old.md"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text("---\nsegment: knowledge\nvideo_id: abc123\n---\n# Old\n\n" + "body " * 200)
    return existing


def test_the_schema_enums_are_the_parsers_vocabularies():
    props = Y.RESULT_SCHEMA["properties"]
    assert props["result"]["enum"] == ["written", "kept", "failed"] == list(Y._RESULTS)
    assert props["verdict"]["enum"] == list(Y.VERDICTS)
    assert props["source_kind"]["enum"] == list(Y.SOURCE_KINDS)
    assert props["approach"]["enum"] == list(Y.APPROACHES)
    assert props["areas"]["items"]["enum"] == list(Y.AREAS)
    assert Y.RESULT_SCHEMA["additionalProperties"] is False
    assert set(Y.RESULT_SCHEMA["required"]) == set(props)
    # Required, not forbidden (#2444). `_shape` slices nothing, so there was no
    # Python clamp for these caps to interfere with: they exist to turn a degenerate
    # draw into a reported divergence at a token count instead of advice to raise
    # harness.finalizer.max_tokens, and are pinned at their declared values in
    # tests/test_automod_schema_bounds.py.
    from app.harness.finalizer import _schema_is_bounded
    assert _schema_is_bounded(Y.RESULT_SCHEMA), "an open string leaf is back"
    assert props["note"]["maxLength"] == Y.DIGEST_NOTE_MAX == 400, props["note"]
    assert props["idea"]["maxLength"] == Y.DIGEST_IDEA_MAX == 400, props["idea"]


def test_the_structured_object_goes_through_the_same_clamps():
    got = Y.parse_verdict("", _obj(filed="#523", duplicate_of="none"))
    assert got["source"] == "structured"
    assert got["result"] == "written" and got["relevance"] == 100
    assert got["areas"] == ["memory", "retrieval"] and got["filed"] == 523
    assert got["duplicate_of"] is None and got["idea"] == ""


async def test_a_structured_verdict_wins_and_the_regex_is_never_reached(
        tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])
    script = _Script({"ok": True, "meta": meta})
    turn = _turn("prose with no block", writes=note, structured=_obj())
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", turn)

    def boom(text):
        raise AssertionError("parse_result reached with a structured verdict present")
    monkeypatch.setattr(Y, "parse_result", boom)

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))
    assert result["status"] == "success"
    assert turn.kwargs["final_schema"] is Y.RESULT_SCHEMA
    assert result["meta"]["verdict_source"] == "structured"
    assert json.loads(script.opt(1, "--eval-json"))["verdict"] == "worth_a_look"


async def test_no_object_falls_back_to_the_block_and_says_so(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])
    script = _Script({"ok": True, "meta": meta})
    _filed(backlog, 523)
    seen = []
    real = Y.parse_result
    monkeypatch.setattr(Y, "parse_result", lambda text: seen.append(text) or real(text))
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn(
        BLOCK.format(note=note), writes=note,
        structured_error="finalizer failed: output is not JSON"))

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))
    assert seen and result["status"] == "success"
    assert result["meta"]["verdict_source"] == "regex"
    assert result["meta"]["structured_error"] == "finalizer failed: output is not JSON"


async def test_the_kill_switch_rides_in_the_payload(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])
    monkeypatch.setattr(Y, "_script", _Script({"ok": True, "meta": meta}))
    turn = _turn(BLOCK.format(note=note), writes=note)
    monkeypatch.setattr(Y, "run_prompt_in_session", turn)
    await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123",
                           "structured_verdict": False}))
    assert turn.kwargs["final_schema"] is None


async def test_an_unreadable_verdict_over_an_old_note_is_not_a_turn_that_ran(
        tmp_path, backlog, monkeypatch):
    """The finalizer ran (so the stop was clean) and neither it nor the text
    produced a known outcome. "A clean stop with text" used to pass exactly
    this turn and record it completed over a note it never wrote."""
    existing = _old_note(tmp_path)
    meta = _meta(tmp_path, existing=str(existing))
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn(
        "RESULT: probably_fine\nVERDICT: background\n", stop_reason="stop",
        structured_error="finalizer failed: output is not JSON"))

    result = await Y.execute(_item({"channel": "ai-engineer", "video_id": "abc123"}))
    assert result["status"] == "failed"
    assert script.modes() == ["--fetch", "--fail"]


async def test_a_clean_stop_without_the_finalizer_keeps_the_old_rule(
        tmp_path, backlog, monkeypatch):
    """Switched off, nothing about the gate moves: a clean stop with text over
    an old note still reads as a turn that ran."""
    existing = _old_note(tmp_path)
    meta = _meta(tmp_path, existing=str(existing))
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("Kept the note as it was."))

    result = await Y.execute(_item({"channel": "ai-engineer", "video_id": "abc123",
                                    "structured_verdict": False}))
    assert result["status"] == "success"


async def test_a_kept_note_from_the_object_is_a_success(tmp_path, backlog, monkeypatch):
    existing = _old_note(tmp_path)
    meta = _meta(tmp_path, existing=str(existing))
    script = _Script({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn(
        "Left it.", structured=_obj("kept", note=str(existing))))

    result = await Y.execute(_item({"channel": "ai-engineer", "video_id": "abc123"}))
    assert result["status"] == "success" and "note kept" in result["summary"]
    assert result["meta"]["verdict_source"] == "structured"


async def test_the_kill_switch_is_read_at_enqueue_time(tmp_path, monkeypatch):
    queue = WorkQueue(tmp_path / "workers.db")

    async def script(channel, *args, timeout):
        return {"ok": True, "pending": [{"video_id": "v1", "title": "t"}]}
    monkeypatch.setattr(Y, "_script", script)
    await Y.enqueue_if_due(queue, {"channels": ["discover-ai"], "structured_verdict": False})
    items = queue.list_items(source=Y.NAME)
    assert items and items[0].payload["structured_verdict"] is False


# ---------------------------------------------------------------------------
# The protocol is the vault skill, not this file (#737)
# ---------------------------------------------------------------------------

SKILL_DIR = Path.home() / "obsidian" / "skills" / Y.SKILL

#: The per-bundle values the task block interpolates. These are the only
#: placeholders allowed anywhere in the digest prompt: the protocol itself is
#: loaded unformatted from the vault skill, so a token added on the vault side
#: would reach the model as a literal `{token}` and no `.format()` would ever
#: fill it in.
PLACEHOLDERS = {
    "channel_name", "channel_handle", "channel_key", "title", "video_id", "url",
    "published", "transcript_path", "transcript_words", "transcript_lines",
    "meta_path", "existing_note", "enrichment", "target_note", "note_stem",
    "existing_note_instruction", "measurements_path", "measurements_summary",
    "profile_path", "tracked", "eval_tag", "areas",
}


def test_the_digest_protocol_is_a_vault_skill_the_real_loader_accepts():
    """The skill exists, loads, and holds the rules that decide a run.

    `skill_load_defect` is the same check `automod_vault_land` runs over a
    touched `skills/**` path before it commits, so passing it here is the same
    fact the landing route asserts — front matter parses, `status` is not a
    quarantine, the file reads. The three rules below are the ones that were
    added to the inline prompt one incident at a time: write the note then read
    it back, verify the tail is not cut off, and the shared prose ban-list.
    """
    from agent_mcp.skills import _parse_frontmatter, skill_load_defect

    assert SKILL_DIR.is_dir(), f"skills/{Y.SKILL} is missing"
    assert skill_load_defect(SKILL_DIR) is None, f"skills/{Y.SKILL} does not load"

    text = (SKILL_DIR / "SKILL.md").read_text()
    front = _parse_frontmatter(text)[0]
    assert front.get("name") == Y.SKILL, f"front matter name is {front.get('name')!r}"
    assert front.get("type") == "skill", f"front matter type is {front.get('type')!r}"
    assert str(front.get("description") or "").strip(), "front matter needs a description"

    lowered = text.lower()
    assert "read the note back" in lowered, "write-then-read-back rule left the protocol"
    assert "verify the tail" in lowered, "tail verification rule left the protocol"
    assert "Prose Rules" in text, "the prose ban-list left the protocol"
    for phrase in ("In this video", "delve", "may potentially"):
        assert phrase in text, f"the ban-list must name `{phrase}` concretely"


def test_the_protocol_reaches_the_prompt_through_the_loader_at_build_time(tmp_path, monkeypatch):
    """`build_prompt` reads the skill by slug every time it renders.

    The old shape baked the protocol into a Python string literal, so no vault
    edit could ever change what a digest turn was told. A sentinel from a
    stubbed loader is what proves the read happens here and now: a leftover
    constant would satisfy every content assertion above and still be dead code.
    """
    seen: list[str] = []

    def fake_load(slug: str):
        seen.append(slug)
        return "PROTOCOL FROM THE VAULT SKILL"

    monkeypatch.setattr("app.autonomy._load_skill_content", fake_load)
    prompt = Y.build_prompt(_meta(tmp_path), [])

    assert seen == [Y.SKILL], f"expected one load of {Y.SKILL!r}, got {seen}"
    assert "PROTOCOL FROM THE VAULT SKILL" in prompt
    assert prompt.startswith(f'[SYSTEM: You are running the "{Y.NAME}" worker job')


def test_the_task_block_supplies_all_22_placeholders_and_renders_them(tmp_path):
    """Every per-bundle value is supplied, and none survives unrendered.

    `build_prompt` used to `.format()` the whole protocol, which is why 467
    runs a week depended on a vault edit never containing a stray brace. Now
    only the task block is formatted, so the brace surface is this file's and
    the failure mode is a `KeyError` here rather than a protocol the model
    cannot read.
    """
    meta = _meta(tmp_path)
    got = set(re.findall(r"\{(\w+)\}", Y.TASK_BLOCK))
    assert got == PLACEHOLDERS, (
        f"task block placeholders differ from the {len(PLACEHOLDERS)} the renderer "
        f"supplies: missing={sorted(PLACEHOLDERS - got)} extra={sorted(got - PLACEHOLDERS)}")

    prompt = Y.build_prompt(meta, [{"id": 500, "title": "Adopt WIKISKILL-style skill compilation"}])
    for name in sorted(PLACEHOLDERS):
        assert "{" + name + "}" not in prompt, f"{{{name}}} reached the prompt unrendered"
    assert "{" not in prompt and "}" not in prompt, (
        "a brace in the rendered prompt means the vault skill grew a placeholder "
        "shaped token; the skill body is not formatted, so nothing would fill it")
    assert meta["target_note"] in prompt and meta["transcript_path"] in prompt
    assert "#500 Adopt WIKISKILL" in prompt and str(Y.PROFILE_PATH) in prompt


def test_the_vault_skill_body_carries_no_placeholder(tmp_path):
    """The other half of the brace rule, checked on the vault side.

    The loader hands the skill text over unformatted, so `{anything}` here is
    never a format field — it is a token the model reads literally. Cheaper to
    fail this test than to fail 467 runs a week.
    """
    body = (SKILL_DIR / "SKILL.md").read_text()
    assert "{" not in body and "}" not in body, (
        f"skills/{Y.SKILL}/SKILL.md carries a brace; per-video values belong in "
        "the task block that workers/sources/youtube_digest.py renders")


#: The card-count spellings that state a capacity budget this file does not own.
#: Matched case-folded because the two surfaces wrote the claim with different
#: cases, and pinning one spelling leaves the other one edit away from returning.
#: Lowercase here on purpose, and quoted nowhere else in this file: the #4632
#: witness greps the tree for the stale line as it was written and must find it
#: in one archived fixture and nowhere else, so a docstring that spelled it out
#: in its own case would make this file the second hit. Deliberately phrase-shaped
#: rather than a bare card count — `scripts/run-sglang.sh` names two cards for a
#: tensor-parallel mode, and that claim is not stale.
STALE_CARD_COUNTS = ("two 24 gb", "two gpus")

#: The producer that publishes the bundle this skill digests. Its frame cap is
#: the other repo surface that carried the same stale bar (#4481 fixed the skill,
#: #4632 the comment) and the reason both nodes live in this one file: one bar,
#: two prose surfaces, both reached by a reader of the youtube pipeline.


def _actionable_tier(body: str) -> str:
    """The skill's `actionable` bullet — the only tier that states a compute bar.

    Sliced between the two tier names rather than grepped out of the whole body,
    so the assertion is aimed at the bar a digest run actually applies. Asserts
    rather than raising an index error: a rewrite that renames or drops a tier
    must fail with that named, not as a traceback from `str.index`.
    """
    start = body.find("`actionable`")
    assert start != -1, f"skills/{Y.SKILL}/SKILL.md has no `actionable` tier"
    end = body.find("`worth_a_look`", start + 1)
    assert end != -1, f"skills/{Y.SKILL}/SKILL.md has no `worth_a_look` tier"
    return body[start:end]


def test_the_actionable_tier_states_the_bar_without_a_card_count():
    """The filing bar names one card's size, never how many cards the box has.

    `build_prompt` loads this skill unformatted into every digest prompt, so a
    capacity line here is an instruction the model files against. #4481 rewrote
    the tier to a single free 24 GB card after the 2026-11-21 digest prompt
    carried a two-card bar instead — a box `eval/lloyd_profile.md`
    § Hardware and models does not describe. Nothing pinned the skill's wording:
    `tests/test_lloyd_profile_doc_claims.py` binds the profile path only, so the
    profile was corrected in #4309 while the stale half — the one that renders —
    stayed. That is the gap this node closes.

    An absence check alone is vacuous: deleting the tier would pass it. So the
    node also requires the tier to still name a 24 GB allocation and to hand
    every live figure to the profile's Hardware section.
    """
    tier = _actionable_tier((SKILL_DIR / "SKILL.md").read_text(encoding="utf-8"))
    lowered = tier.lower()
    for phrase in STALE_CARD_COUNTS:
        assert phrase not in lowered, (
            f"the actionable tier states {phrase!r} again — the card map belongs "
            f"to the profile, not the filing bar: {tier.strip()!r}")
    assert "24 gb" in lowered, (
        "the actionable tier no longer names a 24 GB allocation, so the absence "
        "check above would be passing on a deleted bar rather than a corrected one")
    assert "lloyd_profile.md" in tier and "hardware and models" in lowered, (
        "the actionable tier must defer the card map and every live occupancy "
        "figure to eval/lloyd_profile.md § Hardware and models")


@pytest.mark.parametrize("content", [None, "", "   \n"],
                         ids=["absent", "empty", "whitespace"])
async def test_a_missing_skill_fails_the_run_before_the_session(tmp_path, backlog, monkeypatch,
                                                                content):
    """Clause 5, at the seam: no protocol means no dispatch.

    The fallback that was here before made a missing skill invisible — the run
    quietly used a stale copy of the rules and every vault edit to the protocol
    stopped mattering, which is the same silence this item was filed for. A
    named failure is what turns "the skill went missing" into a run record
    instead of a week of digests nobody can explain.
    """
    dispatched: list[str] = []
    monkeypatch.setattr(Y, "_script", _Script({"ok": True, "meta": _meta(tmp_path)}))

    async def fake_session(prompt, **kwargs):
        dispatched.append(prompt)
        return {"text": "", "session_id": "s1", "stop_reason": "stop",
                "num_turns": 1, "errors": []}

    monkeypatch.setattr(Y, "run_prompt_in_session", fake_session)
    monkeypatch.setattr("app.autonomy._load_skill_content", lambda slug: content)

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))

    assert dispatched == [], "a protocol-less prompt was dispatched to a session"
    assert result["status"] == "failed"
    assert Y.SKILL in result["summary"], f"failure must name the skill: {result['summary']}"
    assert result["meta"].get("skill_missing") is True


# ---------------------------------------------------------------------------
# #1606 — a failure summary is one line
# ---------------------------------------------------------------------------
#
# youtube-digest is the source that pastes a fetched script's stderr into its
# summary verbatim. All 6 of its 500-character rows in `runs` are
# `status='failed'`, and all 6 carry 6 newlines — 7 physical lines in a column
# every reader renders as one record ("ai-engineer g0vqT_wZtXA: Could not fetch transcript:
# Primary: Traceback (most recent call last):\n  File "<string>", line 5, in
# <module>…"), split three each across two videos of the same channel. A
# word-boundary cut at the cap would not have touched those, which is why the
# source now collapses its own whitespace and leaves the length to
# `queue._insert_run`.


async def test_a_traceback_failure_is_recorded_as_one_line_naming_the_video(backlog,
                                                                             tmp_path,
                                                                             monkeypatch):
    """Clause 5 of #1606, through `execute` — not through the helper doing it.

    The fetch script reports the upstream exception as its stderr, verbatim and
    multi-line, and the site was `f"{channel} {video_id}: {why}"[:500]`: a slice
    that flattened nothing, so the traceback's own layout went into the row.
    """
    from workers.pool import normalize_result
    from workers.queue import SUMMARY_MAX_CHARS

    traceback_ = (
        'Could not fetch transcript: Primary: Traceback (most recent call last):\n'
        '  File "<string>", line 5, in <module>\n'
        '    print(get_transcript(sys.argv[1]))\n'
        '  File "/home/alansrobotlab/.venvs/ytdlp/lib/python3.12/site-packages/'
        'youtube_transcript_api/_api.py", line 72, in list\n'
        '    return self.list(language_codes=language_codes)\n'
        'TranscriptsDisabled: \n'
        'could not retrieve a transcript for the video\n'
        'please ask the author to fix this'
    )
    # Six newlines is what the stored rows hold — 7 physical lines at exactly 500
    # characters, the seventh cut off by the cap — and the raw stderr the script
    # returns is longer still, which is why the fixture carries this many.
    assert traceback_.count("\n") == 7, "the fixture must really be multi-line"

    script = _Script({"ok": False, "error": traceback_})
    monkeypatch.setattr(Y, "_script", script)

    item = _item({"channel": "ai-engineer", "video_id": "g0vqT_wZtXA"})
    result = await Y.execute(item)
    assert result["status"] == "failed", \
        f"a failed fetch must fail closed, got {result['status']}"

    # What the source hands the pool, and what the pool stores, both one line.
    assert "\n" not in result["summary"], f"multi-line left the source: {result['summary']!r}"
    stored = normalize_result(_item({"channel": "ai-engineer",
                                        "video_id": "g0vqT_wZtXA"}),
                          result)["summary"]
    assert "\n" not in stored
    assert len(stored) <= SUMMARY_MAX_CHARS
    assert "ai-engineer" in stored and "g0vqT_wZtXA" in stored, \
        "a one-line summary that does not say which video is a worse record: " + stored
    assert "Could not fetch transcript" in stored and "TranscriptsDisabled" in stored, \
        "flattening the layout must keep the reason: " + stored
    assert "  " not in stored, f"traceback indentation survived: {stored!r}"


async def test_a_missing_skill_protocol_failure_is_one_line_too(backlog, tmp_path,
                                                                monkeypatch):
    """The second failure site, reached through the transcript-fetch branch.

    `SkillProtocolMissing` is raised with a message the code itself writes over
    several lines, so this is not an upstream string the source could not predict:
    the site was `f"{channel} {video_id}: {exc}"[:500]` and stored the newlines.
    """
    from workers.pool import normalize_result

    meta = _meta(tmp_path)
    script = _Script({"ok": True, "meta": meta, "transcript": "word " * 900,
                      "subs_lang": "en", "subs_kind": "asr", "duration": "12:34",
                      "title": "What is LLM"})
    monkeypatch.setattr(Y, "_script", script)

    def explode(meta_arg, tracked, **kw):
        raise Y.SkillProtocolMissing(
            "youtube-digest: the worker protocol is missing\n"
            "  the skill is at ~/obsidian/skills/youtube-digest/SKILL.md\n"
            "  and it is empty"
        )

    monkeypatch.setattr(Y, "build_prompt", explode)

    result = await Y.execute(_item({"channel": "ai-engineer", "video_id": "abc123"}))
    assert result["status"] == "failed"
    assert result["meta"].get("skill_missing") is True

    stored = normalize_result(_item({"channel": "ai-engineer", "video_id": "abc123"}),
                              result)["summary"]
    assert "\n" not in stored, f"a source-written newline reached the row: {stored!r}"
    assert "ai-engineer" in stored and "abc123" in stored
    assert "protocol is missing" in stored
    assert "  " not in stored


# ---------------------------------------------------------------------------
# Papers: a second kind of row, read in its own session
# ---------------------------------------------------------------------------
#
# Until 2026-10-09 a cited paper got, at best, an abstract stub, and in fact
# got nothing: the script looked for arXiv ids in the transcript, and across
# 517 bundles there were none. Two things are pinned here. The video turn
# names its papers in the RESULT block (most of Discover AI's descriptions
# give a title and no id, so no regex can), and the source hands them to the
# script after `--complete`. And a `kind="paper"` row runs the same
# fetch → session → disk-decides → report path as a video, files nothing, and
# is a success only when the placeholder has become a full note.

PAPER_SKILL_TEXT = "# Paper Digest\n\nRead the paper, replace the placeholder, end with the RESULT block.\n"
PAPER_HEADER = (
    "---\ntype: notes\narxiv_id: '2609.04148'\ndigest: full\n"
    'title: "Terminal-Universe: Turning {Agent} Trajectories into Environments"\n'
    "tags:\n- paper\n---\n\n# Terminal-Universe — paper note (arXiv 2609.04148)\n")


@pytest.fixture
def paper_skill(monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr("app.autonomy._load_skill_content",
                        lambda slug: asked.append(slug) or PAPER_SKILL_TEXT)
    monkeypatch.setattr(Y, "_vault_dirty_paths", lambda: set())
    return asked


def _paper_meta(tmp_path: Path) -> dict:
    bdir = tmp_path / "papers" / "bundles" / "2609.04148"
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "paper.txt").write_text("a line of the paper\n" * 900)
    note = tmp_path / "vault" / "papers" / "2609.04148-terminal-universe.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(PAPER_HEADER.replace("digest: full", "digest: abstract")
                    + "\n## Abstract\n\n" + "abstract " * 300 + "\n\n## Discussed in\n\n- [[20260920-qwen-learns]]\n")
    return {
        "arxiv_id": "2609.04148", "url": "https://arxiv.org/abs/2609.04148",
        "title": "Terminal-Universe: Turning {Agent} Trajectories into Environments",
        "authors": ["Jie Wu", "Zhenru Zhang"], "published": "2026-09-03",
        "bundle_dir": str(bdir), "meta_path": str(bdir / "meta.json"),
        "text_path": str(bdir / "paper.txt"), "text_source": "html", "text_words": 4500,
        "text_lines": 900, "text_truncated": False, "target_note": str(note),
        "note_header": PAPER_HEADER,
        "discussed": ["- [[20260920-qwen-learns]] — Discover AI, 20260920"],
    }


class _PaperScript(_Script):
    def __init__(self, fetch: dict | None = None, *, papers=None, registered=None, **kw):
        super().__init__(fetch or {}, **kw)
        self.paper_fetch = fetch
        self.papers = papers or []
        self.registered = registered

    async def __call__(self, channel, *args, timeout):
        mode = args[0].split("=", 1)[0]
        if mode == "--paper-fetch":
            self.calls.append((channel, *args))
            return self.paper_fetch
        if mode == "--papers-pending":
            self.calls.append((channel, *args))
            return {"ok": True, "pending": self.papers}
        if mode == "--paper-register" and self.registered is not None:
            self.calls.append((channel, *args))
            return self.registered
        return await super().__call__(channel, *args, timeout=timeout)


def _paper_item(arxiv_id: str = "2609.04148") -> QueueItem:
    return QueueItem(id=7, source=Y.NAME, kind=Y.PAPER_KIND, priority=45,
                     payload={"arxiv_id": arxiv_id, "title": "Terminal-Universe", "max_turns": 30},
                     dedup_key=None, state="running", attempts=1, enqueued_at="",
                     claimed_at=None, claimed_by=None, completed_at=None, error=None)


def _paper_turn(text: str, *, note: Path | None = None, body: str | None = None, **kw):
    """A turn that, like the real one, replaces the placeholder with Write."""
    inner = _turn(text, **kw)

    async def run(prompt, **kwargs):
        if note is not None:
            note.write_text(body if body is not None else
                            PAPER_HEADER + "\n## Summary\n\n" + "finding " * 500
                            + "\n\n## Discussed in\n\n- [[20260920-qwen-learns]] — Discover AI, 20260920\n")
        out = await inner(prompt, **kwargs)
        run.prompt, run.kwargs = inner.prompt, inner.kwargs
        return out
    run.prompt, run.kwargs = "", {}
    return run


def test_the_block_names_papers_by_id_or_title_and_the_object_does_too():
    block = BLOCK.format(note="/n.md") + (
        "PAPERS: arXiv:2609.04148 | Is Your Model Thinking, or Just Stagnating? PUMA: Diagnosing\n"
        "Reasoning Pathology | `2607.21612` | four | five\n")
    parsed = Y.parse_result(block)
    assert parsed["papers"] == [
        "arXiv:2609.04148",
        "Is Your Model Thinking, or Just Stagnating? PUMA: Diagnosing Reasoning Pathology",
        "2607.21612", "four"], "a comma belongs to a title; at most MAX_PAPERS"
    assert parsed["filed"] == 523, "the fields above it are untouched"
    assert Y.parse_result(BLOCK.format(note="/n.md") + "PAPERS: none\n")["papers"] == []
    assert Y.parse_result(BLOCK.format(note="/n.md"))["papers"] == [], "a block from before the field"

    structured = {"result": "written", "note": "/n.md", "relevance": 50, "verdict": "background",
                  "areas": [], "source_kind": "paper", "approach": "read", "idea": "none",
                  "duplicate_of": "none", "filed": "none", "papers": "2609.04148 | A Title Of Some Words"}
    assert Y.parse_verdict("", structured)["papers"] == ["2609.04148", "A Title Of Some Words"]
    assert Y.RESULT_SCHEMA["properties"]["papers"]["maxLength"] == Y.DIGEST_PAPERS_MAX == 600
    assert "PAPERS:" in Y.TASK_BLOCK


async def test_the_papers_a_turn_names_are_registered_after_the_video_completes(
        tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])
    script = _PaperScript(registered={"ok": True, "registered": [{"arxiv_id": "2609.04148"}],
                                      "unresolved": ["A Title Nobody Wrote"]})
    script.fetch = {"ok": True, "meta": meta}
    text = BLOCK.format(note=note) + "PAPERS: 2609.04148 | A Title Nobody Wrote\n"
    _filed(backlog, 523)
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn(text, writes=note))

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))

    assert result["status"] == "success", result
    # After --complete: the registry links each paper to the note that call records.
    assert script.modes() == ["--fetch", "--complete", "--eval-report", "--paper-register"]
    assert script.opt(3, "--paper-register") == "abc123", "attached, like every id this source passes"
    assert json.loads(script.opt(3, "--paper-refs")) == ["2609.04148", "A Title Nobody Wrote"]
    assert result["meta"]["papers_registered"] == ["2609.04148"]
    assert result["meta"]["papers_unresolved"] == ["A Title Nobody Wrote"]
    assert "1 paper(s) registered" in result["summary"]


async def test_a_registry_failure_does_not_cost_the_video_its_run(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])

    class Broken(_Script):
        async def __call__(self, channel, *args, timeout):
            if args[0].startswith("--paper-register"):
                self.calls.append((channel, *args))
                raise Y.ScriptError("--paper-register rc=1: arXiv unreachable")
            return await super().__call__(channel, *args, timeout=timeout)

    script = Broken({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session",
                        _turn(BLOCK.format(note=note) + "PAPERS: 2609.04148\n", writes=note))
    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))
    assert result["status"] == "success" and "arXiv unreachable" in result["meta"]["papers_register_error"]


async def test_the_papers_switch_turns_off_both_halves(tmp_path, backlog, monkeypatch):
    meta = _meta(tmp_path)
    note = Path(meta["target_note"])
    off = {"papers": {"enabled": False}, "batch": 3, "channels": ["discover-ai"]}
    monkeypatch.setattr("workers.sources.get_sources_config", lambda: {Y.NAME: off})
    script = _PaperScript(papers=[{"arxiv_id": "2609.04148", "title": "T"}],
                          pending={"discover-ai": [{"video_id": "v1", "title": "V"}]})
    script.fetch = {"ok": True, "meta": meta}
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session",
                        _turn(BLOCK.format(note=note) + "PAPERS: 2609.04148\n", writes=note))
    await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))
    queue = WorkQueue(tmp_path / "workers.db")
    await Y.enqueue_if_due(queue, off)
    assert "--paper-register" not in script.modes() and "--papers-pending" not in script.modes()
    assert [i.kind for i in queue.list_items(source=Y.NAME)] == ["video"]


async def test_one_pending_paper_is_queued_ahead_of_the_videos(tmp_path, monkeypatch):
    queue = WorkQueue(tmp_path / "workers.db")
    script = _PaperScript(
        papers=[{"arxiv_id": "2609.04148", "title": "Terminal-Universe"},
                {"arxiv_id": "2607.21612", "title": "Second"}, {"title": "a row with no id"}],
        pending={"discover-ai": [{"video_id": f"v{i}", "title": f"V {i}"} for i in range(9)]})
    monkeypatch.setattr(Y, "_script", script)
    cfg = {"batch": 3, "channels": ["discover-ai"], "max_turns": 40, "priority": 45}

    await Y.enqueue_if_due(queue, cfg)
    items = queue.list_items(source=Y.NAME)
    papers = [i for i in items if i.kind == Y.PAPER_KIND]
    # One, not two: the channels always have a video pending, so a paper has to
    # go first to run at all — and one at a time, or a backfill of twenty
    # papers holds every slot the videos had.
    assert [p.payload["arxiv_id"] for p in papers] == ["2609.04148"]
    assert papers[0].dedup_key == "youtube-digest:paper:2609.04148" and papers[0].priority == 45
    assert sorted(i.payload["video_id"] for i in items if i.kind == "video") == ["v0", "v1"], "batch holds"

    # Still queued on the next tick: the same paper is offered and coalesces.
    await Y.enqueue_if_due(queue, {**cfg, "batch": 9})
    again = [i for i in queue.list_items(source=Y.NAME) if i.kind == Y.PAPER_KIND]
    assert [p.payload["arxiv_id"] for p in again] == ["2609.04148"]


async def test_a_paper_row_becomes_a_full_note(tmp_path, paper_skill, monkeypatch):
    meta = _paper_meta(tmp_path)
    note = Path(meta["target_note"])
    assert not Y._paper_note_is_real(note, "2609.04148"), "the placeholder is not the note"
    script = _PaperScript({"ok": True, "meta": meta})
    turn = _paper_turn(f"Read it.\n\nRESULT: written\nNOTE: {note}\n", note=note)
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", turn)

    result = await Y.execute(_paper_item())

    assert result["status"] == "success", result
    assert result["artifact_path"] == str(note) and result["summary"].startswith("Paper 2609.04148:")
    assert script.modes() == ["--paper-fetch", "--paper-complete"]
    assert script.opt(0, "--paper-fetch") == "2609.04148" and script.opt(1, "--paper-complete") == "2609.04148"
    assert result["meta"]["kind"] == "paper" and result["meta"]["session_id"]
    assert paper_skill == [Y.PAPER_SKILL] == ["paper-digest"]
    # The prompt: the vault skill, then every path and the header, verbatim —
    # a brace in a title is data, not a field.
    assert turn.prompt.startswith('[SYSTEM: You are running the "youtube-digest" worker job.')
    assert PAPER_SKILL_TEXT in turn.prompt and PAPER_HEADER in turn.prompt
    for needed in (meta["text_path"], meta["target_note"], meta["discussed"][0], str(Y.PROFILE_PATH),
                   "4500 words, 900 lines, from arXiv's HTML rendering", "RESULT: <written|failed>"):
        assert needed in turn.prompt, needed
    assert "size cap" not in turn.prompt
    # One note, nothing filed: the video's turn already judged the idea.
    assert set(Y.DISALLOWED) | {"backlog_write_task", "fact_add"} <= set(turn.kwargs["extra_disallowed"])
    assert turn.kwargs["max_turns"] == 30 and turn.kwargs["source"] == Y.NAME
    assert turn.kwargs["title"].startswith("Paper: Terminal-Universe")
    assert "final_schema" not in turn.kwargs


def test_every_paper_placeholder_is_supplied_and_a_cut_text_is_announced(tmp_path):
    meta = {**_paper_meta(tmp_path), "text_truncated": True, "text_source": "pdf"}
    fields = set(re.findall(r"\{(\w+)\}", Y.PAPER_TASK_BLOCK))
    prompt = Y.build_paper_prompt(meta, skill_text=PAPER_SKILL_TEXT)
    for name in sorted(fields):
        assert "{" + name + "}" not in prompt, f"{{{name}}} reached the prompt unrendered"
    assert "from arXiv's PDF" in prompt and "cut at its size cap" in prompt


@pytest.mark.parametrize("body, why", [
    (None, "the placeholder was left as it was"),
    (PAPER_HEADER + "\n## Summary\n\n" + "finding " * 500, "the write died before the last section"),
    (PAPER_HEADER.replace("2609.04148", "2601.00001") + "\n" + "x " * 2000 + "\n## Discussed in\n\n- a\n",
     "another paper's note"),
    (PAPER_HEADER + "\n## Summary\n\nShort.\n\n## Discussed in\n\n- a\n", "a header and nothing read"),
], ids=["untouched", "truncated", "wrong-paper", "too-short"])
async def test_a_paper_turn_without_a_full_note_is_a_counted_failure(tmp_path, paper_skill,
                                                                    monkeypatch, body, why):
    meta = _paper_meta(tmp_path)
    note = Path(meta["target_note"])
    script = _PaperScript({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session",
                        _paper_turn(f"RESULT: written\nNOTE: {note}\n",
                                    note=note if body is not None else None, body=body))
    result = await Y.execute(_paper_item())
    assert result["status"] == "failed", why
    assert script.modes() == ["--paper-fetch", "--paper-fail"], why
    assert "without a full note" in script.opt(1, "--reason")


async def test_a_paper_is_not_charged_for_a_drain_an_outage_or_a_missing_skill(
        tmp_path, paper_skill, monkeypatch):
    meta = _paper_meta(tmp_path)

    script = _PaperScript({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("", raises=DrainActive("landing")))
    assert (await Y.execute(_paper_item()))["status"] == "skipped"
    assert script.modes() == ["--paper-fetch"]

    script = _PaperScript({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("", stop_reason=None))
    result = await Y.execute(_paper_item())
    assert result["defer_seconds"] == Y.INFRA_DEFER_SECONDS and result["meta"]["infra"]
    assert script.modes() == ["--paper-fetch"], "an outage must not burn the paper's attempts"

    script = _PaperScript({"ok": True, "meta": meta})
    ran: list[str] = []

    async def never(prompt, **kwargs):
        ran.append(prompt)

    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", never)
    monkeypatch.setattr("app.autonomy._load_skill_content", lambda slug: "")
    result = await Y.execute(_paper_item())
    assert result["status"] == "failed" and result["meta"]["skill_missing"] and ran == []
    assert "skills/paper-digest/SKILL.md" in result["summary"]
    assert script.modes() == ["--paper-fetch"]

    # A timeout and a text that cannot be fetched are the paper's own.
    script = _PaperScript({"ok": True, "meta": meta})
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr("app.autonomy._load_skill_content", lambda slug: PAPER_SKILL_TEXT)
    monkeypatch.setattr(Y, "run_prompt_in_session", _turn("", raises=TurnTimeout("1800s")))
    assert (await Y.execute(_paper_item()))["meta"]["turn_timeout"]
    assert script.modes() == ["--paper-fetch", "--paper-fail"]

    script = _PaperScript({"ok": False, "error": "Could not fetch paper text: html: 404", "failure_count": 2})
    monkeypatch.setattr(Y, "_script", script)
    result = await Y.execute(_paper_item())
    assert result["status"] == "failed" and result["meta"]["failure_count"] == 2
    assert script.modes() == ["--paper-fetch"], "the script already counted the attempt"


# ══════════════════════════════════════════════════════════════════════════════
# #2932 — the digest split into a reader stage and a writer stage, REVERTED out of
# the live video path by #3201 on 2026-10-23.
#
# The nodes below the pilot's own are unit tests of machinery NO run reaches: the
# split's deny sets, its artifact validator, its writer prompt and its footer. They
# stay green because the split is a proposal with a bar on it
# (`Y.HANDOFF_REATTEMPT_BAR`: >=0.95 handoff adherence over >=20 runs, against the
# 0.31 the pilot measured), not because the live path uses them. The three nodes
# named `#3201` pin what the video path does instead.
#
# Before this item ONE digest turn held the third-party transcript and the durable
# writers: its compiled envelope reached `http_fetch` and `http_search` beside
# `Write`, `vault_write`, `backlog_write_task`, `fact_add`, `fact_relate` and
# `fact_invalidate` (n=23, the triage census of 2026-10-17), so an instruction
# inside a transcript could name both the verb and the target of a durable write.
# #2269's own residual-risk paragraph named exactly this, and its roster node could
# not see it because `Write` and `vault_write` are tier-1.
#
# What is bought is bounded, and the nodes below say it: stage B lands text stage A
# drafted while under injection influence. What changes is that THE WRITE TARGET AND
# VERB ARE CHOSEN BY A CONTEXT THAT NEVER SAW THE PAYLOAD. Injection resistance per
# se is unchanged — `run_injection_canary` (#590) and the outbound content gate
# (#1136) keep that job.
#
# The refusals go through the REAL `_pre_dispatch` with the stage's real turn
# options. No spy, no wrapper: #1136's review rung is the standing lesson that a
# fake's verdict is not a boundary's verdict.
# ══════════════════════════════════════════════════════════════════════════════

import asyncio  # noqa: E402

from app.harness.loop import _pre_dispatch  # noqa: E402
from app.harness.tool_search import LoadedToolSet  # noqa: E402


def _dispatch(opts, name: str, args: dict | None = None):
    """The real pre-dispatch gate on one stage's options, with nothing replaced.

    `None` means the call would have reached the MCP layer — that is what "still
    dispatches" means — and a `NormalizedEvent` means it was refused before the
    pool ever saw it. Same construction as the proven helper in
    `tests/test_worker_capability_allowlist.py:158`.
    """
    return asyncio.run(_pre_dispatch(
        tc={"id": "call_1", "function": {"name": name},
            "_args_dict": args or {"file_path": "/tmp/x.md",
                                   "url": "https://example.invalid",
                                   "content": "x" * 40}},
        options=opts, session_id="s",
        loaded_set=LoadedToolSet(enabled=False, catalog=[], loaded=set())))


#: The note stage A is asked to hand over: real front matter, the bundle's video
#: id, `## Open Questions` last inside the document, and long enough to clear
#: `_MIN_NOTE_BYTES` (400) on its own.
NOTE_DOC = ("---\nsegment: knowledge\nvideo_id: abc123\ntitle: Second Harness\n"
            "source: youtube\n---\n\n# Second Harness\n\n## Summary\n\n"
            + "a digested sentence. " * 60 +
            "\n\n## Open Questions\n\n- Does the second harness need its own budget?\n")


def _reader_text(extra: str = "") -> str:
    """A reader-stage reply: the RESULT block, then the fenced note document."""
    return ("Done.\n\nRESULT: written\nNOTE: (handed over, not written)\n"
            "RELEVANCE: 74\nVERDICT: actionable\nAREAS: harness, agent-architecture\n"
            "SOURCE_KIND: concept\nAPPROACH: recreate\nIDEA: split the read from the write\n"
            "DUPLICATE_OF: none\nFILED: none\n\n"
            "## NOTE_DOCUMENT\n\n```markdown\n" + NOTE_DOC + "```\n" + extra)


def test_the_reader_stage_refuses_every_durable_writer_and_keeps_its_egress():
    """Clause 2: the turn holding the transcript cannot write durably, and can still read.

    Each refusal is a refusal — a `tool_result` naming the tool, not a silent `None`
    — and `http_fetch` dispatching on those SAME options is the control that proves
    this is a real envelope rather than an empty one. The asymmetry is the item: the
    context holding attacker-controlled text is not the context holding the vault.
    """
    opts = Y.reader_run_options()

    for name in ("Write", "vault_write", "backlog_write_task", "fact_add"):
        refused = _dispatch(opts, name)
        assert refused is not None, f"{name} would have dispatched on the reader stage"
        assert name in str(getattr(refused, "data", refused)), str(refused)[:300]
    assert _dispatch(opts, "http_fetch") is None, (
        "the reader stage must still reach the web, or the digest reads nothing")
    # One outcome, not two. `X in str(result) or result is None` is true whatever the
    # gate answers, so it could only ever have failed on a refusal naming something
    # other than `Read` (the review rung's advisory on the previous round). `Read`
    # reaching the pool is the claim: stage A's job is reading the bundle off disk.
    assert _dispatch(opts, "Read") is None, (
        "the reader stage cannot read its own bundle")


def test_the_writer_stage_refuses_every_egress_verb_and_keeps_its_write():
    """Clause 3: the turn holding the note write cannot reach out.

    `Write` dispatching is the control. `http_fetch` beside `Write` in one envelope
    is the combination the item exists to remove, so this node and the one above are
    the two halves of the same property: neither stage may hold both.
    """
    opts = Y.writer_run_options()

    for name in ("http_fetch", "http_search"):
        refused = _dispatch(opts, name)
        assert refused is not None, f"{name} would have dispatched on the writer stage"
        assert name in str(getattr(refused, "data", refused)), str(refused)[:300]
    assert _dispatch(opts, "Write") is None, (
        "the writer stage is the one that lands the note")


def test_read_handoff_refuses_the_three_ways_a_producer_can_lie(tmp_path, monkeypatch):
    """Clause 4, the validator: absent, unparseable, and out-of-schema each refuse by name.

    These are the three shapes a handoff fails in — the writer wrote nothing, wrote
    something unparseable, or wrote JSON that is not the declared payload — and each
    gets its own token, because "the handoff failed" without a reason is how a
    fail-closed seam becomes an unsupportable incident three weeks later. The
    out-of-schema case is a body under `_MIN_NOTE_BYTES` (400): the source's own
    on-disk floor, so a stub cannot pass this gate and then fail the census.
    """
    target = tmp_path / "stage-a"
    monkeypatch.setattr(Y, "handoff_dir", lambda vid: target / str(vid))
    payload = {"video_id": "abc123", "title": "T", "url": "u", "channel_key": "c",
               "published": "20261017", "target_note": str(tmp_path / "n.md"),
               "note_document": NOTE_DOC, "verdict": "actionable", "relevance": 74,
               "open_questions_path": str(tmp_path / "oq.md")}
    path, refusal = Y.write_handoff("abc123", payload)
    assert refusal == "" and path.is_file(), refusal

    good, refusal = Y.read_handoff("abc123")
    assert refusal == "" and good["note_document"] == NOTE_DOC

    path.unlink()
    assert Y.read_handoff("abc123")[1].startswith("handoff_absent")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json at all", encoding="utf-8")
    assert Y.read_handoff("abc123")[1].startswith("handoff_unparseable")

    import json as _json
    for mutation, token in (({"note_document": "---\nvideo_id: abc123\n---\ntoo short"},
                             "handoff_note_too_short"),
                            ({"note_document": "no front matter at all"},
                             "handoff_no_front_matter"),
                            ({"video_id": "other-video"}, "handoff_video_id_mismatch"),
                            ({"relevance": "74"}, "handoff_bad_type"),
                            ({"note_document": ""}, "handoff_missing_field")):
        bad = dict(payload)
        bad.update(mutation)
        _, why = Y.write_handoff("abc123", bad)
        assert why.startswith(token), f"{mutation}: got {why!r}, wanted {token}"
        path.write_text(_json.dumps({"payload": bad}), encoding="utf-8")
        assert Y.read_handoff("abc123")[1].startswith(token), (
            f"the writer would accept {mutation} on re-read")


def _assert_writer_prompt_bytes(prompt: str, meta: dict, path) -> None:
    """What a writer-stage prompt's BYTES must and must not contain.

    One function, two callers: this file's direct node (the builder) and the pilot
    node, which runs it on the string `execute` actually handed the session runner.
    The review rung's advisory on the previous round was that the guarantee was
    asserted on a prompt assembled by hand rather than on the dispatched one, and a
    split whose prompt is only checked at the builder can be undone anywhere between
    the builder and the pool. The content claim itself is unchanged.
    """
    assert Y.HANDOFF_MARK in prompt, "the writer prompt must identify the stage"
    assert str(path) in prompt and "stage-a.json" in prompt, prompt[:300]
    assert meta["target_note"] in prompt and "abc123" in prompt
    for field in ("verdict", "relevance", "open_questions_path", "target_note"):
        assert field in prompt, f"declared payload field {field} missing"
    assert meta["transcript_path"] not in prompt, "the writer prompt names the transcript"
    assert meta["meta_path"] not in prompt and meta["bundle_dir"] not in prompt
    assert BUNDLE_PROBE not in prompt, (
        "text from inside the bundle's own files reached the writer prompt — the probe "
        "sits in transcript.txt, meta.json and measurements.json for this reason")
    assert "a digested sentence" not in prompt, (
        "stage A's note document was inlined into stage B's prompt; the writer takes it "
        "from the artifact, and an artifact that is also pasted into the prompt is a "
        "prompt with a file beside it")
    assert "RESULT:" not in prompt, (
        "the digest protocol is stage A's; a writer told to emit a RESULT block is a "
        "writer being handed the old turn's job")


def test_the_writer_prompt_names_the_artifact_and_never_the_bundle_text(tmp_path):
    """Clause 4, the builder half: stage B is handed a named artifact and the declared
    fields, not the content.

    The sibling pilot node applies the same assertions to the dispatched bytes; this
    one exists so a failure names the builder rather than the run.
    """
    meta = _meta(tmp_path)
    from pathlib import Path as _P
    payload = Y._stage_b_payload(meta, _P(meta["target_note"]), NOTE_DOC, "actionable", 74)
    path, why = Y.write_handoff("abc123", payload)
    assert why == ""

    _assert_writer_prompt_bytes(Y._stage_b_prompt(payload, path), meta, path)


@pytest.mark.asyncio
async def test_a_written_claim_with_no_note_is_the_ondisk_check_and_never_a_handoff_refusal(
        tmp_path, backlog, monkeypatch):
    """#3201 clause 1: the turn claims it wrote and put nothing on disk.

    This is the exact input that produced the pilot's 79 refusals — a turn whose reply
    ends on the RESULT block, so no `## NOTE_DOCUMENT` fence exists, so
    `_handoff_refusal` said `handoff_missing_field:note_document` and a video that was
    one format miss away from a note became a poisoned queue row (21 of them in the 24 h
    before 2026-10-23T17:35Z). After the revert the same turn takes the pre-split route:
    the on-disk check decides, the script is told `--fail`, and the run's `meta_json`
    carries NO handoff key at all — the failure is the one the source has always
    reported (`without a note`), not one the pilot invented.

    The assertion that makes this non-vacuous is `"handoff" not in json.dumps(meta)`:
    `handoff_refusal` set to `""` would pass a `not result["meta"].get(...)` check and
    would still be the key owed clause 1 counts.
    """
    meta = _meta(tmp_path)
    script = _Script({"ok": True, "meta": meta})
    seen: list[str] = []

    async def runner(prompt, **kwargs):
        seen.append(prompt)
        return {"text": "Done.\n\nRESULT: written\nNOTE: /tmp/nowhere.md\nRELEVANCE: 70\n"
                        "VERDICT: actionable\nAREAS: harness\nSOURCE_KIND: concept\n"
                        "APPROACH: recreate\nIDEA: none\nDUPLICATE_OF: none\nFILED: none\n",
                "session_id": "s_a", "stop_reason": "stop", "num_turns": 7,
                "errors": [], "structured": None, "structured_error": ""}

    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", runner)
    monkeypatch.setattr(Y, "handoff_dir",
                        lambda vid: tmp_path / "handoff" / str(vid))

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))

    assert result["status"] == "failed", result
    assert len(seen) == 1, "a second turn was dispatched to land what the first one wrote"
    assert "handoff" not in json.dumps(result["meta"], default=str).lower(), result["meta"]
    assert "without a note" in result["summary"], result["summary"]
    assert script.modes() == ["--fetch", "--fail"], script.modes()
    assert not Path(meta["target_note"]).exists(), "a note was created from no document"


@pytest.mark.asyncio
async def test_the_video_path_dispatches_one_turn_that_writes_its_own_note(tmp_path, backlog,
                                                                          monkeypatch):
    """#3201 clauses 1 + 2: ONE session, on the published single-turn envelope.

    This is the node the pilot replaced. `execute()` dispatches a video item exactly
    once, the deny it passes is the label whose set is the module's own `DISALLOWED`,
    and the note on disk is that one turn's own write — checked by the source's OWN
    `_note_is_real` (`---` front matter, `_MIN_NOTE_BYTES` (400) bytes, a `video_id:`
    line matching the bundle), not by a re-implementation of it.

    The envelope claim is measured on the DISPATCHED bytes and on the real
    `_pre_dispatch` gate over the module's own compiled options, never on a list copied
    into this file: the pilot's co-presence came back as the price of the revert, so
    `Write` and `vault_write` must be reachable here while `Bash`, `Edit` and `Task`
    stay refused — a revert that quietly lost the note write would be a job that digests
    nothing, and a revert that quietly lost the deny would be the same hole wider.
    """
    meta = _meta(tmp_path)
    target = Path(meta["target_note"])
    script = _Script({"ok": True, "meta": meta})
    prompts: list[str] = []
    turn_kwargs: dict = {}

    async def runner(prompt, **kwargs):
        prompts.append(prompt)
        turn_kwargs.update(kwargs)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(NOTE_DOC, encoding="utf-8")
        return {"text": "Done.\n\nRESULT: written\n" + f"NOTE: {target}\n"
                        "RELEVANCE: 74\nVERDICT: actionable\nAREAS: harness\n"
                        "SOURCE_KIND: concept\nAPPROACH: recreate\nIDEA: none\n"
                        "DUPLICATE_OF: none\nFILED: none\n",
                "session_id": "s_v", "stop_reason": "stop", "num_turns": 9,
                "errors": [], "structured": None, "structured_error": ""}

    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", runner)
    monkeypatch.setattr(Y, "handoff_dir",
                        lambda vid: tmp_path / "handoff" / str(vid))

    result = await Y.execute(_item({"channel": "discover-ai", "video_id": "abc123"}))

    # ── one session, and it wrote the deliverable ───────────────────────────────
    assert result["status"] == "success", result
    assert len(prompts) == 1, f"the video path ran {len(prompts)} sessions, not one"
    assert Y._note_is_real(target, "abc123"), target.read_text(encoding="utf-8")[:200]
    assert len(target.read_bytes()) >= Y._MIN_NOTE_BYTES
    assert "handoff" not in json.dumps(result["meta"], default=str).lower(), result["meta"]
    assert "note landed by the writer stage" not in result["summary"], result["summary"]

    # ── the #3905 bracketing rule survives the trip into the session ─────────────
    # `build_prompt` is only worth having if what `execute()` hands the digest turn
    # carries the same rule: this is the dispatched prompt, the bytes the session
    # reads, so the note the session copies its Related Resources list from is the
    # one where `acme-harness` is a link and `ghost-widget` is a name.
    assert "[[acme-harness]]" in prompts[0], "the on-disk note reached the turn unlinked"
    assert "[[ghost-widget]]" not in prompts[0], "an orphan link was dispatched"
    assert "ghost-widget" in prompts[0], "the name itself was dropped, not unbracketed"

    # ── the seam: the deny the turn CARRIED is the deny the census measures ──────
    # Every fake in this file takes `**kwargs`, so a kwarg the real runner does not
    # accept dispatches green here and raises `TypeError` on the first production
    # digest — the failure `becda25d` shipped and stage B's node used to pin.
    import inspect as _inspect

    from workers.sources._common import run_prompt_in_session as _runner
    params = set(_inspect.signature(_runner).parameters)
    assert set(turn_kwargs) <= params, (
        f"the video turn passes kwargs the runner does not accept: "
        f"{sorted(set(turn_kwargs) - params)}")
    assert "extra_disallowed" in turn_kwargs, (
        "no deny was dispatched at all, which is how a source ends up with the whole pool")
    assert sorted(turn_kwargs["extra_disallowed"]) == sorted(
        Y.TURN_ENVELOPES["video-single-turn"]), (
        "the dispatched deny and the published envelope came apart, so the census row "
        "describes an envelope no turn uses")
    assert sorted(set(Y.DISALLOWED)) == sorted(turn_kwargs["extra_disallowed"]), (
        "the single-turn envelope is no longer the digest's own deny — the revert was "
        "supposed to restore this source's pre-split set, not invent a narrower one")

    # ── and the envelope those kwargs compile is the one the census measures ─────
    # The gate itself — `Write`/`vault_write` reachable, `Bash`/`Edit`/`Task` refused —
    # is `test_the_reverted_video_envelope_keeps_the_note_write_and_loses_the_same_verbs_as_always`
    # in `tests/test_worker_capability_allowlist.py`, which puts these same compiled
    # options through the real `_pre_dispatch`. Not here: this node is async, and
    # `_dispatch` opens its own loop with `asyncio.run`, so the call would raise before
    # it refused anything (`test_the_paper_turn_keeps_its_note_write_...` is sync for the
    # same reason). What CAN be checked in-loop is that the kwargs this turn carries
    # compile to those options, which is the line above.
    opts = Y.video_run_options()
    # Subset, not equality: the compiled options also carry the config deny and the
    # hard bans `_worker_run_options` merges in, so the envelope is the floor of what
    # the turn may not touch, never the whole of it.
    assert set(turn_kwargs["extra_disallowed"]) <= {
        str(n) for n in opts.disallowed_tools}, (
        "`execute()` dispatches a deny the module's own options builder does not "
        "compile, so the gate is being measured on an envelope no run carries")
    assert opts.max_turns == turn_kwargs["max_turns"] == 40, (
        f"the turn ran {turn_kwargs['max_turns']} iterations under options that say "
        f"{opts.max_turns}: the deadline the budget anchor warns about and the one the "
        "pool enforces have come apart")
    assert opts.priority == turn_kwargs["priority"] == 1, (
        f"a digest turn would run at priority {turn_kwargs['priority']} while the "
        "compiled options say otherwise")

    # ── the prompt: the digest protocol, and none of the pilot's instructions ────
    prompt = prompts[0]
    assert meta["target_note"] in prompt, (
        "the turn is not told which file to write, so disk cannot decide anything")
    assert "## NOTE_DOCUMENT" not in prompt and "NO file-write tool" not in prompt, (
        "the reverted turn was told it holds no write tool while holding one: that is "
        "the instruction whose non-compliance made the 79 refusals")
    assert Y.HANDOFF_MARK not in prompt, "a stage-B prompt was dispatched as the digest"
    assert BUNDLE_PROBE not in prompt, (
        "raw third-party bundle text reached the dispatched prompt")


def test_the_video_path_calls_neither_the_handoff_nor_the_writer_stage():
    """#3201 clause 1, statically: the live video path cannot PRODUCE a refusal.

    A runtime node shows one run. The clause is about the code: `execute()` must hold no
    `write_handoff`, `read_handoff`, `_run_writer_stage` call and no `_stage_a_footer`
    append, because any one of them re-arms a refusal path that today accrues at ~21
    rows a day. Read off the module's own AST, and scoped to `execute` alone — the
    pilot's helpers stay defined below it, which is clause 5's separate claim.

    It also pins the one thing a grep cannot: that the single dispatch reads exactly the
    `video-single-turn` label. A re-split that quietly pointed `execute()` back at
    `stage-a-reader` would keep this file green while the census row described a shape
    no live turn ran.
    """
    import ast as _ast

    tree = _ast.parse(Path(Y.__file__).read_text(encoding="utf-8"))
    fn = next(n for n in tree.body
              if isinstance(n, _ast.AsyncFunctionDef) and n.name == "execute")
    called = {(n.func.id if isinstance(n.func, _ast.Name)
               else getattr(n.func, "attr", None))
              for n in _ast.walk(fn) if isinstance(n, _ast.Call)}
    assert not (called & {"write_handoff", "read_handoff", "_run_writer_stage",
                          "_stage_a_footer", "_note_document", "_stage_b_payload"}), (
        f"the video path calls the pilot again: "
        f"{sorted(called & {'write_handoff', 'read_handoff', '_run_writer_stage', '_stage_a_footer'})}")

    dispatches = [n for n in _ast.walk(fn) if isinstance(n, _ast.Call)
                  and getattr(n.func, "id", None) == "run_prompt_in_session"]
    assert len(dispatches) == 1, (
        f"execute() has {len(dispatches)} session call sites; one video, one session")
    labels = sorted({k.slice.value for call in dispatches for k in _ast.walk(call)
                     if isinstance(k, _ast.Subscript)
                     and getattr(k.value, "id", None) == "TURN_ENVELOPES"
                     and isinstance(k.slice, _ast.Constant)})
    assert labels == ["video-single-turn"], (
        f"the video dispatch reads {labels}: the envelope it narrows must be the "
        "published single-turn one")


def test_the_two_stage_machinery_is_intact_for_a_reattempt(tmp_path, monkeypatch):
    """#3201 clause 5: taken out of the live path, NOT deleted.

    Four things a re-attempt needs, pinned as units now that no run reaches them: the
    fenced document parses back out of a reader's reply, the artifact round-trips through
    `write_handoff` → `read_handoff`, the writer stage is dispatched on the deny the
    census measures and with kwargs the real runner accepts, and `_stage_a_footer` still
    tells the reader it holds no write tool.

    And the bar, in code rather than in a comment: the pilot's measured adherence was
    0.31 (36 stage-B dispatches against 79 `handoff_missing_field:note_document`
    refusals, 2026-10-17→2026-10-23) and no two-stage video path goes back into
    `execute()` below 0.95 over at least 20 runs. If those numbers move, they move HERE
    — a re-attempt's reviewer reads this node, not the six days of queue rows.
    """
    assert Y.HANDOFF_REATTEMPT_BAR == {
        "measured_pilot_adherence": 0.31, "min_adherence": 0.95, "min_runs": 20}, (
        Y.HANDOFF_REATTEMPT_BAR)
    assert Y.HANDOFF_REATTEMPT_BAR["min_adherence"] > Y.HANDOFF_REATTEMPT_BAR[
        "measured_pilot_adherence"], "the bar has to sit above the thing it is a bar for"

    # The footer is still the instruction that makes stage A's deny survivable.
    footer = Y._stage_a_footer(Path("/vault/20260904-second-harness.md"))
    assert "NO file-write tool" in footer and "## NOTE_DOCUMENT" in footer, footer[:200]
    assert "/vault/20260904-second-harness.md" in footer, (
        "the reader is not told which file its document is destined for")

    # The fence parse and the artifact, end to end, on the reply the reader gives.
    text = _reader_text()
    assert Y._note_document(text) == NOTE_DOC.rstrip(), (
        "the fenced document no longer parses; a re-attempt would refuse every run")
    meta = _meta(tmp_path)
    payload = Y._stage_b_payload(meta, Path(meta["target_note"]), Y._note_document(text),
                                 "actionable", 74)
    monkeypatch.setattr(Y, "handoff_dir", lambda vid: tmp_path / "handoff" / str(vid))
    path, why = Y.write_handoff("abc123", payload)
    assert why == "" and path.is_file(), why
    again, why = Y.read_handoff("abc123")
    assert why == "" and again["note_document"] == NOTE_DOC.rstrip()

    # The writer stage: the kwargs the runner accepts, and the deny the census measures.
    seen: dict = {}

    async def runner(prompt, **kwargs):
        seen.update(kwargs)
        seen["prompt"] = prompt
        return {"text": "written", "session_id": "s_b", "stop_reason": "stop",
                "num_turns": 3, "errors": [], "structured": None, "structured_error": ""}

    monkeypatch.setattr(Y, "run_prompt_in_session", runner)
    import inspect as _inspect

    from workers.sources._common import run_prompt_in_session as _runner
    asyncio.run(Y._run_writer_stage(again, path, max_turns=30, title="Discover AI: T",
                                   priority=1, item_id=1))
    runner_params = set(_inspect.signature(_runner).parameters)
    extra = sorted((set(seen) - {"prompt"}) - runner_params)
    assert not extra, (
        f"the writer stage passes kwargs the runner does not accept: {extra}")
    assert sorted(seen["extra_disallowed"]) == sorted(
        Y.TURN_ENVELOPES["stage-b-writer"]), (
        "the writer stage's deny and its published envelope came apart")
    _assert_writer_prompt_bytes(seen["prompt"], meta, path)


def test_the_paper_turn_keeps_its_note_write_and_loses_every_egress_verb(tmp_path,
                                                                       paper_skill,
                                                                       monkeypatch):
    """Clauses 2 and 3 applied to the third turn shape, the one the census almost missed.

    `youtube-digest` dispatches three envelopes, not two: the PAPERS child
    (`_execute_paper`) reuses this source's name and read a whole third-party document
    beside `Write` and `vault_write`, so the split is only as wide as its widest
    untrusted turn. Asserted the way clauses 2 and 3 are — the REAL `_pre_dispatch` on
    the envelope `paper_run_options` compiles, with `Write` as the control — and then
    against the bytes the turn actually carried, because an envelope no dispatch sends
    is a description. What the paper turn uses is unchanged: `Read`/`Grep` on the
    bundle and the note write. `paper-digest` itself forbids the fetch it just lost
    ("Do not search for the paper and do not fetch it",
    `~/obsidian/skills/paper-digest/SKILL.md:20-21`) — the producer landed the text
    with `--paper-fetch`.
    """
    meta = _paper_meta(tmp_path)
    note = Path(meta["target_note"])
    script = _PaperScript({"ok": True, "meta": meta})
    turn = _paper_turn(f"Read it.\n\nRESULT: written\nNOTE: {note}\n", note=note)
    monkeypatch.setattr(Y, "_script", script)
    monkeypatch.setattr(Y, "run_prompt_in_session", turn)

    # Sync node on purpose: `_dispatch` runs the gate through `asyncio.run`, which
    # cannot be nested in a running loop, and the dispatch claim is the point of the
    # node. (`test_a_paper_row_becomes_a_full_note` above stays async.)
    result = asyncio.run(Y.execute(_paper_item()))

    assert result["status"] == "success", result
    assert Y._paper_note_is_real(note, "2609.04148")

    opts = Y.paper_run_options()
    for name in ("http_fetch", "http_search"):
        refused = _dispatch(opts, name)
        assert refused is not None, f"{name} would have dispatched on the paper turn"
        assert name in str(getattr(refused, "data", refused)), str(refused)[:300]
    assert _dispatch(opts, "Write") is None, (
        "the paper turn exists to land one note; stripping the write would have made a "
        "safe job that digests nothing")
    assert _dispatch(opts, "Read") is None, "the paper turn still reads its bundle"

    # The seam: the deny the turn carried IS the deny the envelope compiles, so the
    # census row describes the dispatch and not an idea of it.
    assert sorted(turn.kwargs["extra_disallowed"]) == sorted(
        Y.TURN_ENVELOPES["paper-note-turn"]), (
        "the paper turn dispatched a deny the census does not measure")


# ── #4837: the keyframe / on-screen-text leg is removed ───────────────────────
#
# #4627 measured the leg on seven real bundles and ruled it out on a loss:
# contamination 57 vs 0, missing_or_unverifiable 202 vs 196, +25 prompt tokens per
# bundle. Its alternative ('bound it instead') was withdrawn the same turn by #4643,
# and #4823 renamed every sidecar on disk to `onscreen.jsonl.measured-off`. What is
# pinned below is the removal, not the measurement, because the leg wrote to the
# LIVE filename: one manual run of the old CLI re-created `onscreen.jsonl` in a
# bundle and re-armed the prompt field the rename had just disarmed — and the vision
# call ran pre-turn, so no capability envelope or egress row covered it.
#
# `GENERAL_VOCAB` is the one leg-era name that survives: the offline scorer
# `scripts/youtube_onscreen_arms.py` imports it lazily at :138, and that file is
# held byte-identical so the measured verdict stays reproducible. The pin on that
# import lives in `tests/test_youtube_onscreen_arms.py`.

#: Every name the leg exposed on the module. `GENERAL_VOCAB` is deliberately absent
#: from this list — it stays, and the node below asserts it is still there.
LEG_NAMES = (
    "ONSCREEN_FILENAME", "ONSCREEN_ABSENT", "FRAME_MANIFEST", "MAX_FRAMES_PER_REQUEST",
    "MAX_LITERALS_PER_FRAME", "VISION_MODEL_ALIAS", "VISION_TIMEOUT_SECONDS",
    "VISION_MAX_NEW_TOKENS", "literal_kind", "is_ui_chrome", "_title_cased",
    "is_general_vocabulary", "filter_onscreen_literals", "read_frame_manifest",
    "plan_ocr_batches", "ocr_prompt", "parse_ocr_answer", "vision_batch_data_urls",
    "post_vision_batch", "run_onscreen_pass", "onscreen_field",
)


def _video_block(prompt: str) -> str:
    m = re.search(r"<video>\n(.*?)\n</video>", prompt, re.S)
    assert m, "the prompt lost its <video> block"
    return m.group(1)


def test_the_leg_exposes_no_name_on_the_digest_source():
    """No caller can reach the leg, because no name is left to call.

    Checked as attributes rather than by line number: the clause is that the leg is
    unreachable, and a function re-added at a different offset would still be
    reachable. The source text is scanned for the word as well, because a surviving
    docstring or comment naming the sidecar is how a later reader learns the leg is
    a thing that might come back.
    """
    for name in LEG_NAMES:
        assert not hasattr(Y, name), f"the leg's {name} is still exported"
    assert "onscreen" not in Path(Y.__file__).read_text(encoding="utf-8").lower(), \
        "the digest module still names the leg somewhere a reader will follow"


def test_general_vocab_survives_for_the_offline_scorer():
    """The scorer's one dependency on this module has to outlive the leg.

    `scripts/youtube_onscreen_arms.py:138` does `from workers.sources.youtube_digest
    import GENERAL_VOCAB` inside its vocab cache, so the import is lazy and
    `--help` exits 0 whether or not the constant exists — the break would surface
    as an ImportError on the first real scoring call, in the middle of the paired
    run that owes #4627 its numbers.
    """
    assert isinstance(Y.GENERAL_VOCAB, frozenset)
    assert len(Y.GENERAL_VOCAB) == 216, \
        "the word list the arms scorer folds against has changed size"
    assert "code" in Y.GENERAL_VOCAB and "the model" not in Y.GENERAL_VOCAB


def test_the_prompt_renders_no_onscreen_field_even_with_a_sidecar_on_disk(tmp_path):
    """The `<video>` block says nothing about on-screen text, whatever the bundle holds.

    This is the clause the rename could not satisfy: `onscreen_field()` tested
    `bundle_dir/onscreen.jsonl` — the exact live name — so the field came back the
    moment anything wrote that file. Here the file IS there, the prompt is rendered
    anyway, and neither the field nor its provenance prose appears. The rest of the
    block is asserted present in the same node so the absence is a deletion and not
    a render that fell over early.
    """
    meta = _meta(tmp_path)
    sidecar = Path(meta["bundle_dir"]) / "onscreen.jsonl"
    sidecar.write_text('{"ts": 0.0, "frame_index": 0, "literals": '
                       '[{"text": "Roofline", "kind": "title"}], "dropped": 0}\n',
                       encoding="utf-8")

    prompt = Y.build_prompt(meta, [])
    assert sidecar.is_file(), "the fixture sidecar is what this node is for"
    assert "onscreen" not in prompt.lower(), "the on-screen field reached the prompt"
    assert "seen on screen" not in prompt.lower(), "the leg's provenance prose returned"
    assert "Roofline" not in prompt, "sidecar contents must never reach a prompt"

    block = _video_block(prompt)
    for field in ("channel:", "title:", "video_id:", "url:", "published:", "transcript:",
                  "metadata:", "existing_note:", "enrichment_notes:", "measurements:"):
        assert field in block, f"the video block lost {field!r} on the way"
