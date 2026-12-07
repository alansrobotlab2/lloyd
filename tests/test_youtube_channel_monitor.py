"""youtube_channel_monitor — the deterministic half of the channel digest.

`scripts/ai-engineer-monitor.py` grew a second channel and a session path on
2026-09-08. What is pinned here is what the rewrite must not have changed
and what the new path relies on:

  * the AI Engineer channel's state file, vault directory and front-matter
    `channel:` value are byte-for-byte what 600 existing notes and autonomy
    task #75 expect, and the old script name still works;
  * a channel tracked from a date has a *floor* and the new-video walk stops
    there — otherwise a 15-minute tick crawls the back catalogue forever;
  * the bundle a session reads is complete, the transcript is line-wrapped
    (the Read tool pages by line), and an existing note is reused in place;
  * state transitions the worker drives (`fetched` → `completed`/`failed`)
    and what `--pending` offers, including a bundle whose session died.

Module globals point at the live state and vault, so the autouse fixture
redirects every one of them; nothing here touches production files.
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "youtube_channel_monitor.py"
SHIM = ROOT / "scripts" / "ai-engineer-monitor.py"

_spec = importlib.util.spec_from_file_location("youtube_channel_monitor", SCRIPT)
M = importlib.util.module_from_spec(_spec)
sys.modules["youtube_channel_monitor"] = M
_spec.loader.exec_module(M)


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    """Every path the module writes to, redirected. `configure` rebinds the
    per-channel ones, so it is wrapped to re-apply the redirect."""
    real_configure = M.configure

    def configure(key):
        ch = real_configure(key)
        monkeypatch.setattr(M, "STATE_DIR", str(tmp_path / "state" / key))
        monkeypatch.setattr(M, "STATE_FILE", str(tmp_path / "state" / key / "seen.json"))
        monkeypatch.setattr(M, "VAULT_YT_DIR", str(tmp_path / "vault" / key))
        M._NOTE_INDEX.clear()
        return ch

    monkeypatch.setattr(M, "configure", configure)
    monkeypatch.setattr(M, "VAULT_GH_DIR", str(tmp_path / "vault" / "github"))
    monkeypatch.setattr(M, "VAULT_PAPER_DIR", str(tmp_path / "vault" / "papers"))
    monkeypatch.setattr(M, "TMP_CLONES", str(tmp_path / "clones"))
    monkeypatch.setattr(M, "REPORT_DIR", str(tmp_path / "vault" / "channel-eval"))
    monkeypatch.setattr(M, "PAPERS_STATE_DIR", str(tmp_path / "state" / "papers"))
    monkeypatch.setattr(M, "ARXIV_SPACING_SECONDS", 0.0)

    def no_network(params):
        raise AssertionError(f"a test reached the arXiv API: {params}")

    monkeypatch.setattr(M, "_arxiv_query", no_network)
    configure("discover-ai")
    # #4015's commit-at-write failures are a per-run record, like the note index:
    # one test's failed commit must not be published inside the next test's bundle.
    M.NOTE_COMMIT_FAILURES.clear()
    yield
    real_configure(M.DEFAULT_CHANNEL)
    M._NOTE_INDEX.clear()
    M.NOTE_COMMIT_FAILURES.clear()


def _state(**seen):
    return {"seen": dict(seen), "backfill_complete_through": None}


# ---------------------------------------------------------------------------
# Note filenames Obsidian Sync will store
# ---------------------------------------------------------------------------
#
# On 2026-09-10 twenty AI Engineer notes had a no-break space in their names
# (titles like "Composer\u00a0– Lee Robinson"). Obsidian Sync uploads such a
# file under the name with an ordinary space, so the local file never matches
# its own remote copy: the client re-detected them as new on every start, and
# every other device got a differently named file. A first reading of the
# upload log called them refused; that was a matching artifact — the log
# prints the ordinary space too.

_SPACES = ["\u00a0", "\u202f", "\u2009", "\u3000", "\t", "\n"]


@pytest.mark.parametrize("space", _SPACES)
def test_every_kind_of_space_becomes_a_dash(space):
    title = f"Building Cursor Composer{space}– Lee Robinson,{space}Cursor"
    assert M.slugify(title) == "building-cursor-composer-lee-robinson-cursor"


def test_the_cut_never_leaves_whitespace_or_a_trailing_dash():
    """The old cut came before the collapse, so an 80-character limit landing
    on a no-break space left the name ending in one — the note that ended
    `...voice-response-\\u00a0.md`."""
    slug = M.slugify("a" * 79 + "\u00a0" + "b" * 10)
    assert slug == "a" * 79
    for title in ("x" * 78 + " \u00a0 y", "Title — with — dashes —\u00a0", "  lead and trail  "):
        s = M.slugify(title)
        assert not any(ch.isspace() for ch in s)
        assert not s.startswith("-") and not s.endswith("-")


def test_slugify_is_idempotent():
    for title in ("Building Cursor Composer\u00a0– Lee Robinson, Cursor",
                  "AI Didn’t Kill the Web, It Moved in! — Olivier Leplus (AWS)",
                  "Café Déjà Vu"):
        once = M.slugify(title)
        assert M.slugify(once) == once


def test_accents_are_kept_and_composed():
    """They sync (measured), and composing them means macOS and Linux write
    the same bytes for the same name."""
    assert M.slugify("Café Déjà Vu") == "café-déjà-vu"


def test_reserved_and_zero_width_characters_are_dropped():
    assert M.slugify('a:b*c?"d<e>f|g\\h/i\u200bj k') == "abcdefghij-k"


def test_an_unsluggable_title_falls_back_to_the_video_id():
    assert M.target_note_path("🔥🔥🔥", "20260910", video_id="abc123").endswith(
        "20260910-video-abc123.md")
    assert M.target_note_path("OpenRAG: An open-source stack", "20260408").endswith(
        "20260408-openrag-an-open-source-stack.md")


@pytest.mark.parametrize("bad, fixed", [
    ("building-cursor-composer-\u00a0lee-robinson-cursor",
     "building-cursor-composer-lee-robinson-cursor"),
    ("voicevision-rag-integrating-visual-document-intelligence-with-voice-response-\u00a0",
     "voicevision-rag-integrating-visual-document-intelligence-with-voice-response"),
])
def test_the_twenty_real_names_come_out_clean(bad, fixed):
    """Two of the twenty, as they were written. Renaming them applies this
    same function to the part after the date."""
    assert M.slugify(bad, max_len=len(bad)) == fixed


# ---------------------------------------------------------------------------
# The registry and the shim
# ---------------------------------------------------------------------------


def test_ai_engineer_keeps_its_legacy_paths_and_handle():
    """600 notes carry `channel: aiDotEngineer`, and task #75's state lives at
    the old path. The rewrite may add channels, not move this one."""
    ch = M.CHANNELS["ai-engineer"]
    assert ch["channel_id"] == "UCLKPca3kwwd-B59HNr-_lvA"
    assert ch["handle"] == "aiDotEngineer"
    assert ch["state_dir"] == "~/.local/share/ai-engineer"
    assert ch["vault_dir"] == "~/obsidian/knowledge/youtube/AI_Engineer"
    assert M.DEFAULT_CHANNEL == "ai-engineer"


def test_discover_ai_is_registered_under_its_own_paths():
    ch = M.CHANNELS["discover-ai"]
    assert ch["channel_id"] == "UCfOvNb3xj28SNqPQ_JIbumg"
    assert ch["handle"] == "code4AI"
    assert ch["state_dir"] != M.CHANNELS["ai-engineer"]["state_dir"]
    assert ch["vault_dir"] != M.CHANNELS["ai-engineer"]["vault_dir"]


def test_configure_repoints_every_channel_global():
    M.configure("discover-ai")
    assert M.CHANNEL_KEY == "discover-ai"
    assert M.CHANNEL_HANDLE == "code4AI" and M.CHANNEL_NAME == "Discover AI"
    assert M.UPLOADS_PLAYLIST.endswith("list=UUfOvNb3xj28SNqPQ_JIbumg")
    assert M.channel_info()["key"] == "discover-ai"
    with pytest.raises(KeyError):
        M.configure("no-such-channel")


def test_the_old_script_name_still_runs_and_selects_ai_engineer():
    """Task #75 and its skill call `ai-engineer-monitor.py`; the vault is not
    in this repo, so the name must keep working. `--help` exits before any
    network call, which is what makes this cheap."""
    r = subprocess.run([sys.executable, str(SHIM), "--help"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "--channel" in r.stdout
    assert '"--channel", "ai-engineer"' in SHIM.read_text()


def test_note_prompt_names_the_active_channel(monkeypatch):
    """The note template used to hard-code `channel: aiDotEngineer` in two
    places. A Discover AI note written through the script path must not
    claim to be from AI Engineer."""
    seen = {}
    monkeypatch.setattr(M, "call_llm", lambda system, user, **kw: seen.setdefault("prompt", user) and None)
    M.generate_knowledge_note("vid1", "A talk", "20260901", "desc", "transcript words", M.extract_entities(""))
    assert "channel: code4AI" in seen["prompt"]
    assert "@code4AI (Discover AI)" in seen["prompt"]
    assert "aiDotEngineer" not in seen["prompt"]


# ---------------------------------------------------------------------------
# The window and the floor
# ---------------------------------------------------------------------------


def _v(i, vid=None):
    return {"id": vid or f"v{i}", "title": f"Video {i}", "published": ""}


def test_select_since_stops_after_two_older_and_records_the_floor():
    dated = [(_v(1), "20260908"), (_v(2), "20260901"), (_v(3), ""),        # undated: inside
             (_v(4), "20260701"), (_v(5), "20260820"),                     # one older is not the end
             (_v(6), "20260601"), (_v(7), "20260515"), (_v(8), "20260907")]  # two older: stop
    inside, floor = M.select_since(dated, "20260710")
    assert [v["id"] for v, _ in inside] == ["v1", "v2", "v3", "v5"]
    assert floor == "v5"
    assert M.select_since([], "20260710") == ([], None)


def test_videos_above_floor_bounds_the_walk():
    videos = [_v(i) for i in range(1, 7)]
    assert M.videos_above_floor(_state(), videos) == videos, "no floor: the old behaviour"
    st = _state(); st["floor_video_id"] = "v3"
    assert [v["id"] for v in M.videos_above_floor(st, videos)] == ["v1", "v2", "v3"]
    # The floor video was deleted from the channel: stop after the last seen.
    st = _state(v2={"status": "completed"}, v4={"status": "completed"})
    st["floor_video_id"] = "gone"
    assert [v["id"] for v in M.videos_above_floor(st, videos)] == ["v1", "v2", "v3", "v4"]


def test_get_next_video_never_goes_below_the_floor(monkeypatch):
    monkeypatch.setattr(M, "is_video_playable", lambda vid: (True, "", "20260908"))
    videos = [_v(1), _v(2), _v(3)]
    st = _state(v1={"status": "completed"}, v2={"status": "completed"})
    st["floor_video_id"] = "v2"
    assert M.get_next_video(st, videos) is None
    del st["floor_video_id"]
    assert M.get_next_video(st, videos)["id"] == "v3"


def test_register_since_uses_existing_note_dates_and_requeues(monkeypatch, tmp_path):
    """AI Engineer's state rows all carry `published: ""` while their notes
    carry the real date, and probing yt-dlp for 300 dates is 15 minutes.
    With --requeue a completed video in the window goes back to pending
    keeping its note, so the session refreshes it in place."""
    M.configure("ai-engineer")
    vault = Path(M.VAULT_YT_DIR); vault.mkdir(parents=True)
    (vault / "20260901-old-talk.md").write_text(
        "---\nsegment: knowledge\nvideo_id: v1\nchannel: aiDotEngineer\npublished: 20260901\n---\n# Old talk\n")
    probed = []
    monkeypatch.setattr(M, "_upload_date_of", lambda vid: probed.append(vid) or {"v2": "20260905", "v3": "20260101"}.get(vid, ""))
    monkeypatch.setattr(M, "datetime", _FrozenDatetime)
    st = _state(v1={"status": "completed", "title": "Old talk", "published": "",
                    "youtube_note": "/nonexistent/video-v1.md"})
    result = M.register_since(st, [_v(1), _v(2), _v(3), _v(4)], 60, requeue=True)
    assert "v1" not in probed, "the note's front matter already had the date"
    assert st["seen"]["v1"]["status"] == "pending"
    assert st["seen"]["v1"]["existing_note"] == str(vault / "20260901-old-talk.md")
    assert st["seen"]["v1"]["published"] == "20260901"
    assert st["seen"]["v2"]["status"] == "pending"
    assert "v3" not in st["seen"] and "v4" not in st["seen"], "below the window"
    assert st["floor_video_id"] == "v2" and result["requeued"] == 1 and result["added"] == 1


def test_register_new_dates_a_new_upload_from_the_playability_probe(monkeypatch):
    """The flat playlist listing carries no dates, so `register_new` used to
    write `published: ""` — and `pending_entries` sorts newest-first, which
    puts "" *last*. Every genuinely new upload therefore went to the back of
    the queue that exists to reach new uploads first. Harmless on an empty
    board; on 2026-09-09 AI Engineer had 170 pending, so a video published
    that morning would have waited behind all of them.

    The date is free: `is_video_playable` already does a full extraction.
    """
    monkeypatch.setattr(M, "is_video_playable",
                        lambda vid: (True, "", {"v3": "20260909"}.get(vid, "")))
    st = _state(v1={"status": "completed", "published": "20260801"},
                v2={"status": "pending", "published": "20260715"})

    added = M.register_new(st, [_v(3), _v(1), _v(2)])

    assert added == ["v3"]
    assert st["seen"]["v3"]["published"] == "20260909"
    assert [r["video_id"] for r in M.pending_entries(st)] == ["v3", "v2"], \
        "the new upload sorts ahead of the backlog, which is the whole point"


def test_a_probe_that_cannot_date_a_video_still_registers_it(monkeypatch):
    """An unresolvable date is "" — exactly the old behaviour. A video with
    no date is worth less queue position than it is worth losing."""
    monkeypatch.setattr(M, "is_video_playable", lambda vid: (True, "", ""))
    st = _state(v1={"status": "completed", "published": "20260801"})
    assert M.register_new(st, [_v(2), _v(1)]) == ["v2"]
    assert st["seen"]["v2"]["published"] == ""
    assert [r["video_id"] for r in M.pending_entries(st)] == ["v2"]


def test_the_playability_probe_reports_the_date_it_already_fetched(monkeypatch):
    """A three-tuple, not a second yt-dlp call: the probe is a full extract
    and `upload_date` is in the payload it already parses."""
    payload = json.dumps({"playable": True, "status": "", "availability": "public",
                          "reason": "", "play_reason": "", "upload_date": "20260909"})
    monkeypatch.setattr(M.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, payload, ""))
    assert M.is_video_playable("v1") == (True, "", "20260909")

    premiere = json.dumps({"playable": False, "status": "premiere_scheduled",
                           "availability": "", "reason": "Premieres in 2 hours",
                           "play_reason": "", "upload_date": "20260910"})
    monkeypatch.setattr(M.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, premiere, ""))
    playable, reason, date = M.is_video_playable("v2")
    assert playable is False and "Premieres" in reason and date == "20260910"

    monkeypatch.setattr(M.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "boom"))
    assert M.is_video_playable("v3") == (False, "yt-dlp unavailable", "")


class _FrozenDatetime(M.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 9, 8, 12, 0, tzinfo=tz)


# ---------------------------------------------------------------------------
# The bundle
# ---------------------------------------------------------------------------


def test_wrap_transcript_makes_a_pageable_file():
    one_line = " ".join(["word"] * 5000)
    wrapped = M.wrap_transcript(one_line)
    assert max(len(l) for l in wrapped.splitlines()) <= M.TRANSCRIPT_WRAP
    assert wrapped.split() == one_line.split(), "wrapping may not change the words"
    assert wrapped.count("\n") > 200


def _stub_fetchers(monkeypatch, transcript="the talk " * 400, metadata=None):
    monkeypatch.setattr(M, "_fetch_text", lambda url, timeout=6: (_ for _ in ()).throw(OSError("no network in tests")))
    monkeypatch.setattr(M, "fetch_video_metadata", lambda vid: metadata if metadata is not None else {
        "title": "Adaptive Harness", "upload_date": "20260901", "channel": "Discover AI",
        "description": "see https://github.com/acme/harness and arxiv.org/abs/2608.13560"})
    monkeypatch.setattr(M, "fetch_transcript", lambda vid: (transcript, None))
    monkeypatch.setattr(M, "clone_and_note", lambda url: {"owner": "acme", "repo": "harness", "note_path": "/v/github/acme-harness.md"})
    monkeypatch.setattr(M, "_arxiv_query", lambda params: [])
    monkeypatch.setattr(M, "fetch_generic_paper", lambda u: None)


def test_build_bundle_writes_what_the_session_reads(monkeypatch):
    _stub_fetchers(monkeypatch, transcript="see https://github.com/acme/harness " + "the talk " * 400)
    meta, err = M.build_bundle("abc123", "placeholder", "")
    assert err is None
    bdir = Path(meta["bundle_dir"])
    assert bdir == Path(M.STATE_DIR) / "bundles" / "abc123"
    assert (bdir / "transcript.txt").is_file() and (bdir / "meta.json").is_file()
    assert json.loads((bdir / "meta.json").read_text())["video_id"] == "abc123"
    assert meta["title"] == "Adaptive Harness" and meta["published"] == "20260901"
    assert meta["channel_handle"] == "code4AI" and meta["channel_key"] == "discover-ai"
    assert meta["existing_note"] is None
    assert meta["target_note"] == str(Path(M.VAULT_YT_DIR) / "20260901-adaptive-harness.md")
    assert meta["enrichment"]["github"][0]["note_path"].endswith("acme-harness.md")
    assert meta["transcript_lines"] > 20 and meta["transcript_words"] > 400
    assert M.load_bundle("abc123")["video_id"] == "abc123"
    assert M.load_bundle("nope") is None
    # The snapshot is always written, even with every source unreachable.
    m = json.loads(Path(meta["measurements_path"]).read_text())
    assert Path(meta["measurements_path"]).parent == bdir
    assert len(m["errors"]) >= 2 and "unavailable" in meta["measurements_summary"]


def test_measurements_capture_parses_the_counters_the_eval_needs(monkeypatch, tmp_path):
    """`http_fetch` refuses loopback, so the script snapshots the numbers into
    the bundle. The prefix-cache rate is the one the first review turned on."""
    prom = "\n".join([
        "# HELP vllm:prefix_cache_queries_total x",
        'vllm:prefix_cache_queries_total{model_name="primary"} 1000',
        'vllm:prefix_cache_hits_total{model_name="primary"} 687',
        'vllm:kv_cache_usage_perc{model_name="primary"} 0.79',
        'vllm:num_requests_running{model_name="primary"} 5',
        'vllm:other_metric{model_name="primary"} 42',
    ])
    dash = json.dumps({"vllm": {"engines": []}, "workers": {"slots": 2}, "primary": {"big": "x" * 10}})
    monkeypatch.setattr(M, "_fetch_text", lambda url, timeout=6: prom if url.endswith("/metrics") else dash)
    import os, time
    base = tmp_path / "baselines"; base.mkdir()
    old = base / "nightly-20260908-1.json"; old.write_text(json.dumps({"measured_at": "t1", "overall": {"entity_hit_rate": 0.5, "doc_hit_rate": 0.9}}))
    # The runner's real shape: metrics under `summary`, time under `ran_at`.
    new = base / "nightly-20260909-1.json"; new.write_text(json.dumps({"ran_at": "t2", "summary": {"overall": {"entity_hit_rate": 0.55, "doc_hit_rate": 0.95}, "by_category": {}}}))
    # Newer by mtime but no metrics: a rebuild-after file is a corpus description.
    corpus = base / "rebuild-after-20260909-2.json"; corpus.write_text(json.dumps({"label": "rebuild", "ran_at": "t3", "corpus": {"docs": 1}}))
    now = time.time()
    os.utime(old, (now - 7200, now - 7200)); os.utime(new, (now - 3600, now - 3600)); os.utime(corpus, (now, now))
    monkeypatch.setattr(M, "EVAL_BASELINES_DIR", str(base))
    bdir = tmp_path / "b"; bdir.mkdir()
    path, m = M.capture_measurements(str(bdir))
    assert Path(path) == bdir / "measurements.json"
    assert m["vllm"]["prefix_cache_hit_rate_since_boot"] == 0.687
    assert m["vllm"]["vllm:num_requests_running"] == 5 and "vllm:other_metric" not in m["vllm"]
    assert set(m["dashboard"]) == {"vllm", "workers"}, "only the sections a verdict needs"
    assert m["retrieval_eval"]["measured_at"] == "t2" and m["errors"] == [], "newest *with metrics*, not newest file"
    # A nightly within a day of the newest run is preferred over a newer
    # ad-hoc check (it is the number the dashboard and the gate quote); once
    # no nightly is that fresh, the newest run with metrics wins. Empty: None.
    check = base / "automod-check-20260909-3.json"; check.write_text(json.dumps({"label": "check", "ran_at": "t4", "overall": {"entity_hit_rate": 0.6}}))
    os.utime(new, (now - 200000, now - 200000))
    assert M.newest_retrieval_baseline(str(base))["measured_at"] == "t1", "day-old nightly beats the newer check"
    os.utime(old, (now - 200000, now - 200000))
    assert M.newest_retrieval_baseline(str(base))["measured_at"] == "t4"
    assert M.newest_retrieval_baseline(str(tmp_path / "empty")) is None
    summary = M.measurements_summary(m)
    assert "68.7%" in summary and "79%" in summary and "entity_hit_rate 0.55" in summary


def test_build_bundle_reuses_an_existing_note_path(monkeypatch):
    _stub_fetchers(monkeypatch)
    vault = Path(M.VAULT_YT_DIR); vault.mkdir(parents=True)
    old = vault / "20260901-some-other-slug.md"
    old.write_text("---\nvideo_id: abc123\npublished: 20260901\n---\n# x\n")
    meta, _ = M.build_bundle("abc123")
    assert meta["existing_note"] == str(old)
    assert meta["target_note"] == str(old), "refresh in place, never a second note"


def test_build_bundle_fails_only_on_the_transcript(monkeypatch):
    _stub_fetchers(monkeypatch, metadata={})
    monkeypatch.setattr(M, "fetch_video_metadata", lambda vid: (_ for _ in ()).throw(RuntimeError("yt-dlp down")))
    meta, err = M.build_bundle("abc123", "Given title", "20260801")
    assert err is None and meta["title"] == "Given title" and meta["published"] == "20260801"
    monkeypatch.setattr(M, "fetch_transcript", lambda vid: (None, "NoTranscriptFound"))
    meta, err = M.build_bundle("abc123")
    assert meta is None and "transcript" in err.lower()


# ---------------------------------------------------------------------------
# State transitions and what the worker is offered
# ---------------------------------------------------------------------------


def test_worker_state_transitions_and_pending_order():
    st = _state(
        new={"status": "pending", "title": "New", "published": "20260907"},
        stale_bundle={"status": "fetched", "title": "Died mid-session", "published": "20260908"},
        done={"status": "completed", "title": "Done", "published": "20260906"},
        dead={"status": "failed", "title": "Dead", "published": "20260905",
              "failure_count": 12, "transcript_error": "no transcript"},
        undated={"status": "pending", "title": "Undated", "published": ""},
    )
    rows = M.pending_entries(st)
    assert [r["video_id"] for r in rows] == ["stale_bundle", "new", "undated"], \
        "newest first, unknown dates last, exhausted failures excluded"

    meta = {"title": "New", "published": "20260907", "bundle_dir": "/b/new",
            "fetched_at": "t", "existing_note": None}
    M.mark_fetched(st, "new", meta)
    assert st["seen"]["new"]["status"] == "fetched"
    M.mark_failed(st, "new", "turn ended (max_turns) without a note")
    e = st["seen"]["new"]
    assert e["status"] == "failed" and e["failure_count"] == 1 and "transcript_error" not in e
    M.mark_failed(st, "new", "Could not fetch transcript: NoTranscriptFound")
    assert st["seen"]["new"]["transcript_error"].startswith("Could not fetch transcript")
    M.mark_completed(st, "new", "/v/20260907-new.md", {"relevance": 80, "verdict": "actionable"})
    e = st["seen"]["new"]
    assert e["status"] == "completed" and e["youtube_note"] == "/v/20260907-new.md"
    assert e["eval"]["verdict"] == "actionable"
    assert not {"failure_count", "last_attempt_at", "transcript_error", "last_error"} & set(e)


def test_register_new_registers_everything_above_the_floor(monkeypatch):
    monkeypatch.setattr(M, "is_video_playable",
                        lambda vid: (False, "Premieres in 2 hours", "") if vid == "v2" else (True, "", "20260908"))
    st = _state(v4={"status": "completed"}); st["floor_video_id"] = "v4"
    added = M.register_new(st, [_v(1), _v(2), _v(3), _v(4), _v(5)])
    assert added == ["v1", "v3"]
    assert st["seen"]["v2"]["status"] == "deferred"
    assert "v5" not in st["seen"], "below the floor"
    assert Path(M.STATE_FILE).is_file(), "register_new persists"


# ---------------------------------------------------------------------------
# The report and the CLI's JSON line
# ---------------------------------------------------------------------------


def test_eval_report_is_a_projection_of_state():
    st = _state(
        a={"status": "completed", "title": "Best | talk", "published": "20260901",
           "eval": {"relevance": 85, "verdict": "actionable", "idea": "Adopt X", "filed": 523}},
        b={"status": "completed", "title": "Meh", "published": "20260902",
           "eval": {"relevance": 20, "verdict": "background", "idea": ""}},
        c={"status": "completed", "title": "No eval yet", "published": "20260903"},
    )
    path = Path(M.write_eval_report(st))
    assert path == Path(M.REPORT_DIR) / "discover-ai.md"
    text = path.read_text()
    fm = yaml.safe_load(text.split("---")[1])
    assert fm["segment"] == "projects" and "channel-eval" in fm["tags"]
    assert "**2 evaluated**" in text and "**1 backlog draft(s) filed.**" in text
    assert text.index("Best \\| talk") < text.index("| 20 | background"), "best first"
    assert "#523" in text and "No eval yet" not in text
    # Regeneration overwrites rather than appends.
    M.write_eval_report(st)
    assert path.read_text().count("## All verdicts") == 1


def _run_cli(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        sys_argv = sys.argv
        sys.argv = ["youtube_channel_monitor.py", *argv]
        try:
            M.main()
        finally:
            sys.argv = sys_argv
    out = buf.getvalue()
    last = [l for l in out.splitlines() if l.startswith(M.JSON_MARK)]
    return out, (json.loads(last[-1][len(M.JSON_MARK):]) if last else None)


def test_offline_cli_modes_never_list_the_channel(monkeypatch):
    """`--pending`, `--fetch`, `--complete`, `--fail` and `--eval-report` are
    the worker's calls; none may hit YouTube for the channel listing."""
    monkeypatch.setattr(M, "fetch_channel_videos",
                        lambda limit=200: (_ for _ in ()).throw(AssertionError("listed the channel")))
    _stub_fetchers(monkeypatch)
    Path(M.STATE_DIR).mkdir(parents=True)
    M.save_state(_state(abc123={"status": "pending", "title": "T", "published": "20260901"}))

    _, out = _run_cli(["--channel", "discover-ai", "--pending", "--json"])
    assert out["ok"] and out["pending"][0]["video_id"] == "abc123"

    _, out = _run_cli(["--channel", "discover-ai", "--fetch", "abc123", "--json"])
    assert out["ok"] and out["meta"]["target_note"].endswith("20260901-adaptive-harness.md")
    assert M.load_state()["seen"]["abc123"]["status"] == "fetched"

    text, out = _run_cli(["--channel", "discover-ai", "--fetch", "abc123", "--json"])
    assert "Reusing bundle" in text and out["ok"]

    _, out = _run_cli(["--channel", "discover-ai", "--complete", "abc123", "--note", "/v/n.md",
                       "--eval-json", json.dumps({"relevance": 75, "verdict": "actionable"}), "--json"])
    assert out["ok"]
    e = M.load_state()["seen"]["abc123"]
    assert e["status"] == "completed" and e["eval"]["relevance"] == 75

    _, out = _run_cli(["--channel", "discover-ai", "--fail", "abc123", "--reason", "boom", "--json"])
    assert out["ok"] and out["failure_count"] == 1

    _, out = _run_cli(["--channel", "discover-ai", "--eval-report", "--json"])
    assert out["ok"] and Path(out["report"]).is_file()


def test_fetch_records_a_transcript_failure_as_a_retryable_attempt(monkeypatch):
    _stub_fetchers(monkeypatch)
    monkeypatch.setattr(M, "fetch_transcript", lambda vid: (None, "network reset"))
    Path(M.STATE_DIR).mkdir(parents=True)
    M.save_state(_state(abc123={"status": "pending", "title": "T"}))
    _, out = _run_cli(["--channel", "discover-ai", "--fetch", "abc123", "--json"])
    assert out["ok"] is False and out["failure_count"] == 1
    e = M.load_state()["seen"]["abc123"]
    assert e["status"] == "failed" and M._is_retry_eligible(e, M.datetime.now(M.timezone.utc)) is False, \
        "the retry interval has not elapsed yet"
    e["last_attempt_at"] = "2020-01-01T00:00:00+00:00"
    assert M._is_retry_eligible(e, M.datetime.now(M.timezone.utc)) is True


# ---------------------------------------------------------------------------
# Papers
# ---------------------------------------------------------------------------
#
# Before 2026-10-09 the paper path was one function fed by a regex over the
# transcript. Counted over the 517 bundles on disk that day: no transcript held
# an arXiv id or a paper URL, so no paper note was ever written, while 21
# descriptions named an id and most of Discover AI's named a title. What is
# pinned here is the three things that had to change — the description is
# scanned, a title resolves to a record only on a near-exact match, and a
# registered paper is a row the worker can take — and the two notes the
# registry must never overwrite.

RECORD = {
    "arxiv_id": "2609.04148",
    "title": "Terminal-Universe: Turning Agent Trajectories into Scalable Terminal Environments",
    "summary": "We reconstruct executable terminal environments from recorded agent trajectories.",
    "authors": ["Jie Wu", "Zhenru Zhang"], "published": "2026-09-03", "categories": ["cs.AI"],
}
VIDEO = {"channel": "discover-ai", "channel_name": "Discover AI", "video_id": "abc123",
         "title": "Qwen Learns From Self-Evolving RL Worlds", "published": "20260920",
         "note": "/vault/discover-ai/20260920-qwen-learns.md"}


def _arxiv(monkeypatch, *records):
    """Answer the arXiv API from a fixed set of records, and record each call."""
    calls = []

    def query(params):
        calls.append(params)
        if "id_list" in params:
            return [r for r in records if r["arxiv_id"] == params["id_list"]]
        return list(records)

    monkeypatch.setattr(M, "_arxiv_query", query)
    return calls


def test_an_arxiv_id_is_checked_not_just_matched():
    assert M.normalize_arxiv_id("arXiv:2609.01481v1") == "2609.01481"
    assert M.normalize_arxiv_id("https://arxiv.org/pdf/1706.03762") == "1706.03762"
    # A year range, a price, a thirteenth month, and a four-digit number on a
    # 2020s id all fit \d{4}\.\d{4,5}.
    for not_an_id in ("2010.2015", "$1999.9999", "2613.00001", "2609.0148", "0703.1234"):
        assert M.normalize_arxiv_id(not_an_id) is None, not_an_id


def test_the_description_is_where_the_links_are():
    spoken = "today we look at a new paper from the qwen team on terminal environments"
    description = ("All rights w/ authors:\narXiv:2609.04148v2\nhttps://huggingface.co/papers/2607.21612\n"
                   "https://huggingface.co/Qwen/Qwen3\nhttps://openreview.net/forum?id=AbC_12.\n"
                   "https://arxiv.org/abs/2609.04148")
    assert M.extract_entities(spoken)["paper_arxiv"] == []
    got = M.extract_entities(spoken + "\n" + description)
    assert got["paper_arxiv"] == ["2609.04148", "2607.21612"], "deduplicated, version dropped"
    # arXiv is registered by id and a model page is not a paper: neither is a
    # generic paper URL, which is what wrote a second stub per arXiv link.
    assert got["paper_urls"] == ["https://openreview.net/forum?id=AbC_12"]


def test_build_bundle_registers_a_paper_the_description_names(monkeypatch):
    _stub_fetchers(monkeypatch, metadata={"title": "Self-Evolving RL Worlds", "upload_date": "20260920",
                                         "description": "All rights w/ authors.\narXiv:2609.04148"})
    calls = _arxiv(monkeypatch, RECORD)
    meta, err = M.build_bundle("abc123")
    assert err is None and calls == [{"id_list": "2609.04148"}]
    (paper,) = meta["enrichment"]["papers"]
    note = Path(paper["note_path"])
    assert note.name == "2609.04148-terminal-universe-turning-agent-trajectories-into-scalable-t.md"
    text = note.read_text()
    assert "arxiv_id: '2609.04148'" in text and "digest: abstract" in text
    assert yaml.safe_load(text.split("---")[1])["title"] == RECORD["title"], "a colon in a title is quoted"
    # The video's own note is linked back, at the path the session will write.
    assert f"- [[{Path(meta['target_note']).stem}]] — Discover AI, 20260920" in text
    assert text.rstrip().splitlines()[-3] == "## Discussed in", "the last section"
    assert M.paper_pending(M.load_papers())[0]["arxiv_id"] == "2609.04148"


def test_an_unreadable_registry_costs_the_papers_not_the_video(monkeypatch):
    _stub_fetchers(monkeypatch, metadata={"title": "T", "upload_date": "20260920",
                                         "description": "arXiv:2609.04148"})
    Path(M.PAPERS_STATE_DIR).mkdir(parents=True)
    Path(M.papers_state_file()).write_text("{not json")
    meta, err = M.build_bundle("abc123")
    assert err is None and meta["enrichment"]["papers"] == []
    assert Path(M.papers_state_file()).read_text() == "{not json", "never saved over"


def test_a_title_resolves_only_on_a_near_exact_match(monkeypatch):
    other = {**RECORD, "arxiv_id": "2608.11111",
             "title": "Terminal Environments for Agents: A Survey of Trajectories"}
    _arxiv(monkeypatch, other, RECORD)
    assert M.resolve_arxiv_title(RECORD["title"])["arxiv_id"] == "2609.04148"
    # Punctuation and case are the uploader's; the words are the paper's.
    assert M.resolve_arxiv_title(
        "terminal universe - turning agent trajectories into scalable terminal environments"
    )["arxiv_id"] == "2609.04148"
    # A title given without its subtitle, four words or more.
    _arxiv(monkeypatch, {**RECORD, "title": "Is Your Model Thinking or Just Stagnating? PUMA: Diagnosing Pathology"})
    assert M.resolve_arxiv_title("Is Your Model Thinking or Just Stagnating?") is not None
    # A wrong paper filed under a video is worse than none.
    _arxiv(monkeypatch, other)
    assert M.resolve_arxiv_title(RECORD["title"]) is None
    calls = _arxiv(monkeypatch, RECORD)
    assert M.resolve_arxiv_title("Terminal Universe") is None and calls == [], "two words is not a title"


def test_a_hand_written_note_is_never_queued_or_touched(monkeypatch):
    calls = _arxiv(monkeypatch, RECORD)
    papers = Path(M.VAULT_PAPER_DIR)
    papers.mkdir(parents=True)
    hand = papers / "2609.04148-terminal-universe.md"
    hand.write_text("---\ntype: notes\narxiv_id: '2609.04148'\ntitle: 'Terminal-Universe'\n---\n\n# Mine\n")
    before = hand.read_text()
    reg = M.load_papers()
    row = M.register_paper(reg, "2609.04148", VIDEO)
    assert row["status"] == "completed" and row["note_path"] == str(hand) and row["preexisting"]
    assert calls == [], "no lookup for a paper the vault already holds"
    assert hand.read_text() == before and M.paper_pending(reg) == []
    assert [p.name for p in papers.iterdir()] == [hand.name], "no second note beside it"


def test_a_second_video_is_added_to_the_placeholder_and_appended_to_a_full_note(monkeypatch):
    _arxiv(monkeypatch, RECORD)
    reg = M.load_papers()
    row = M.register_paper(reg, "2609.04148", VIDEO)
    second = {**VIDEO, "video_id": "def456", "published": "20260925", "note": "/v/20260925-part-two.md"}
    M.register_paper(reg, "2609.04148", second)
    M.register_paper(reg, "2609.04148", second)
    stub = Path(row["note_path"]).read_text()
    assert stub.count("[[20260925-part-two]]") == 1 and "[[20260920-qwen-learns]]" in stub
    assert len(row["videos"]) == 2

    # Once a session has written the full note, the file is the session's: a
    # third video is one appended line under the last section, nothing else.
    full = M.paper_note_header(row, M.DIGEST_FULL) + "\n## Summary\n\nBody.\n\n## Discussed in\n\n- [[a]]\n"
    Path(row["note_path"]).write_text(full)
    third = {**VIDEO, "video_id": "ghi789", "published": "20261001", "note": "/v/20261001-part-three.md"}
    M.register_paper(reg, "2609.04148", third)
    assert Path(row["note_path"]).read_text() == full + "- [[20261001-part-three]] — Discover AI, 20261001\n"


def test_a_failed_paper_waits_out_its_spacing_and_then_gives_up(monkeypatch):
    from datetime import datetime, timedelta, timezone
    _arxiv(monkeypatch, RECORD)
    reg = M.load_papers()
    row = M.register_paper(reg, "2609.04148", VIDEO)
    M.mark_paper_failed(row, "Could not fetch paper text: html: 404; pdf: timed out")
    now = datetime.now(timezone.utc)
    assert M.paper_pending(reg, now) == []
    later = now + timedelta(seconds=M.RETRY_INTERVAL_SECONDS + 1)
    assert [r["arxiv_id"] for r in M.paper_pending(reg, later)] == ["2609.04148"]
    row["failure_count"] = M.PAPER_MAX_ATTEMPTS
    assert M.paper_pending(reg, later) == []


LATEXML = """<html><head><title>x</title><style>.a{}</style></head><body>
<nav><a href="/">arXiv</a></nav>
<article class="ltx_document">
<h1 class="ltx_title">Terminal-Universe</h1>
<section><h2>1 Introduction</h2>
<p>We reach <math alttext="47.9\\%"><semantics><mn>47.9</mn><annotation>47.9\\%</annotation></semantics></math> on
the benchmark<br>and more.</p>
<table><tr><th>Model</th><th>Score</th></tr><tr><td>Ours</td><td>47.9</td></tr></table></section>
<section class="ltx_bibliography"><h2>References</h2><ul><li>Vaswani et al. Attention.</li></ul></section>
<section><h2>Appendix A</h2><p>Kept, because it follows the references.</p></section>
</article><footer>Report issue</footer></body></html>"""


def test_the_html_page_becomes_text_a_session_can_page():
    text, truncated = M.tidy_paper_text(M.html_to_text(LATEXML))
    assert not truncated
    assert "# Terminal-Universe" in text and "## 1 Introduction" in text and "## Appendix A" in text
    assert "47.9\\%" in text and text.count("47.9\\%") == 1, "a formula is its TeX source, once"
    assert "| Model | Score" in text and "| Ours | 47.9" in text
    for dropped in ("Vaswani", "References", "Report issue", "arXiv"):
        assert dropped not in text, dropped
    assert "Kept, because it follows the references." in text

    long, truncated = M.tidy_paper_text("word " * 200_000)
    assert truncated and len(long) <= M.PAPER_TEXT_MAX_CHARS + 200
    assert max(len(line) for line in long.splitlines()) <= 100
    assert long.splitlines()[-1].startswith("[cut here")


def test_the_paper_cli_round_trip(monkeypatch, tmp_path):
    """What the worker drives: register by title → pending → fetch → complete."""
    _arxiv(monkeypatch, RECORD)
    note = tmp_path / "20260920-qwen-learns.md"
    note.write_text("---\nvideo_id: abc123\n---\n")
    M.save_state(_state(abc123={"title": VIDEO["title"], "published": "20260920", "status": "completed",
                                "youtube_note": str(note)}))
    _, out = _run_cli(["--channel", "discover-ai", "--paper-register=abc123",
                    "--paper-refs=" + json.dumps([RECORD["title"], "A Title Nobody Wrote About Zebras Ever", "none"]),
                    "--json"])
    assert [r["arxiv_id"] for r in out["registered"]] == ["2609.04148"]
    assert out["unresolved"] == ["A Title Nobody Wrote About Zebras Ever"], "and `none` is not a reference"
    row = M.load_papers()["papers"]["2609.04148"]
    assert "[[20260920-qwen-learns]]" in Path(row["note_path"]).read_text(), \
        "a paper named only by the session is linked from its own note, since the video's is already written"

    _, out = _run_cli(["--papers-pending", "--json"])
    assert [r["arxiv_id"] for r in out["pending"]] == ["2609.04148"]

    monkeypatch.setattr(M, "fetch_paper_text", lambda arxiv_id: ("A paragraph. " * 400, "html"))
    _, out = _run_cli(["--paper-fetch=2609.04148", "--json"])
    meta = out["meta"]
    assert out["ok"] and Path(meta["text_path"]).read_text().startswith("A paragraph.")
    assert "digest: full" in meta["note_header"] and meta["text_source"] == "html"
    assert meta["target_note"].endswith(".md") and meta["discussed"] and meta["discussed"][0].startswith("- ")
    assert _run_cli(["--papers-pending", "--json"])[1]["pending"][0]["status"] == "fetched", \
        "a bundle whose session never reported back is offered again"

    assert _run_cli(["--paper-complete=2609.04148", "--json"])[1]["ok"]
    assert _run_cli(["--papers-pending", "--json"])[1]["pending"] == []
    assert _run_cli(["--paper-fetch=2601.00001", "--json"])[1]["ok"] is False, "not a registered paper"


def test_a_paper_with_no_text_is_a_counted_failure(monkeypatch):
    _arxiv(monkeypatch, RECORD)
    reg = M.load_papers()
    M.register_paper(reg, "2609.04148", VIDEO)
    M.save_papers(reg)
    monkeypatch.setattr(M, "fetch_paper_text", lambda arxiv_id: (None, "html: 404; pdf: timed out"))
    _, out = _run_cli(["--paper-fetch=2609.04148", "--json"])
    assert out["ok"] is False and out["failure_count"] == 1 and "paper text" in out["error"]
    assert M.load_papers()["papers"]["2609.04148"]["status"] == "failed"


def test_the_backfill_reads_bundles_on_disk_and_only_completed_videos(monkeypatch, tmp_path):
    calls = _arxiv(monkeypatch, RECORD)
    note = tmp_path / "20260901-done.md"
    note.write_text("---\nvideo_id: done1\n---\n")
    for vid, status in (("done1", "completed"), ("open1", "pending")):
        bdir = Path(M.bundle_dir(vid))
        bdir.mkdir(parents=True)
        (bdir / "transcript.txt").write_text("spoken words only\n")
        (bdir / "meta.json").write_text(json.dumps({"video_id": vid, "description": "arXiv:2609.04148"}))
    state = _state(done1={"title": "Done", "published": "20260901", "status": "completed",
                          "youtube_note": str(note)},
                   open1={"title": "Open", "status": "pending"})
    assert [f["video_id"] for f in M.backfill_papers(state, dry_run=True)] == ["done1"]
    assert calls == [] and not Path(M.papers_state_file()).exists(), "a dry run registers nothing"
    found = M.backfill_papers(state)
    assert [(f["arxiv_id"], f["video_id"]) for f in found] == [("2609.04148", "done1")]
    assert "[[20260901-done]]" in Path(found[0]["note_path"]).read_text()




# ---------------------------------------------------------------------------
# A note is durable the moment it is written (#4015)
# ---------------------------------------------------------------------------
#
# Six enrichment notes are gone and cannot be recovered. `git log --all --
# knowledge/github/siyan-zhao-OPSD.md` and the same query for its five siblings
# return nothing, so git never held a copy of any of them and no revert, stash or
# checkout can produce one: `knowledge/github/{siyan-zhao-OPSD,thunlp-OPD,
# StellarCurtain-OPDArena}.md` from bundle oAtwkQg4ijI,
# `knowledge/github/{runpod-flash,runpod-flash-examples}.md` from XczFLWEntiE and
# `knowledge/papers/modular-modular.md` from 7BcQdtRA3Tc. The bundles still on
# disk (776 directories, 767 meta.json) name 50 distinct note paths, 44 of which
# are present — those six are the gap, and the Obsidian Sync log is the only
# record that they existed.
#
# What killed them is the window between the write and the nightly
# `pre-flight … (unattributed dirty state)` sweep, which commits a fresh note
# within a day by way of a whole-tree `git add`. For that day the file is
# untracked, so whatever takes it away is the last word about it. Which routes can and
# cannot is recorded once in the Vault durability block of
# `scripts/youtube_channel_monitor.py`; #4939 deleted the guardian-stash blame here.
#
# The boundary is python → bash → the git index, and the claim is about what a
# later reader finds in history, so every test here runs the real
# `scripts/util/vault-commit.sh` against a real fixture repo and reads the answer
# back with `git ls-files` and `git log` — the route
# tests/test_vault_commit_attribution.py takes for the same reason. A test that
# asserted this module *called* something would still pass if the commit staged
# the wrong path, carried the wrong subject, or swept the whole tree under the
# enricher's name (#1070).


def _git_vault(repo, *args):
    proc = subprocess.run(("git", "-C", str(repo), *args),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc.stdout


def _vault_rel(repo, path):
    return str(Path(path).resolve().relative_to(Path(repo).resolve()))


def _vault_tracked(repo, path):
    """Clause 1's own instrument: `git ls-files --error-unmatch <path>`."""
    return subprocess.run(
        ("git", "-C", str(repo), "ls-files", "--error-unmatch", _vault_rel(repo, path)),
        capture_output=True, text=True).returncode == 0


def _vault_history(repo, path):
    """Subjects of every commit touching `path`, newest first."""
    return [line for line in _git_vault(
        repo, "log", "--format=%s", "--", _vault_rel(repo, path)).splitlines() if line]


def _commit_touched(repo, sha="HEAD"):
    return [line for line in _git_vault(
        repo, "show", "--name-only", "--pretty=format:", sha).splitlines() if line]


@pytest.fixture
def vault_repo(tmp_path):
    """The vault as a real repo on `main`, holding the module's note roots.

    `_sandbox` already points `VAULT_GH_DIR`, `VAULT_PAPER_DIR` and `VAULT_YT_DIR`
    under `tmp_path/vault`, so making that directory the repo puts every note two
    or three levels below the root exactly as `~/obsidian` does — and
    `vault_repo_root` has to walk up to find it, which is the production path.
    `-b main` because the wrapper force-checks-out `main` (#341); on a `master`
    fixture the test would be exercising the checkout, not the commit.
    """
    repo = tmp_path / "vault"
    repo.mkdir(parents=True, exist_ok=True)
    _git_vault(repo, "init", "-q", "-b", "main", ".")
    _git_vault(repo, "config", "user.email", "alan@example.com")
    _git_vault(repo, "config", "user.name", "alansrobotlab")
    (repo / "seed.md").write_text("committed before the run\n", encoding="utf-8")
    _git_vault(repo, "add", "-A")
    _git_vault(repo, "commit", "-qm", "base")
    return repo


_REAL_RUN = subprocess.run


def _stub_clone(monkeypatch):
    """Replace only the two legs of `clone_and_note` that reach outside the box:
    the `git clone` of the upstream repo and the LLM summary. The vault commit is
    left real — that is what is under test — so everything that is not a clone is
    handed to the real `subprocess.run`.
    """
    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "clone" in cmd:
            dest = Path(str(cmd[-1]))
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "README.md").write_text("# harness\n\nA harness for the talk.\n",
                                            encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return _REAL_RUN(cmd, *args, **kwargs)

    monkeypatch.setattr(M.subprocess, "run", fake_run)
    monkeypatch.setattr(M, "call_llm", lambda *a, **k: "acme/harness is a test harness.")
    M.ensure_dirs()


def _paper_row(arxiv_id="2601.18734", video_id="7BcQdtRA3Tc"):
    title = "Modular: Multi-Modal Reasoning"
    M.ensure_dirs()
    return {"arxiv_id": arxiv_id, "title": title, "summary": "An abstract.",
            "authors": ["A. Author"], "published": "2026-01-27",
            "note_path": M.target_paper_note(arxiv_id, title),
            "videos": [{"channel": "discover-ai", "channel_name": "Discover AI",
                        "video_id": video_id, "title": "A talk",
                        "published": "2026-10-21", "note": "note.md"}]}


def _github_note(monkeypatch):
    _stub_clone(monkeypatch)
    return Path(M.clone_and_note("https://github.com/acme/harness")["note_path"])


def _video_note(monkeypatch):
    monkeypatch.setattr(M, "fetch_video_metadata", lambda vid: {
        "title": "Six Notes That Vanished", "upload_date": "20261021",
        "channel": "Discover AI", "description": ""})
    monkeypatch.setattr(M, "fetch_transcript", lambda vid: ("the talk " * 400, None))
    monkeypatch.setattr(M, "generate_knowledge_note", lambda *a, **k: None)
    M.ensure_dirs()
    return Path(M.process_video("oAtwkQg4ijI", "Six Notes That Vanished", "2026-10-21"))


def _paper_stub_note(monkeypatch):
    row = _paper_row()
    M.write_paper_stub(row)
    return Path(row["note_path"])


def _generic_paper_note(monkeypatch):
    html = (b"<html><head><title>Modular Modular</title>"
            b'<meta name="description" content="A paper about modular.">'
            b"</head><body>body</body></html>")

    class _FakeRequest:
        @staticmethod
        def Request(url, headers=None):
            return url

        @staticmethod
        def urlopen(req, timeout=30):
            return type("Resp", (), {"read": lambda self: html})()

    monkeypatch.setattr(M, "request", _FakeRequest)
    M.ensure_dirs()
    return Path(M.fetch_generic_paper(
        "https://www.modular.com/research/modular")["note_path"])


#: Every place an enrichment run writes a note into the vault. All four are
#: covered: the three the item names, plus `fetch_generic_paper`, which the item
#: does not name and which writes under `knowledge/papers/` the same untracked way.
_WRITE_SITES = {
    "clone_and_note": _github_note,
    "process_video": _video_note,
    "write_paper_stub": _paper_stub_note,
    "fetch_generic_paper": _generic_paper_note,
}

#: The identity each site's commit subject has to carry: owner/repo for the
#: GitHub note, the video id for the video note and for the paper stub that cites
#: it, the note stem for a paper fetched by URL.
_SITE_IDENTITIES = {
    "clone_and_note": "acme/harness",
    "process_video": "oAtwkQg4ijI",
    "write_paper_stub": "7BcQdtRA3Tc",
    "fetch_generic_paper": "modular-modular",
}


def test_a_github_note_is_tracked_the_moment_clone_and_note_returns(vault_repo, monkeypatch):
    """#4015 clause 1: the note is `git ls-files --error-unmatch`-clean on return.

    Before this change the call ended at `open(note_path, "w")` and a return, so
    the file sat untracked until the nightly sweep reached it — the window through
    which the six notes were lost.
    """
    note = _github_note(monkeypatch)
    assert note.is_file()
    assert _vault_tracked(vault_repo, note), (
        f"{_vault_rel(vault_repo, note)} is on disk but not in git: while it is "
        "untracked the sync client can take it on a remote-side deletion, and nothing "
        "can restore it, because it has no history to restore from")
    assert _vault_history(vault_repo, note), "tracked with no commit behind it"


@pytest.mark.parametrize("site", sorted(_WRITE_SITES))
def test_every_write_site_leaves_its_note_in_the_vault_history(vault_repo, monkeypatch, site):
    """#4015 clause 2: the same holds at each of the write sites, not just GitHub.

    One hole was enough to lose six notes, so the claim is per site.
    """
    note = _WRITE_SITES[site](monkeypatch)
    assert note.is_file(), f"{site} returned a path that was never written"
    assert _vault_tracked(vault_repo, note), (
        f"{site} wrote {_vault_rel(vault_repo, note)} and left it untracked")
    assert _vault_history(vault_repo, note)


@pytest.mark.parametrize("site", sorted(_WRITE_SITES))
def test_one_commit_per_note_names_what_the_note_is_about(vault_repo, monkeypatch, site):
    """#4015 clause 3: one revertable commit, subject carrying the note's identity.

    A reader who finds the note has to be able to say which video or repository
    produced it and undo just that — which is what a sweep commit under
    `pre-flight … (unattributed dirty state)` cannot offer (#1070).
    """
    note = _WRITE_SITES[site](monkeypatch)
    subjects = _vault_history(vault_repo, note)
    assert len(subjects) == 1, f"expected one commit naming the note, got {subjects}"
    assert subjects[0].startswith(M.NOTE_COMMIT_TAG)
    assert _SITE_IDENTITIES[site] in subjects[0]
    assert _commit_touched(vault_repo) == [_vault_rel(vault_repo, note)], (
        "the commit carried more than the note this call wrote: a path-scoped "
        "door is what keeps another writer's dirty state out of this subject")


def test_a_nightly_re_run_writes_the_same_note_but_creates_no_commit(vault_repo, monkeypatch):
    """#4015 clause 4: bytes matching HEAD means no new commit.

    `--fetch` re-stubs a paper's abstract on every pass it revisits a video, so
    without this the vault log would gain an empty commit per note per night and
    `git log` would stop being the record of note changes.
    """
    row = _paper_row()
    note = Path(row["note_path"])
    M.write_paper_stub(row)
    first = _vault_history(vault_repo, note)
    assert len(first) == 1
    for _ in range(2):
        M.write_paper_stub(row)
    assert _vault_history(vault_repo, note) == first
    assert _git_vault(vault_repo, "log", "--format=%s").splitlines() == [
        first[0], "base"], "a nightly pass must not add commits it did not earn"
    assert _git_vault(vault_repo, "status", "--porcelain").strip() == ""
    assert M.NOTE_COMMIT_FAILURES == [], "nothing failed, so nothing is owed a record"


def _stub_bundle_io(monkeypatch, transcript):
    """The I/O around a real `build_bundle`, leaving `clone_and_note` real.

    `_stub_fetchers` two tests up replaces `clone_and_note` outright; the failure
    under test happens inside it, so this one stubs only the network legs.
    """
    monkeypatch.setattr(
        M, "_fetch_text",
        lambda url, timeout=6: (_ for _ in ()).throw(OSError("no network in tests")))
    monkeypatch.setattr(M, "fetch_video_metadata", lambda vid: {
        "title": "Six Notes That Vanished", "upload_date": "20261021",
        "channel": "Discover AI", "description": "see https://github.com/acme/harness"})
    monkeypatch.setattr(M, "fetch_transcript", lambda vid: (transcript, None))
    monkeypatch.setattr(M, "fetch_generic_paper", lambda u: None)
    monkeypatch.setattr(M, "_arxiv_query", lambda params: [])
    _stub_clone(monkeypatch)


_BUNDLE_TRANSCRIPT = "see https://github.com/acme/harness " + "the talk " * 400


def test_a_vault_with_no_git_still_publishes_the_bundle_and_says_so(monkeypatch):
    """#4015 clause 5, shape one: git is not there to be asked.

    The note is still on disk and the bundle is still published — a missing
    history is a degradation, and an abort would cost the video and the digest
    session that reads the bundle.
    """
    _stub_bundle_io(monkeypatch, _BUNDLE_TRANSCRIPT)
    meta, err = M.build_bundle("vidnogit", "Six Notes That Vanished", "20261021")
    assert err is None and meta is not None
    assert Path(meta["meta_path"]).is_file()
    note = Path(M.VAULT_GH_DIR) / "acme-harness.md"
    assert note.is_file(), "the commit failing must not stop the note being written"
    failures = meta["note_commit_failures"]
    assert [f["note_path"] for f in failures] == [str(note)]
    assert "no git repository" in failures[0]["error"]
    assert failures[0]["subject"] == f"{M.NOTE_COMMIT_TAG}: github acme/harness"
    assert M.NOTE_COMMIT_FAILURES == [], "the record went into the bundle, not the next one"


def test_a_refusing_hook_costs_the_commit_but_not_the_bundle(vault_repo, monkeypatch):
    """#4015 clause 5, shape two: git answers and refuses.

    A frozen vault, a hook that rejects, a rung that drops the path — the wrapper
    exits non-zero and says why. That reason belongs in the bundle, because it is
    the only place a later reader learns the note has no history yet.
    """
    hook = vault_repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'vault is frozen' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    _stub_bundle_io(monkeypatch, _BUNDLE_TRANSCRIPT)
    meta, err = M.build_bundle("vidhook", "Six Notes That Vanished", "20261021")
    assert err is None and meta is not None
    assert Path(meta["meta_path"]).is_file()
    failures = meta["note_commit_failures"]
    assert [f["note_path"] for f in failures] == [
        str(Path(M.VAULT_GH_DIR) / "acme-harness.md")]
    assert "vault is frozen" in failures[0]["error"]
    assert _git_vault(vault_repo, "log", "--format=%s").splitlines() == ["base"], (
        "a refused commit must leave the vault where it was")


# ---------------------------------------------------------------------------

# ── #4837: the keyframe / on-screen-text leg is removed ───────────────────────
#
# #4627 measured the leg against the transcript-only arm on seven real bundles and
# ruled it out on a loss — contamination 57 vs 0, missing_or_unverifiable 202 vs 196,
# +25 prompt tokens per bundle — and its alternative ('bound it instead') was
# withdrawn the same turn by #4643. What kept the ruling from being finished was the
# write side: the leg's sidecar was named `onscreen.jsonl`, the exact name the digest
# read, so one manual `--frames` run re-created a sidecar and re-armed the prompt
# field #4823's rename had just disarmed — and the vision call it drove ran pre-turn,
# where no capability envelope or egress row covers it. These nodes pin the removal.

#: Everything the leg put on the module: its ffmpeg boundary, its frame and OCR
#: stages, its sweep, and the state guard those two CLI arms alone needed. `main`,
#: `build_bundle` and the transcript path are the monitor's own and must stay.
LEG_ATTRS = (
    "MEDIA_DIR", "MEDIA_KEEP", "FFMPEG", "FFPROBE", "FRAME_DIRNAME", "FRAME_MANIFEST",
    "MAX_FRAMES_PER_VIDEO", "FRAME_RESOLUTION_CAP", "FRAME_SAMPLE_SECONDS",
    "SCENE_THRESHOLD", "MEDIA_FETCH_TIMEOUT", "FFPROBE_TIMEOUT", "FRAME_FETCH_TIMEOUT",
    "_FFMPEG_VERSION_RE", "probe_media", "probe_duration", "probe_scene_changes",
    "sample_frame_timestamps", "ffmpeg_version", "media_target", "fetch_media",
    "extract_frames", "write_frame_manifest", "frames_block", "run_frame_stage",
    "run_onscreen_leg", "run_frames", "run_frames_all", "list_bundles",
    "SWEEP_RESOLUTION_CAPS", "SWEEP_STRATEGIES", "SWEEP_ARTIFACT_STEM", "_probe_no_cuts",
    "frame_sweep_root", "_sidecar_literals", "run_frame_sweep", "write_sweep_artifact",
    "_state_file_bytes",
)


def test_the_monitor_exposes_no_frame_or_ocr_stage():
    """The CLI's half of the leg is unreachable because the names are gone.

    Asserted as attributes on the imported module rather than as line numbers, so a
    re-added stage fails here even if it lands somewhere else in the file. The
    constants are in the list on purpose: `MAX_FRAMES_PER_VIDEO` was the token-budget
    cap, and a surviving constant is how a stage comes back one commit at a time. The
    source text is scanned too — `onscreen` anywhere in 2,900 lines is a reader's
    invitation to restore the leg, and `--frames` is a flag a shell history still
    holds.
    """
    for name in LEG_ATTRS:
        assert not hasattr(M, name), f"the leg's {name} is still on the monitor"
    src = SCRIPT.read_text(encoding="utf-8")
    assert "onscreen" not in src.lower(), "the monitor still names the leg's sidecar"
    assert "--frames" not in src, "a --frames flag is still advertised somewhere"
    assert "ffmpeg" not in src, "the leg's ffmpeg boundary is still in the file"


def test_every_frames_flag_is_rejected_by_the_parser(capsys):
    """`--frames=vidX` and its siblings exit 2 as unrecognised, before any work.

    The process boundary is the point: a person who ran this command last month has
    it in their shell history, and the failure they must get is argparse refusing the
    flag — not a silent success that re-creates the sidecar the digest reads. Code 2
    is argparse's usage error, and the flag's own name must be in the message so the
    operator learns which flag went away rather than guessing from a usage dump.
    """
    for argv in (["--frames=vidX"], ["--frames-only"], ["--frames-sweep=vidX"],
                 ["--sweep-out", "/tmp/arms"], ["--sweep-caps=720"], ["--sweep-seconds=30"]):
        with pytest.raises(SystemExit) as excinfo:
            _run_cli(argv)
        assert excinfo.value.code == 2, (argv, excinfo.value.code)
        err = capsys.readouterr().err
        assert argv[0].split("=")[0] in err, (argv, err)


def test_the_bundles_the_leg_wrote_are_now_data_the_monitor_never_reads():
    """Nothing in this module opens `frames.jsonl`, a `frames/` dir or a sidecar.

    14 bundles still hold an `onscreen.jsonl.measured-off` sidecar (renamed by #4823)
    and a `frames/` directory from the leg's runs, and #4837 leaves all of them in
    place — deleting a person's data is not this round's call. What it does have to
    guarantee is that the leftover is inert: the names the leg published are not read
    by any surviving code path, so the decision to keep or delete them stays open
    without a slow path waiting on it.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    for name in ("frames.jsonl", "frames/", ".measured-off", "frames_dir"):
        assert name not in src, f"the monitor still refers to {name!r}"
