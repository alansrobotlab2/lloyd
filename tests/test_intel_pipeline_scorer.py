"""Backlog #570 — the intelligence pipeline must have a real scorer.

Found by autonomy task #30 on 2026-09-09 and confirmed at triage on 2026-09-11:
`stage2_score()` derived relevance from `max_weight * 10` with every weight
hardcoded to 1.0, so the 1-10 scale was mathematically binary — measured
{1:68,10:13} / {1:90,10:13} / {1:16,10:5} over three days. `stage1_filter()`
kept any item carrying `source_tags`, which both scanners attach to every item,
so it passed 103/103. The vault writer had no relevance floor, which is how
`knowledge/feeds/youtube-uncategorized.md` reached 2,545 sections of 1/10 noise.
The GitHub scanner had no token and no 403 branch, so a rate limit printed an
error and yielded 0 items — identical in the run report to a quiet day.

Each test pins one acceptance clause. Nothing here touches the real vault or
`_pipeline`: every module holds its paths as module-level names resolved from
`Path.home()` at import, so the subprocess tests redirect HOME and
`redirect_paths` rebinds the in-process ones.

Two assertions were tightened after the promotion review of SM_20260911_132720:
a call site is proven by the request it puts on the wire, not by grepping the
module's text (a docstring satisfies a grep), and a fallback assertion names the
number it expects instead of a range it could never leave.

Note on the `^## ` counters: `write_item_to_vault` appends one `## <date>` block
*per item*, which is why the noise file reached 2,545 sections in ~5 months and
why counting those headings is the clause's growth measure.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INTEL_DIR = REPO_ROOT / "scripts" / "intel-pipeline"
if str(INTEL_DIR) not in sys.path:
    sys.path.insert(0, str(INTEL_DIR))

from intel_pipeline import _paths as paths_mod  # noqa: E402
from intel_pipeline import body as body_mod  # noqa: E402
from intel_pipeline import models as models_mod  # noqa: E402
from intel_pipeline import profile as profile_mod  # noqa: E402
from intel_pipeline import scoring as scoring_mod  # noqa: E402
from intel_pipeline import state as state_mod  # noqa: E402
from intel_pipeline import vault_writer as vw_mod  # noqa: E402
from intel_pipeline.models import (FeedItem, ScoredItem,  # noqa: E402
                                  stores_no_body)
from intel_pipeline.scanners import github_scanner as gh_mod  # noqa: E402
from intel_pipeline.scanners import youtube_scanner as yt_mod  # noqa: E402
from tests._live_data import require_live_data  # noqa: E402

# Keyword fallback for a topic at weight 0.9: int(round(0.9 * 10)). Tests name
# this number so "the model was consulted" and "the model was ignored" cannot
# both satisfy the same assertion.
KW_SCORE_09 = 9

#: `gh_mod.gh_cli` as shipped, so a test that wants the real discovery-plus-subprocess
#: arm can reopen it over the closed state `redirect_paths` installs below.
_REAL_GH_CLI = gh_mod.gh_cli


def _gh_credential_absent(monkeypatch):
    """Close the scanner's third token arm: no `gh` reachable at all.

    Since #3981 `load_github_token()` falls back to `gh auth token`, and this box has a
    `gh` signed in as `alansrobotlab2`, reachable through PATH or through the mise shim
    under `$HOME`. Left open, that real credential would decide these tests: the
    no-header test below asserts an `Authorization` header is ABSENT, and every
    `gh auth token` call would be a live read of the user's keyring from inside the
    suite. Stubbing the one discovery function closes the whole arm — `_gh_token("")`
    short-circuits, so no subprocess spawns anywhere.
    """
    monkeypatch.setattr(gh_mod, "gh_cli", lambda home=None: "")


@pytest.fixture
def redirect_paths(tmp_path, monkeypatch):
    """Point every package module at tmp_path instead of the live vault/_pipeline.

    `_paths` derives from Path.home() at import time and each module imported the
    result by name, so rebinding the per-module names is what actually moves them.

    The fixture is also the suite's "this box carries no GitHub credential" state:
    `GITHUB_TOKEN` deleted, `CONFIG_PATH` pointed at a file that does not exist, and
    the `gh` arm closed. #3981 added the third arm, so a fixture that closed only the
    first two would have every token test downstream reading the real keyring.
    """
    vault = tmp_path / "obsidian"
    feeds = tmp_path / "lloyd" / "_pipeline" / "vault-derived" / "memory" / "feeds"
    (feeds / "raw").mkdir(parents=True)
    (vault / "knowledge").mkdir(parents=True)

    monkeypatch.setattr(state_mod, "RAW_DIR", feeds / "raw")
    monkeypatch.setattr(state_mod, "STATE_FILE", feeds / "scanner-state.json")
    monkeypatch.setattr(vw_mod, "SCORED_FEEDS_DIR", feeds)
    monkeypatch.setattr(vw_mod, "VAULT_WRITTEN_STATE", feeds / "vault-written.json")
    monkeypatch.setattr(vw_mod, "KNOWLEDGE_DIR", vault / "knowledge")
    monkeypatch.setattr(vw_mod, "VAULT_ROOT", vault)
    monkeypatch.setattr(profile_mod, "PROFILE_FILE", vault / "interests.md")
    # The grade store (#2139) is written by every pass that grades something, so an
    # un-moved `scoring.GRADE_STORE` would have the suite appending real rows into
    # the live …/memory/feeds/grades.jsonl on every run.
    monkeypatch.setattr(scoring_mod, "GRADE_STORE", feeds / "grades.jsonl")
    monkeypatch.delenv("INTEL_DISABLE_LLM", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(gh_mod, "CONFIG_PATH", tmp_path / "absent-github-config.yml")
    _gh_credential_absent(monkeypatch)
    return tmp_path


def _fake_gh_cli(monkeypatch, tmp_path, *, prints, exit_code=0, on_path=True):
    """Put a fixture `gh` where the scanner's real discovery will find it.

    This is the seam #3981 opened: `load_github_token()` now shells out, so the test
    that proves it must cross that boundary for real — a real executable file, a real
    `subprocess.run`, a real stdout — rather than a stubbed return value that would
    pass even if the scanner never called anything. PATH and HOME are both pinned to
    `tmp_path` so the box's own `gh` and its own mise shim cannot answer instead.

    `exit_code` is how the not-logged-in case is expressed (GitHub CLI exits 1 and
    prints nothing); `on_path=False` puts the fixture under
    `$HOME/.local/share/mise/shims/` instead, which is where it lives on a box whose
    PATH has been stripped — the gate's own `tests` rung condition.
    """
    home = tmp_path / "gh-home"
    home.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "bin" / "gh" if on_path else home / gh_mod.GH_CLI_HOME_PATH
    script.parent.mkdir(parents=True, exist_ok=True)
    if not on_path:
        (tmp_path / "empty-bin").mkdir(parents=True, exist_ok=True)
    lines = ["#!/bin/sh", 'if [ "$1" = auth ] && [ "$2" = token ]; then']
    if prints:
        lines.append("  printf '%s\\n' '" + prints + "'")
    lines += [f"  exit {exit_code}", "fi", "exit 0"]
    script.write_text("\n".join(lines) + "\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin") if on_path
                       else str(tmp_path / "empty-bin"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(gh_mod, "gh_cli", _REAL_GH_CLI)
    return script


# A profile in the shape the loader is supposed to read. Weights sit deliberately
# on both sides of the 0.3 stage-2 threshold (0.2 below; 0.4 and 0.9 above),
# because that band is a decision rather than a switch — and interests.md ships no
# weights at all, so this fixture is the only place the band exists to test.
PROFILE_MD = """---
title: Interests
---
# Interests

## Robotics
**Weight:** 0.7
**Projects:** Alfie
humanoid, actuator, gripper

## AI & LLMs
**Weight:** 0.9
**Projects:** Lloyd
**Keywords:** agent, llm, mcp, vllm

## Wearables
**Weight:** 0.2
**Keywords:** imu, wrist

## Flight controllers
**Weight:** 0.4
**Keywords:** px4, betaflight
"""

TOPIC_WEIGHTS = {"robotics": 0.7, "ai-llms": 0.9, "wearables": 0.2,
                 "flight-controllers": 0.4}


def _profile(tmp_path):
    (tmp_path / "obsidian" / "interests.md").write_text(PROFILE_MD)
    return profile_mod.load_profile()


def _item(item_id="i1", source="youtube", title="", summary="", tags=(),
          gate_description=""):
    return FeedItem(
        id=item_id,
        source=source,
        title=title,
        url=f"https://example.com/{item_id}",
        summary=summary,
        discovered_at="2026-09-11T00:00:00Z",
        authors=[],
        source_tags=list(tags),
        # What the feed served before the strip, which is the stage-1 gate's text and
        # nothing else (#2241). "" is every row written by a scanner that stores no
        # such text — the GitHub shape, and every YouTube row on disk before #2241.
        gate_description=gate_description,
    )


class RecordingLLM:
    """Stand-in for the local model. Records every prompt it was asked to score."""

    def __init__(self, relevance=6, projects=("Lloyd",), category="ai-llms"):
        self.relevance = relevance
        self.projects = list(projects)
        self.category = category
        self.asked = []

    def __call__(self, prompt):
        self.asked.append(prompt)
        return json.dumps({
            "relevance": self.relevance,
            "urgency": "morning",
            "why": "Directly relevant to the agent-architecture thread",
            "projects": self.projects,
            "category": self.category,
        })


def _reply(**fields):
    return lambda prompt: json.dumps(fields)


class FakeResponse:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# --- clause 1: the scorer really calls the model, and only above 0.3 ---------

def test_call_local_llm_posts_to_the_local_chat_completions_endpoint(monkeypatch):
    """The call site is proven by the request it puts on the wire.

    #570's own check is a grep over scoring.py, and a grep is exactly what a
    docstring can fake — so this asserts URL, method, payload and reply handling.
    """
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["body"] = json.loads(req.data.decode())
        seen["timeout"] = timeout
        return FakeResponse({"choices": [{"message": {"content": '{"relevance": 5}'}}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    out = scoring_mod.call_local_llm("grade this item")

    assert out == '{"relevance": 5}'
    assert seen["method"] == "POST"
    assert "/v1/chat/completions" in seen["url"]
    assert "localhost" in seen["url"], "the scorer must aim at the local engine"
    assert seen["body"]["model"], "no model named means no model answers"
    assert seen["body"]["messages"][1]["content"] == "grade this item"
    assert seen["timeout"] == scoring_mod.LLM_TIMEOUT_SECONDS


def test_the_relevance_grade_is_greedy_and_seeded(monkeypatch):
    """#1232: `RELEVANCE_FLOOR` makes this integer a keep/drop, and at
    temperature 0.2 with no seed one item scored 8 in one run and 6 in the
    next. The body on the wire is what decides, so the body is asserted."""
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["body"] = json.loads(req.data.decode())
        return FakeResponse({"choices": [{"message": {"content": '{"relevance": 5}'}}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    scoring_mod.call_local_llm("grade this item")
    assert seen["body"]["temperature"] == 0
    assert "seed" in seen["body"] and isinstance(seen["body"]["seed"], int)


def test_call_local_llm_raises_on_an_empty_reply(monkeypatch):
    """A silent model must not read as a quiet day — that is defect 5's shape."""
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, timeout=None: FakeResponse(
            {"choices": [{"message": {"content": "   "}}]}))

    with pytest.raises(RuntimeError):
        scoring_mod.call_local_llm("grade this")


def test_call_local_llm_raises_when_the_endpoint_is_down(monkeypatch):
    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)

    with pytest.raises(urllib.error.URLError):
        scoring_mod.call_local_llm("grade this")


# Recorded from a real POST to the live engine at :8096 on 2026-09-11T14:31Z
# while verifying this item, not written by hand. The *keys* are the live
# response's keys verbatim; only the two large arrays (`prompt_token_ids`,
# `metrics`) are shortened, since a client that reads `content` must be
# indifferent to their size. This fixture exists because the seam a promotion
# review named is exactly this one: a hand-built
# `{"choices":[{"message":{"content": ...}}]}` stub cannot fail on anything the
# engine actually sends — a `reasoning`/`annotations`/`audio`/`function_call`/
# `refusal` set sitting beside `content`, a `routed_experts`/`stop_reason`/
# `token_ids` set beside `message`, an echoed model name
# (`Qwen3.8-Flash-Next-nvfp4`) that is *not* the `"primary"` the request asked
# for, and content that is JSON padded with newlines rather than a bare object.
_LIVE_REPLY = {
    "id": "cmpl-abc123",
    "object": "chat.completion",
    "created": 1789137060,
    "model": "Qwen3.8-Flash-Next-nvfp4",
    "choices": [{
        "index": 0,
        "message": {
            "role": "assistant",
            "content": '{\n  "relevance": 10,\n  "why": "Speculative decoding is '
                       'a critical optimization technique for vLLM to significantly '
                       'reduce inference latency.",\n  "projects": [],\n  '
                       '"category": "llm-optimization"\n}',
            "refusal": None,
            "annotations": None,
            "audio": None,
            "function_call": None,
            "reasoning": None,
        },
        "logprobs": None,
        "finish_reason": "stop",
        "stop_reason": None,
        "token_ids": None,
        "routed_experts": None,
    }],
    "usage": {"prompt_tokens": 64, "total_tokens": 120, "completion_tokens": 56,
              "prompt_tokens_details": {"cached_tokens": 0,
                                        "created_cache_tokens": 0,
                                        "multimodal_tokens": None},
              "completion_tokens_details": {"reasoning_tokens": 0}},
    "system_fingerprint": "fp_local",
    "service_tier": "default",
    "prompt_logprobs": None,
    "prompt_text": "",
    "prompt_token_ids": [0] * 64,
    "kv_transfer_params": None,
    "ec_transfer_params": None,
    "metrics": {},
}


def test_call_local_llm_reads_the_reply_the_live_engine_actually_sends(monkeypatch):
    """The seam: parse the recorded live reply, not a stub's idealisation of it.

    The two ways this could break in production both read as a quiet day — the
    reply's `content` living somewhere else, or the engine's own keys confusing
    the reader — so the assertion runs the reply through the same two helpers
    `stage2_score` uses and demands the grade come out the other side.
    """
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, timeout=None: FakeResponse(_LIVE_REPLY))

    content = scoring_mod.call_local_llm("grade this item")

    graded = scoring_mod._parse_score_json(content)
    assert graded is not None, "the live reply's content is not parseable as a grade"
    assert scoring_mod._clamp_relevance(graded.get("relevance")) == 10
    assert graded["category"] == "llm-optimization"


def test_an_engine_that_answers_without_a_grade_is_reported_and_not_mistaken_for_a_quiet_day(
        redirect_paths, capsys):
    """The failure mode the reply-shape seam above guards: the engine answers, but
    with prose instead of a grade. `stage2_score` then keeps the keyword score —
    which is only honest if the run says out loud that the model judged nothing.
    Asserted through `run_scoring_pipeline`, because that line is the run output."""
    profile = _profile(redirect_paths)

    def rambles(prompt):
        return "I'd be happy to help with that request."

    scored = scoring_mod.run_scoring_pipeline(
        [_item(title="vllm inference", summary="vllm")], profile, llm_call=rambles)

    out = capsys.readouterr().out
    assert scored[0].relevance == KW_SCORE_09, "a wasted call must not lose the item"
    assert "LLM scored 0 of 1" in out, (
        "the run must report grades, not calls made\n" + out)
    assert "WARNING" in out and "keyword-only" in out, (
        "a model that graded nothing must be named, not averaged into a quiet day\n" + out)


def test_stage2_score_requests_the_model_above_the_threshold(redirect_paths):
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=7)
    item = _item(title="A vllm inference note", summary="about vllm inference")

    scored = scoring_mod.stage2_score([item], profile, llm_call=llm)

    assert len(llm.asked) == 1, "keyword score above 0.3 must consult the model"
    assert scored[0].relevance == 7, "the model's grade is the relevance, not the keyword 9"
    assert scored[0].category == "ai-llms"
    assert scored[0].projects == ["Lloyd"], "the model's project match must survive"
    assert "vllm" in llm.asked[0], "the prompt must carry the item, not just a greeting"


def test_stage2_score_skips_the_model_in_the_band_below_the_threshold(redirect_paths):
    """0.2 is a keyword match under the threshold — the band that exists only
    because the loader now reads weights (interests.md ships none)."""
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=9)
    item = _item(title="A new imu for the wrist rig",
                 summary="imu drift calibration")

    scored = scoring_mod.stage2_score([item], profile, llm_call=llm)

    # The score is taken on the same string stage2_score scores, not on a
    # paraphrase of it — otherwise this asserts a property of a string the item
    # under test does not carry.
    assert profile_mod.keyword_score(f"{item.title} {item.summary}", profile) == 0.2
    assert llm.asked == [], "0.2 is a match but under the 0.3 threshold"
    assert scored[0].relevance == 2, "int(round(0.2 * 10)), not a model's 9"


def test_stage2_score_asks_at_the_low_end_of_the_band(redirect_paths):
    """The other side of the same line: 0.4 clears it, and only a weight makes
    this distinguishable from the 0.2 case above."""
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=3)
    item = _item(title="px4 rates loop rework", summary="betaflight comparison")

    scored = scoring_mod.stage2_score([item], profile, llm_call=llm)

    assert len(llm.asked) == 1
    assert scored[0].relevance == 3


def test_stage2_score_skips_the_model_on_no_keyword_match(redirect_paths):
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=9)
    item = _item(title="Why green rebar?", summary="concrete reinforcement")

    scored = scoring_mod.stage2_score([item], profile, llm_call=llm)

    assert llm.asked == [], "a non-match must not spend a model call"
    assert scored[0].relevance == 1


def test_stage2_score_falls_back_to_the_keyword_score_on_garbage(redirect_paths):
    """A rambling model degrades to a named number, not to an arbitrary one."""
    profile = _profile(redirect_paths)
    item = _item(title="A vllm inference note", summary="vllm")

    scored = scoring_mod.stage2_score([item], profile,
                                      llm_call=lambda p: "not json at all")

    assert scored[0].relevance == KW_SCORE_09
    assert "vllm" in scored[0].why


def test_stage2_score_falls_back_when_the_model_call_raises(redirect_paths):
    """Model down is not a day with nothing in it: items keep their keyword score."""
    profile = _profile(redirect_paths)

    def boom(prompt):
        raise urllib.error.URLError("connection refused")

    scored = scoring_mod.stage2_score([_item(title="vllm", summary="vllm")],
                                      profile, llm_call=boom)

    assert scored[0].relevance == KW_SCORE_09


def test_stage2_score_rejects_an_out_of_range_grade_instead_of_clamping_it(redirect_paths):
    """97 is a failed grade. Clamping it to 10 would print a confident 10/10 for a
    reply the parser never validated, so the expected value is the keyword score."""
    profile = _profile(redirect_paths)

    scored = scoring_mod.stage2_score(
        [_item(title="vllm", summary="vllm")], profile, llm_call=_reply(relevance=97))

    assert scored[0].relevance == KW_SCORE_09, "an out-of-range grade must not clamp to 10"


def test_stage2_score_keeps_profile_projects_when_the_model_omits_them(redirect_paths):
    profile = _profile(redirect_paths)
    item = _item(title="Alfie wrist firmware", summary="vllm")

    scored = scoring_mod.stage2_score([item], profile, llm_call=_reply(relevance=5))

    assert scored[0].projects == ["Alfie"]


def test_stage2_score_stops_calling_the_model_past_its_budget(redirect_paths):
    """LLM_MAX_CALLS exists because task #30 has a 1800 s timeout: items past the
    budget keep the keyword score rather than stalling the run."""
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=6)
    items = [_item(f"v{i}", title="vllm thing", summary="vllm") for i in range(5)]

    scored = scoring_mod.stage2_score(items, profile, llm_call=llm, max_llm_calls=2)

    assert len(llm.asked) == 2, "the budget is the point of the budget"
    assert [s.relevance for s in scored] == [6, 6, KW_SCORE_09, KW_SCORE_09, KW_SCORE_09]


def test_disabling_the_model_by_env_leaves_every_item_on_keyword_scores(redirect_paths, monkeypatch):
    """INTEL_DISABLE_LLM=1 is the escape hatch for a batch run with the engine
    offline; it must reach the decision, not merely the client."""
    profile = _profile(redirect_paths)
    monkeypatch.setenv("INTEL_DISABLE_LLM", "1")
    calls = []

    def spy(prompt):
        calls.append(prompt)
        return '{"relevance": 6}'

    monkeypatch.setattr(scoring_mod, "call_local_llm", spy)

    scored = scoring_mod.stage2_score([_item(title="vllm", summary="vllm")], profile)

    assert calls == []
    assert scored[0].relevance == KW_SCORE_09


def test_match_projects_matches_against_declared_projects(redirect_paths):
    """`match_projects()` could never return anything while `get_all_projects()`
    could only return [] — clause 3's downstream consequence."""
    profile = _profile(redirect_paths)
    projects = profile_mod.get_all_projects(profile)

    assert {"Alfie", "Lloyd"} <= set(projects)
    assert scoring_mod.match_projects(
        _item(title="Alfie wrist firmware", summary=""), projects) == ["Alfie"]


def test_run_scoring_pipeline_reports_how_many_items_the_model_saw(redirect_paths, capsys):
    profile = _profile(redirect_paths)
    items = [
        _item("hit", title="vllm thing", summary="vllm"),
        _item("miss", title="green rebar", summary="rebar"),
    ]

    scored = scoring_mod.run_scoring_pipeline(items, profile,
                                              llm_call=RecordingLLM(5))

    out = capsys.readouterr().out
    # The whole line, graded-then-calls: "LLM scored 1" alone is also printed by a
    # run that made one call and got no grade out of it.
    assert "LLM scored 1 of 1" in out, (
        "the run output must say how many items the model graded out of how many "
        "it was asked about\n" + out)
    assert [s.relevance for s in scored] == [5], (
        "only the keyword-matching item reaches stage 2, and it carries the "
        f"model's grade: {[s.relevance for s in scored]}")


# --- clause 2: relevance is graded, not binary ------------------------------

def test_graded_relevance_survives_the_day_file_round_trip(redirect_paths, tmp_path):
    """`intel-<date>.jsonl` must be able to hold a value between 2 and 9.

    The measured defect was a Counter of exactly {1, 10} across three days.
    """
    profile = _profile(redirect_paths)
    scored = scoring_mod.stage2_score(
        [_item(title="vllm inference", summary="vllm")], profile, llm_call=RecordingLLM(6))
    day = tmp_path / "intel-test-day.jsonl"
    day.write_text("\n".join(i.to_json() for i in scored) + "\n")

    rows = [json.loads(l) for l in day.read_text().splitlines() if l.strip()]

    assert {r["relevance"] for r in rows} == {6}, (
        f"the day file does not hold the grade the model returned: {rows}")


# --- clause 3: weights and projects are parsed ------------------------------

def test_load_profile_parses_weight_and_projects(redirect_paths):
    profile = _profile(redirect_paths)
    robotics = profile["topics"][0]

    assert robotics["weight"] == 0.7, "**Weight:** must be read, not hardcoded 1.0"
    assert robotics["projects"] == ["Alfie"]
    assert "Alfie" in profile_mod.get_all_projects(profile), (
        "get_all_projects returning only [] is what made match_projects() dead")
    assert "actuator" in robotics["keywords"], "keywords survive the field block"


def test_load_profile_reads_an_explicit_keywords_field(redirect_paths):
    profile = _profile(redirect_paths)

    assert profile["topics"][1]["weight"] == 0.9
    assert "mcp" in profile["topics"][1]["keywords"]


def test_load_profile_reads_every_weight(redirect_paths):
    """One weight is a coincidence; four straddling the threshold is the parse."""
    profile = _profile(redirect_paths)

    assert {t["name"]: t["weight"] for t in profile["topics"]} == TOPIC_WEIGHTS


def test_load_profile_defaults_when_no_fields_are_present(redirect_paths):
    path = redirect_paths / "obsidian" / "bare.md"
    path.write_text("## Robotics\nhumanoid, actuator\n")

    profile = profile_mod.load_profile(str(path))

    assert profile["topics"][0]["weight"] == 1.0, "an unweighted topic still counts"
    assert profile["topics"][0]["keywords"] == ["humanoid", "actuator"]
    assert profile["topics"][0]["projects"] == []


def test_field_lines_do_not_leak_into_keywords(redirect_paths):
    """A `**Weight:** 0.7` line kept as a keyword would displace a real one and
    match nothing."""
    profile = _profile(redirect_paths)

    assert not any("**" in kw or "weight" in kw.lower()
                   for kw in profile["all_keywords"])


def test_an_unparseable_weight_leaves_the_default(redirect_paths):
    path = redirect_paths / "obsidian" / "bad.md"
    path.write_text("## Robotics\n**Weight:** high\nhumanoid\n")

    profile = profile_mod.load_profile(str(path))

    assert profile["topics"][0]["weight"] == 1.0


# --- clause 4: stage1_filter actually filters -------------------------------

def test_stage1_filter_drops_repo_watch_items_that_match_no_keyword(redirect_paths):
    """The `or item.source_tags` escape passed every scanner item.

    Mirrors raw/2026-09-10.jsonl's shape: 103 items, 90 carrying source_tags with
    no keyword hit, 13 matching. The assertion is on *which* items survived, not
    how many the fixture built — a count of the test's own literals cannot fail.
    """
    profile = _profile(redirect_paths)
    watched = [_item(f"watch{i}", source="github", title=f"commit {i}",
                     summary="routine refactor", tags=["commit"]) for i in range(90)]
    matching = [_item(f"hit{i}", source="github", title="gripper PR",
                      summary="new gripper", tags=["pr"]) for i in range(13)]

    kept = scoring_mod.stage1_filter(watched + matching, profile)

    assert {i.id for i in kept} == {item.id for item in matching}, (
        "repo traffic alone is not an interest hit; kept "
        f"{sorted(i.id for i in kept if i.id.startswith('watch'))[:5]}")


def test_stage1_filter_keeps_a_matching_repo_item(redirect_paths):
    profile = _profile(redirect_paths)
    items = [_item("hit", source="github", title="gripper calibration",
                   summary="", tags=["commit"])]

    assert len(scoring_mod.stage1_filter(items, profile)) == 1


def test_stage1_filter_ignores_source_tags_entirely(redirect_paths):
    """Tags must not matter at all — that is the escape hatch being gone rather
    than merely narrowed."""
    profile = _profile(redirect_paths)
    tagged = _item("t", source="github", title="green rebar", summary="rebar",
                   tags=["commit"])
    untagged = _item("u", source="github", title="green rebar", summary="rebar")

    assert scoring_mod.stage1_filter([tagged, untagged], profile) == []


# --- clause 5: the writer refuses the noise floor ---------------------------

def _write_day(tmp_path, scored, day="2026-09-11"):
    (tmp_path / "lloyd" / "_pipeline" / "vault-derived" / "memory" / "feeds"
     / f"intel-{day}.jsonl").write_text(
         "\n".join(i.to_json() for i in scored) + "\n")
    return day


def _scored(item, relevance):
    return ScoredItem(**{**item.to_dict(), "relevance": relevance, "urgency": "low",
                         "why": "Matches: vllm", "projects": [],
                         "category": "ai-llms"})


def _sections(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text().splitlines() if line.startswith("## "))


def _entries(path: Path) -> int:
    """How many items a digest holds: one `### ` block each.

    Not `## `: since #3259 clause 1 a date heading belongs to the DAY and a whole day of
    writes shares one, so the heading count stopped being a proxy for items written. The
    `### ` block is what the writer emits once per item, which is what the two assertions
    that used `_sections` for this meant all along. `_sections` stays for the noise-file
    reading, whose subject really is how many `## ` sections that file has.
    """
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text().splitlines() if line.startswith("### "))


def _knowledge_entries(tmp_path) -> int:
    return sum(_entries(p) for p in (tmp_path / "obsidian" / "knowledge").rglob("*.md"))


def _uncategorized_sections(tmp_path):
    return _sections(tmp_path / "obsidian" / "knowledge" / "feeds"
                     / "youtube-uncategorized.md")


def _knowledge_sections(tmp_path):
    root = tmp_path / "obsidian" / "knowledge"
    return sum(_sections(p) for p in root.rglob("*.md"))


def test_write_all_to_vault_skips_items_below_the_floor(redirect_paths):
    """The clause's measure is the noise file's `^## ` count, unchanged.

    So the file has to exist first — counting zero sections in a file that was
    never created would reward absence instead of restraint. The live file holds
    2,545 such sections; one of them is enough to make "unchanged" mean something.
    """
    noise_file = (redirect_paths / "obsidian" / "knowledge" / "feeds"
                  / "youtube-uncategorized.md")
    noise_file.parent.mkdir(parents=True, exist_ok=True)
    noise_file.write_text("# YouTube\n\n## 2026-09-10\n\n### An older entry\n\n"
                          "[Link](https://example.com/older)\n\n---\n\n")
    before = _sections(noise_file)
    assert before == 1, "the file must exist before its count can be held"

    noise = [_scored(_item(f"n{i}", source="youtube",
                           title=f"AI Just Did the Impossible {i}",
                           summary="thumbnail bait"), 1) for i in range(20)]
    day = _write_day(redirect_paths, noise)

    written = vw_mod.write_all_to_vault(day)

    assert written == 0, "a rel=1-only day must write nothing"
    assert _sections(noise_file) == before, "the noise file grew anyway"


def test_write_all_to_vault_still_writes_items_at_or_above_the_floor(redirect_paths):
    """Guards the previous test against passing by never writing anything."""
    good = _scored(_item("g1", source="youtube", title="vllm speculative decoding",
                         summary="real content"), 6)
    day = _write_day(redirect_paths, [good])

    written = vw_mod.write_all_to_vault(day)

    assert written == 1
    assert _uncategorized_sections(redirect_paths) == 1


def test_write_all_to_vault_treats_the_floor_as_inclusive(redirect_paths):
    mixed = [_scored(_item("keep", source="youtube", title="vllm thing",
                           summary="vllm"), vw_mod.RELEVANCE_FLOOR),
             _scored(_item("drop", source="youtube", title="Why green rebar?",
                           summary="rebar"), vw_mod.RELEVANCE_FLOOR - 1)]
    day = _write_day(redirect_paths, mixed)

    written = vw_mod.write_all_to_vault(day)

    assert written == 1
    assert _knowledge_sections(redirect_paths) == 1


def test_writer_declares_its_floor_in_the_run_output(redirect_paths, capsys):
    noise = [_scored(_item("n1", source="youtube", title="Why green rebar?",
                           summary="rebar"), 1)]
    day = _write_day(redirect_paths, noise)

    vw_mod.write_all_to_vault(day)

    out = capsys.readouterr().out
    assert "below relevance floor" in out.lower()
    assert str(vw_mod.RELEVANCE_FLOOR) in out


def test_below_floor_refuses_an_unscored_item():
    """An item with no usable relevance is not evidence of relevance."""
    item = _scored(_item("x", source="youtube", title="t", summary="s"), 6)
    item.relevance = None

    assert vw_mod.below_floor(item)


# --- clause 6: a rate limit is not a quiet day ------------------------------

def _install_fake_urlopen(monkeypatch, captured, *, fail_403=False):
    """Replace urllib's urlopen as seen through the scanner module.

    A 403 is raised exactly as urllib raises it — HTTPError, not a return value —
    because the defect under test is a broad `except Exception` swallowing it.
    """
    def fake(req, timeout=None):
        captured.append(dict(req.headers))
        if fail_403:
            raise urllib.error.HTTPError(
                req.full_url, 403, "rate limit exceeded",
                {"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "60"}, None)
        return FakeResponse([])

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return fake


def test_github_scanner_sends_an_authorization_header_when_a_token_is_set(redirect_paths, monkeypatch, tmp_path):
    cfg = tmp_path / "github-repos.yml"
    cfg.write_text("token: ghp_testtoken\nrepos:\n  - owner: openclaw\n    repo: openclaw\n"
                   "    track: [commits]\n")
    monkeypatch.setattr(gh_mod, "CONFIG_PATH", cfg)
    captured = []
    _install_fake_urlopen(monkeypatch, captured)

    gh_mod.fetch_commits("openclaw", "openclaw")

    headers = captured[0]
    assert "Authorization" in headers, "unauthenticated calls run against 60 req/hour"
    assert "ghp_testtoken" in headers["Authorization"]


def test_github_scanner_sends_no_authorization_header_without_a_token(redirect_paths, monkeypatch, tmp_path):
    """The anonymous case is still expressible: no env, no config, and no `gh`.

    #3981 added a third arm to `load_github_token()`, so the assertion below is now
    about three sources rather than two, and it is only meaningful once the `gh` arm is
    closed — on this box `gh` is signed in, so leaving the arm live would put an
    `Authorization` header in the very request this test is proving unadorned. The arm
    is stubbed empty here (and in `redirect_paths`, which every token test inherits);
    the assertion itself is untouched, because an anonymous request is still the right
    outcome for a box with no credential at all.
    """
    cfg = tmp_path / "github-repos.yml"
    cfg.write_text("repos:\n  - owner: openclaw\n    repo: openclaw\n    track: [commits]\n")
    monkeypatch.setattr(gh_mod, "CONFIG_PATH", cfg)
    _gh_credential_absent(monkeypatch)
    captured = []
    _install_fake_urlopen(monkeypatch, captured)

    gh_mod.fetch_commits("openclaw", "openclaw")

    assert "Authorization" not in captured[0]


def test_token_prefers_the_environment_over_the_config(redirect_paths, monkeypatch, tmp_path):
    cfg = tmp_path / "github-repos.yml"
    cfg.write_text("token: ghp_from_config\nrepos: []\n")
    monkeypatch.setattr(gh_mod, "CONFIG_PATH", cfg)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_from_env")

    assert gh_mod.load_github_token() == "ghp_from_env"


# --- #3981 clause 1/2: the third arm, and what still outranks it -------------

def test_the_gh_credential_is_found_when_env_and_config_are_empty(redirect_paths, monkeypatch, tmp_path):
    """#3981 clause 1: the box already has the credential; the scanner now reaches it.

    Before: `load_github_token()` stopped after its two arms and returned None, so the
    2026-11-09 scan's 12 calls (4 repos x releases/commits/issues) all arrived anonymous
    and every one came back 403 with `X-RateLimit-Remaining=0 of 60` — 0 GitHub items
    where the 7 preceding days carried 20-37. The check that was red was
    `print(load_github_token())` printing None with no `GITHUB_TOKEN` and no `token:`;
    this is that check, with the subprocess reached for real.
    """
    _fake_gh_cli(monkeypatch, tmp_path, prints="gho_from_gh_store")

    assert gh_mod.load_github_token() == "gho_from_gh_store", (
        "None here is the anonymous 60 req/hour ceiling the scan exhausts in its "
        "first minute")


def test_the_gh_fallback_is_reached_through_the_mise_shim_when_path_has_no_gh(
        redirect_paths, monkeypatch, tmp_path):
    """The reason `GH_CLI_HOME_PATH` exists rather than a bare `shutil.which`.

    The gate's `tests` rung runs candidate code with `PATH=/usr/bin:/bin`, which on this
    box carries no `gh` — the CLI is a mise shim under `$HOME`. A discovery that looked
    only at PATH would pass on a developer's shell and run the scan anonymous in
    exactly the place that matters: the unattended nightly run.
    """
    _fake_gh_cli(monkeypatch, tmp_path, prints="gho_via_shim", on_path=False)

    assert gh_mod.load_github_token() == "gho_via_shim"


def test_gh_being_signed_out_leaves_the_scanner_unauthenticated_rather_than_raising(
        redirect_paths, monkeypatch, tmp_path):
    """`gh auth token` exits non-zero and prints nothing when not signed in.

    That must land back on the old behaviour — None, and the run says so — not an
    exception out of the scanner's fetch path, which is the failure mode that would
    turn a missing credential back into the indistinguishable 0 items of #570.
    """
    _fake_gh_cli(monkeypatch, tmp_path, prints="", exit_code=1)

    assert gh_mod.load_github_token() is None


def test_a_configured_token_beats_the_gh_credential(redirect_paths, monkeypatch, tmp_path):
    """#3981 clause 2: env and config each still outrank whatever CLI is installed.

    A human who wrote `token:` into the config chose that credential for a reason —
    usually the narrower one — so silently preferring the broad `repo`-scoped gh token
    would replace a deliberate choice with an accident.
    """
    cfg = tmp_path / "github-repos.yml"
    cfg.write_text("token: ghp_from_config\nrepos: []\n")
    monkeypatch.setattr(gh_mod, "CONFIG_PATH", cfg)
    _fake_gh_cli(monkeypatch, tmp_path, prints="gho_from_gh_store")

    assert gh_mod.load_github_token() == "ghp_from_config"


def test_an_env_token_beats_both_the_config_and_the_gh_credential(
        redirect_paths, monkeypatch, tmp_path):
    """All three present at once: the exported value is what comes back (#3981 clause 2)."""
    cfg = tmp_path / "github-repos.yml"
    cfg.write_text("token: ghp_from_config\nrepos: []\n")
    monkeypatch.setattr(gh_mod, "CONFIG_PATH", cfg)
    _fake_gh_cli(monkeypatch, tmp_path, prints="gho_from_gh_store")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_from_env")

    assert gh_mod.load_github_token() == "ghp_from_env"


def test_a_request_sends_the_gh_token_over_a_real_http_exchange(
        redirect_paths, monkeypatch, tmp_path, github_stub):
    """The arm earns its keep only if the header rides the wire, not just the return value.

    `github_stub` answers 200 solely for `Authorization: Bearer ghp_stub`, so this
    passes only when the token `gh auth token` printed is the one urllib sent.
    """
    monkeypatch.setattr(gh_mod, "GITHUB_API_URL",
                        f"http://127.0.0.1:{github_stub.server_port}")
    _fake_gh_cli(monkeypatch, tmp_path, prints="ghp_stub")

    assert gh_mod.fetch_commits("openclaw", "openclaw") == []
    assert any("/repos/openclaw/openclaw/commits" in p for p in github_stub.paths), (
        "the gh credential never reached the request, so the stub answered 403")


def test_http_403_raises_a_named_rate_limit_error(redirect_paths, monkeypatch, tmp_path):
    cfg = tmp_path / "github-repos.yml"
    cfg.write_text("repos:\n  - owner: openclaw\n    repo: openclaw\n    track: [commits]\n")
    monkeypatch.setattr(gh_mod, "CONFIG_PATH", cfg)
    captured = []
    _install_fake_urlopen(monkeypatch, captured, fail_403=True)

    with pytest.raises(gh_mod.GitHubRateLimitError) as exc:
        gh_mod.fetch_commits("openclaw", "openclaw")

    assert exc.value.status == 403
    assert exc.value.remaining == "0"


def _rate_limit_scan_setup(redirect_paths, monkeypatch, tmp_path, capsys):
    cfg = tmp_path / "github-repos.yml"
    cfg.write_text("repos:\n  - owner: openclaw\n    repo: openclaw\n"
                   "    track: [commits, issues]\n")
    monkeypatch.setattr(gh_mod, "CONFIG_PATH", cfg)
    captured = []
    _install_fake_urlopen(monkeypatch, captured, fail_403=True)
    state_dir = tmp_path / "state"
    monkeypatch.setattr(gh_mod.state, "RAW_DIR", state_dir / "raw")
    monkeypatch.setattr(gh_mod.state, "STATE_FILE", state_dir / "scanner-state.json")
    return captured


def test_a_rate_limited_scan_says_so_in_the_run_output(redirect_paths, monkeypatch, tmp_path, capsys):
    """Before: a 403 became a printed error and 0 items, indistinguishable from a
    repo that had nothing new. The report said `Pipeline Complete` either way."""
    _rate_limit_scan_setup(redirect_paths, monkeypatch, tmp_path, capsys)

    items = gh_mod.scan_github_repos()

    out = capsys.readouterr().out
    assert items == []
    assert "GITHUB_RATE_LIMIT" in out, "a rate limit must be a named failure, not 0 items"
    assert "403" in out


def test_a_rate_limited_repo_does_not_advance_its_state(redirect_paths, monkeypatch, tmp_path, capsys):
    """Stamping a repo we could not read would drop every item updated during the
    quota window, so the loss would outlive the rate limit."""
    _rate_limit_scan_setup(redirect_paths, monkeypatch, tmp_path, capsys)

    gh_mod.scan_github_repos()

    saved = gh_mod.state.load_state()
    assert "openclaw/openclaw" not in saved.get(gh_mod.GITHUB_STATE_KEY, {})


def test_a_rate_limited_scan_leaves_yesterdays_state_where_it_was(
        redirect_paths, monkeypatch, tmp_path, capsys):
    """The realistic loss, which the empty-state case above cannot see.

    With nothing stored, a wiped sha loses nothing and the assertion is only as
    strong as the wipe being wrong. Seeded with a sha from a scan that succeeded
    yesterday, the same run has something to destroy: anything that stamps the
    repo from a response it never read re-drops every item published during the
    quota window, and the next run sees no gap to recover them from."""
    _rate_limit_scan_setup(redirect_paths, monkeypatch, tmp_path, capsys)
    stored = {gh_mod.GITHUB_STATE_KEY: {"openclaw/openclaw:commits": "9f3a1c2"},
              yt_mod.YOUTUBE_STATE_KEY: {"some-channel": "vid-1"}}
    gh_mod.state.save_state(stored)

    items = gh_mod.scan_github_repos()

    out = capsys.readouterr().out
    after = gh_mod.state.load_state()
    assert items == []
    assert after.get(gh_mod.GITHUB_STATE_KEY) == {"openclaw/openclaw:commits": "9f3a1c2"}, (
        f"a quota-exhausted scan rewrote stored scan state\n{out}")
    assert after.get(yt_mod.YOUTUBE_STATE_KEY) == {"some-channel": "vid-1"}, (
        "the youtube half of the state is not this failure's to touch")


class _GitHubStub(BaseHTTPRequestHandler):
    """Answers like GitHub's REST API — 200 with a body, or a real 403 carrying
    the X-RateLimit headers — over a socket rather than a patched urlopen."""

    def do_GET(self):  # noqa: N802
        if self.headers.get("Authorization") != "Bearer ghp_stub":
            body = b'{"message":"API rate limit exceeded"}'
            self.send_response(403)
            self.send_header("X-RateLimit-Remaining", "0")
            self.send_header("X-RateLimit-Limit", "60")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.server.paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"[]")

    def log_message(self, *args):
        pass


@pytest.fixture
def github_stub():
    """A loopback HTTP server standing in for api.github.com.

    This is as far as the GitHub seam can be crossed inside a promotion gate:
    api.github.com is unreachable to a test that must run offline and must not
    spend real quota. What it does prove is that the header and the 403 mapping
    survive a real urllib exchange and a real status line, not merely a Request
    object assembled in-process.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GitHubStub)
    server.paths = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_the_scanner_carries_the_token_over_a_real_http_exchange(redirect_paths, monkeypatch, github_stub):
    monkeypatch.setattr(gh_mod, "GITHUB_API_URL",
                        f"http://127.0.0.1:{github_stub.server_port}")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_stub")

    assert gh_mod.fetch_commits("openclaw", "openclaw") == []
    assert any("/repos/openclaw/openclaw/commits" in p for p in github_stub.paths), (
        "the request never arrived with the token, so nothing was served")


def test_a_real_http_403_becomes_a_named_rate_limit_error(redirect_paths, monkeypatch, github_stub):
    """No token -> the stub answers 403 exactly as the rate limit does, through
    urllib's real HTTPError path rather than a raised stand-in."""
    monkeypatch.setattr(gh_mod, "GITHUB_API_URL",
                        f"http://127.0.0.1:{github_stub.server_port}")

    with pytest.raises(gh_mod.GitHubRateLimitError) as exc:
        gh_mod.fetch_commits("openclaw", "openclaw")

    assert exc.value.status == 403
    assert exc.value.remaining == "0", "the headers must ride along with the error"


class _LowerCaseRateLimitStub(BaseHTTPRequestHandler):
    """403 with the quota headers in lower case.

    Whether the real api.github.com spells its quota headers a particular way is
    a question a gate must not answer with the network; the *property* that
    matters is that the reader is not case-sensitive, because HTTP/2 and some
    proxies put every field name on the wire in lower case. So this stub sends
    them that way over a real socket and the code must still name the quota.
    """

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        body = b'{"message":"API rate limit exceeded for user ID 0."}'
        self.send_response(403)
        self.send_header("x-ratelimit-remaining", "0")
        self.send_header("x-ratelimit-limit", "60")
        self.send_header("x-ratelimit-reset", "1789139000")
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def lowercase_rate_limit_stub():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LowerCaseRateLimitStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_the_quota_is_named_whatever_casing_the_wire_used(
        redirect_paths, monkeypatch, lowercase_rate_limit_stub):
    """Clause 6's header seam, closed on a socket instead of a hand-built dict."""
    monkeypatch.setattr(gh_mod, "GITHUB_API_URL",
                        f"http://127.0.0.1:{lowercase_rate_limit_stub.server_port}")

    with pytest.raises(gh_mod.GitHubRateLimitError) as exc:
        gh_mod.fetch_commits("openclaw", "openclaw")

    assert exc.value.remaining == "0", "the quota was not read off a lower-cased wire"
    assert exc.value.limit == "60"
    # All three headers the item names, because the run report is written from them:
    # a missing `reset` is a quota the reader cannot say anything useful about (#3981
    # clause 4 — the ceiling must stay tellable apart from a quiet day).
    assert exc.value.reset == "1789139000"


# --- seams: the CLI as the autonomy task actually runs it -------------------

class _StubModel(BaseHTTPRequestHandler):
    """Answers /v1/chat/completions the way the local engine does.

    `server.relevance` lets a test choose what the model thinks, so a
    graded-but-below-floor day is expressible.
    """

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        request = json.loads(self.rfile.read(length).decode())
        # A test that needs to know whether a request ARRIVED — as opposed to what
        # the scoring code says it did — sets `server.prompts`. Nothing else here
        # reads it, so the existing stubs are untouched.
        prompts = getattr(self.server, "prompts", None)
        if prompts is not None:
            prompts.append(request["messages"][-1]["content"])
        body = json.dumps({"choices": [{"message": {
            "content": json.dumps({
                "relevance": getattr(self.server, "relevance", 6),
                "urgency": "morning",
                "why": "matches an active interest",
                "projects": ["Lloyd"],
                "category": "ai-llms"})}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _cli_home(tmp_path):
    """A scratch HOME with the paths `_paths`/PROFILE/config resolve to."""
    home = tmp_path / "home"
    feeds = home / "lloyd-data" / "_pipeline" / "vault-derived" / "memory" / "feeds"
    (feeds / "raw").mkdir(parents=True)
    (home / "obsidian").mkdir(parents=True)
    (home / "obsidian" / "interests.md").write_text(PROFILE_MD)
    (home / "lloyd" / "scripts" / "intel-pipeline" / "config").mkdir(parents=True)
    return home, feeds


def _seed_dedup_state(feeds: Path, n: int = 3) -> None:
    """Give a scratch home the non-empty dedup state every real run starts with.

    `vault_writer.state_loss_suspected` refuses a day outright when
    `scanner-state.json` holds 0 seen ids AND the day file holds more than
    `STATE_LOSS_MIN_SCORED_ITEMS` (100) scored rows — the 2026-09-22 guard against an
    emptied `seen` list publishing the whole backlog as today's news. A day built at
    `scoring.LLM_MAX_CALLS` is over that floor on its own now that #4117 sizes the
    budget at 160, so a cap-bound day in this harness has to carry the ids a production
    state carries: the guard is doing its job, and leaving the fixture empty would
    test the guard instead of the cap.
    """
    (feeds / "scanner-state.json").write_text(json.dumps(
        {"seen": [f"seed{i}" for i in range(n)], "last_run": None}))


def _today_str() -> str:
    """The calendar-day key the CLI derives for itself, as this process sees it.

    The subprocess computes its own `today`; a test that names a *different* day
    asserts about both files, so one helper has to be where that key comes from.
    Across UTC midnight the two processes can disagree — the pre-existing hazard of
    this harness, not one these tests add.
    """
    return __import__("datetime").datetime.utcnow().strftime("%Y-%m-%d")


def _run_cli(home, relevance, *flags, extra_env=None):
    today = _today_str()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubModel)
    server.relevance = relevance
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = dict(os.environ, HOME=str(home), LLOYD_DATA=str(home / "lloyd-data"),
                   INTEL_DISABLE_LLM="0",
                   INTEL_LLM_URL=f"http://127.0.0.1:{server.server_port}/v1/chat/completions")
        env.update(extra_env or {})
        proc = subprocess.run(
            [sys.executable, "-m", "intel_pipeline", *flags],
            cwd=str(INTEL_DIR), env=env, capture_output=True, text=True, timeout=180)
    finally:
        server.shutdown()
        thread.join(timeout=5)
    return today, proc


def _score_pass(home, prompts, relevance):
    """One `python -m intel_pipeline --score` process, answered by a recording stub.

    Same scratch HOME and `LLOYD_DATA` as `_run_cli`, so two calls here are two runs
    of the real command sharing one feeds directory — which is the pair #2139 is
    about, and the reason the prompts list is passed in rather than made here.
    Counting on the server is the point: "this pass made no model call" is then a
    count of requests that ARRIVED, not an inference from a counter the scoring code
    set for itself.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubModel)
    server.relevance = relevance
    server.prompts = prompts
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = dict(os.environ, HOME=str(home), LLOYD_DATA=str(home / "lloyd-data"),
                   INTEL_DISABLE_LLM="0",
                   INTEL_LLM_URL=f"http://127.0.0.1:{server.server_port}/v1/chat/completions")
        return subprocess.run(
            [sys.executable, "-m", "intel_pipeline", "--score"],
            cwd=str(INTEL_DIR), env=env, capture_output=True, text=True, timeout=180)
    finally:
        server.shutdown()
        thread.join(timeout=5)


_RAW_DAY = "\n".join([
    _item("yt1", source="youtube", title="vllm speculative decoding for agents",
          summary="vllm").to_json(),
    _item("yt2", source="youtube", title="Why green rebar?", summary="rebar").to_json(),
]) + "\n"


def test_cli_run_scores_a_day_end_to_end_over_the_http_seam(tmp_path):
    """Crosses the two seams the unit tests cannot: the `python -m intel_pipeline`
    subprocess the autonomy worker spawns, and the loopback POST to the model."""
    home, feeds = _cli_home(tmp_path)
    today = _today_str()
    (feeds / "raw" / f"{today}.jsonl").write_text(_RAW_DAY)

    day, proc = _run_cli(home, 6, "--score")

    assert proc.returncode == 0, proc.stderr[-2000:]
    rows = [json.loads(l) for l in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines() if l.strip()]

    assert {r["relevance"] for r in rows} == {6}, (
        f"the CLI did not put the model's grade in the day file: {rows}\n"
        f"{proc.stdout[-2000:]}")
    assert "LLM scored 1" in proc.stdout, (
        "the junk item must have been dropped before scoring\n" + proc.stdout[-2000:])


def _seed_noise_file(home: Path) -> Path:
    """Put one entry in the noise file before a run.

    Clause 5 says the file's `^## ` count is *unchanged across a run*, and every
    `== 0` assertion below would also be satisfied by the file never existing —
    which is a different fact. Seeding makes "0 new sections" mean 0 new
    sections against a file that really is there.
    """
    noise = home / "obsidian" / "knowledge" / "feeds" / "youtube-uncategorized.md"
    noise.parent.mkdir(parents=True, exist_ok=True)
    noise.write_text("---\ntype: note\n---\n\n# Feed\n\n"
                     "## Old entry — already in there before this run\n\n"
                     "Why: Matches: old\n\nRelevance: 1/10 | Urgency: low | "
                     "Date: 2026-09-01\n\n")
    return noise


def test_cli_run_writes_only_what_clears_the_floor(tmp_path):
    """A graded day end to end: the 6/10 item is written, and the keyword-matched
    item the model put below the floor is not — while a noise file that already
    exists does not grow by one section, which is how it reached 2,545."""
    home, feeds = _cli_home(tmp_path)
    today = _today_str()
    (feeds / "raw" / f"{today}.jsonl").write_text(_RAW_DAY)
    noise = _seed_noise_file(home)

    day, proc = _run_cli(home, 2, "--score", "--write")

    assert proc.returncode == 0, proc.stderr[-2000:]
    knowledge = home / "obsidian" / "knowledge"

    assert _knowledge_sections_for(knowledge) == 1, (
        f"a 2/10 day wrote to the vault anyway; only the seeded noise entry may "
        f"be there\n{proc.stdout[-2500:]}")
    assert _sections(noise) == 1, (
        "the noise file grew this run\n" + noise.read_text()[:1500])
    assert {json.loads(l)["relevance"] for l in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines() if l.strip()} == {2}


def test_cli_run_writes_a_graded_item_it_liked(tmp_path):
    """The other side of that floor, over the same seam: a 6/10 item lands, and a
    noise file that already exists comes out of the run the same size it went in.

    The noise file is seeded with one prior entry on purpose. Asserting `== 0`
    would be satisfied by the file never being created, which is a different
    fact from the one clause 5 states — the count is *unchanged across a run*.
    """
    home, feeds = _cli_home(tmp_path)
    today = _today_str()
    (feeds / "raw" / f"{today}.jsonl").write_text(_RAW_DAY)
    noise = _seed_noise_file(home)

    day, proc = _run_cli(home, 6, "--score", "--write")

    assert proc.returncode == 0, proc.stderr[-2000:]
    knowledge = home / "obsidian" / "knowledge"
    written = _knowledge_sections_for(knowledge)

    assert written == 2, (
        f"the prior noise entry plus the one item above the floor\n"
        f"{proc.stdout[-2500:]}")
    assert _sections(noise) == 1, (
        "the noise file must leave a run exactly as tall as it entered it\n"
        f"{noise.read_text()[:1500]}")


def _knowledge_sections_for(knowledge: Path) -> int:
    return sum(_sections(p) for p in knowledge.rglob("*.md"))


# --- backlog #853: `--date D` must select day D for EVERY stage --------------
#
# The scoring stage keyed its raw read and its scored write on `today`
# (`__main__.py` `state.load_raw_items(today)` / `intel-{today}.jsonl`) while the
# write stage keyed on `date_str` (`write_all_to_vault(date_str)`, whose
# `load_scored_items(date_str)` reads `intel-<date_str>.jsonl`). So
# `--date D --score --write` scored today into `intel-<today>.jsonl` and then read
# `intel-D.jsonl`: the day just scored never reached the vault, and a stale day's
# scored file could be re-published instead. Back-filling a day — the obvious
# recovery move after a bad run — silently paired two days in one invocation.
# These tests hold the whole CLI in one subprocess, HOME redirected, so both ends
# of the day key are visible: which raw file was opened, and which intel file and
# which vault notes came out of it.

_NAMED_DAY = "2026-09-10"
_NAMED_DAY_ITEMS = "\n".join([
    _item("d1", source="youtube", title="vllm continuous batching",
          summary="vllm").to_json(),
]) + "\n"
_TODAY_ITEMS = "\n".join([
    _item("t1", source="youtube", title="vllm chunked prefill",
          summary="vllm").to_json(),
]) + "\n"


def test_cli_date_names_the_day_the_scorer_reads(tmp_path):
    """Clause 1: `--date <D> --score` scores the items in D's raw file.

    The scratch HOME holds a distinct raw file for the named day and for today, so
    only one of the two titles can legitimately appear — and before the fix the
    named day's title could not, because the stage opened today's file.
    """
    home, feeds = _cli_home(tmp_path)
    (feeds / "raw" / f"{_NAMED_DAY}.jsonl").write_text(_NAMED_DAY_ITEMS)
    (feeds / "raw" / f"{_today_str()}.jsonl").write_text(_TODAY_ITEMS)

    _, proc = _run_cli(home, 6, "--date", _NAMED_DAY, "--score")

    assert proc.returncode == 0, proc.stderr[-2000:]
    assert (feeds / f"intel-{_NAMED_DAY}.jsonl").exists(), (
        f"the named day's scored file was never written; stdout said:\n"
        f"{proc.stdout[-2000:]}")
    rows = [json.loads(l) for l in
            (feeds / f"intel-{_NAMED_DAY}.jsonl").read_text().splitlines()
            if l.strip()]
    titles = {r["title"] for r in rows}

    assert titles == {"vllm continuous batching"}, (
        f"the run must score the named day's items and none of today's: {rows}\n"
        f"{proc.stdout[-2000:]}")


def test_cli_date_writes_the_scored_file_the_writer_will_read(tmp_path):
    """Clause 2: scoring emits `intel-<D>.jsonl` and creates no `intel-<today>.jsonl`.

    The day key has to be one value across the whole invocation, not merely a
    correct read: `write_all_to_vault(D)` calls `load_scored_items(D)`, so the
    scored file scoring produced has to BE `intel-D.jsonl`. Seeding a stale
    `intel-D.jsonl` makes the re-publish failure visible — the run must overwrite
    it with the day's fresh scores.
    """
    home, feeds = _cli_home(tmp_path)
    (feeds / "raw" / f"{_NAMED_DAY}.jsonl").write_text(_NAMED_DAY_ITEMS)
    (feeds / "raw" / f"{_today_str()}.jsonl").write_text(_TODAY_ITEMS)
    stale = feeds / f"intel-{_NAMED_DAY}.jsonl"
    stale.write_text(ScoredItem(**{**_item("old", source="youtube",
                                           title="STALE DAY SCORE",
                                           summary="vllm").to_dict(),
                                   "relevance": 9, "urgency": "low",
                                   "why": "written by an earlier run",
                                   "projects": ["Lloyd"],
                                   "category": "ai-llms"}).to_json() + "\n")

    _, proc = _run_cli(home, 6, "--date", _NAMED_DAY, "--score")

    assert proc.returncode == 0, proc.stderr[-2000:]
    titles = {json.loads(l)["title"] for l in stale.read_text().splitlines()
              if l.strip()}

    assert titles == {"vllm continuous batching"}, (
        f"the day's scored file must hold the scores this run produced: "
        f"{titles}\n{proc.stdout[-2000:]}")
    assert [q.name for q in feeds.glob("intel-*.jsonl")] == [
            f"intel-{_NAMED_DAY}.jsonl"], (
        "a run that named one day left a second scored file behind — the write stage "
        "picks a day by filename, so a stray file is a day it would publish unasked. "
        "Asserted against the directory listing rather than `intel-<today>` by name so "
        "it cannot pass or fail on a UTC midnight boundary\n"
        f"{proc.stdout[-2000:]}")


def test_cli_date_write_stage_publishes_the_day_it_named(tmp_path):
    """The two halves meeting: `--date D --score --write` reaches the vault.

    The defect's worse consequence — narrower than "re-scores the wrong day":
    the writer read `intel-D.jsonl`, which scoring had not written, so today's
    fresh scores never reached the vault at all (`No scored items found for D`).
    After the fix the named day's item is in the knowledge tree, and today's item
    is nowhere in it.
    """
    home, feeds = _cli_home(tmp_path)
    (feeds / "raw" / f"{_NAMED_DAY}.jsonl").write_text(_NAMED_DAY_ITEMS)
    (feeds / "raw" / f"{_today_str()}.jsonl").write_text(_TODAY_ITEMS)

    _, proc = _run_cli(home, 6, "--date", _NAMED_DAY, "--score", "--write")

    assert proc.returncode == 0, proc.stderr[-2000:]
    bodies = "\n".join(p.read_text()
                       for p in (home / "obsidian" / "knowledge").rglob("*.md"))

    assert "vllm continuous batching" in bodies, (
        f"the day the run named never reached the vault\n{proc.stdout[-2500:]}")
    assert "vllm chunked prefill" not in bodies, (
        f"today's item was written on a run that named {_NAMED_DAY}\n"
        f"{proc.stdout[-2500:]}")


def test_cli_named_day_with_no_raw_file_says_so(tmp_path):
    """A named day that has no raw file is announced, and no scored file is written.

    Writing an empty `intel-D.jsonl` would be the louder-seeming fix and the worse
    one: for a day whose raw file has rotated away, that file is the last record of
    what was scored. So the run prints the day it could not score — the silence was
    what let a stale scored file reach the vault unnoticed — and leaves it standing.
    """
    home, feeds = _cli_home(tmp_path)
    (feeds / "raw" / f"{_today_str()}.jsonl").write_text(_TODAY_ITEMS)

    _, proc = _run_cli(home, 6, "--date", _NAMED_DAY, "--score", "--write")

    assert proc.returncode == 0, proc.stderr[-2000:]
    assert f"NO RAW ITEMS FOR {_NAMED_DAY}" in proc.stdout, (
        f"a day with nothing to score must be named, not skipped silently\n"
        f"{proc.stdout[-2000:]}")
    assert not (feeds / f"intel-{_NAMED_DAY}.jsonl").exists(), (
        "an empty scored file would have replaced whatever the day had")


def test_cli_refuses_a_malformed_date_before_running_any_stage(tmp_path):
    """`--date` is not a day → exit 2, before any stage runs.

    The value became part of a filename two directories deep (`raw/<X>.jsonl`,
    `intel-<X>.jsonl`) with nothing checking it, so a typo'd day — `09-10-2026` —
    walked the stages, found nothing, and still printed `Pipeline Complete`.
    """
    home, feeds = _cli_home(tmp_path)
    (feeds / "raw" / f"{_today_str()}.jsonl").write_text(_TODAY_ITEMS)

    _, proc = _run_cli(home, 6, "--date", "09-10-2026", "--score", "--write")

    assert proc.returncode == 2, (
        f"a malformed --date must be refused, not run: rc={proc.returncode}\n"
        f"{proc.stdout[-1500:]}")
    assert "expected YYYY-MM-DD" in proc.stdout, proc.stdout[-1500:]
    assert "Pipeline Complete" not in proc.stdout, (
        f"the stages ran anyway:\n{proc.stdout[-1500:]}")
    assert not list(feeds.glob("intel-*.jsonl")), (
        f"a refused run wrote scored output: "
        f"{sorted(p.name for p in feeds.iterdir())}")


# --- backlog #739: YouTube feed coverage is a signal, not a silence ---------

"""The 2026-09-10 defect, in the shape the tests below pin.

Upstream answers a *well-formed* channel id with 404 or 500 intermittently — 55
of 64 feeds lost on 09-10, 60/64 on 09-09, 37/64 on 09-12, all 64 on 09-13 — and
the scanner made exactly one attempt per channel behind `except Exception: return
[]`. `if not videos: continue` then merged "unreachable" with "idle", so a
blackout and a quiet night produced the same run report: `YouTube scanner: 0
items` and `=== Pipeline Complete ===` at exit 0.

Three things had to change, and each test below pins one: a transient failure is
retried with increasing waits; coverage is counted from fetch outcomes *before*
the empty-feed branch and persisted to `scanner-state.json`; and a run whose
coverage is under half the channels attempted exits non-zero without printing the
success banner.

Feed outcomes in the scan-level tests come from a loopback stub rather than a
patched transport, because "the endpoint was unreachable" and "the feed was empty"
are different HTTP responses — a fake that returns a Python value cannot tell
them apart, which is precisely the confusion under test.
"""

_ATOM_NS = ('xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:media="http://search.yahoo.com/mrss/" '
            'xmlns:yt="http://www.youtube.com/xml/schemas/2015"')


def _atom_body(video_ids):
    """A feed body in the shape the scanner parses: one <entry> per video id."""
    entries = "".join(
        f"<entry><id>yt:video:{v}</id><title>Video {v}</title>"
        f"<published>2026-09-19T00:00:00Z</published>"
        f'<link rel="alternate" href="https://youtu.be/{v}"/>'
        f"<media:description>desc {v}</media:description></entry>"
        for v in video_ids)
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<feed {_ATOM_NS}><title>channel</title>{entries}</feed>')


def _atom_bytes(video_ids):
    return _atom_body(video_ids).encode()


class _StubFeedsHandler(BaseHTTPRequestHandler):
    """Answers the RSS endpoint the way the real one does, per channel id.

    `server.outcomes` maps a channel id either to an HTTP status to answer with
    (an unreachable feed is an *error response*, not an empty one) or to the list
    of video ids to serve, which may be empty for a channel that published
    nothing. Anything not listed answers 500. `server.hits` records the channel id
    of every request, so attempts are counted on the wire rather than trusted from
    the scanner's own printout.
    """

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        channel = self.path.split("channel_id=")[-1]
        outcome = self.server.outcomes.get(channel, 500)
        self.server.hits.append(channel)
        body = b"<html>no such feed</html>" if isinstance(outcome, int) else _atom_bytes(outcome)
        self.send_response(outcome if isinstance(outcome, int) else 200)
        self.send_header("Content-Type", "application/atom+xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def feed_stub():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubFeedsHandler)
    server.outcomes = {}
    server.hits = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _stub_rss_url(server):
    return f"http://127.0.0.1:{server.server_port}/feeds/videos.xml"


def _channels(*ids):
    return [{"channel_id": i, "name": i, "handle": f"@{i}"} for i in ids]


def _state_json():
    """The state file the redirected `state` module is currently writing."""
    return json.loads(state_mod.STATE_FILE.read_text())


def test_a_feed_that_404s_twice_is_retried_and_its_entries_survive(monkeypatch):
    """Clause 1: the 404 that was fatal on one attempt is a transient on the third.

    The waits go through the module-level `sleep` so the ladder is observable
    without spending wall clock, and are asserted as the exact increasing series
    rather than "some positive numbers".
    """
    calls, waits = [], []
    monkeypatch.setattr(yt_mod, "sleep", waits.append)

    def flaky_get(url, headers=None, timeout=None):
        calls.append(url)
        if len(calls) < 3:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return _atom_body(["abc123"])

    monkeypatch.setattr(yt_mod, "_http_get", flaky_get)

    videos, fetched = yt_mod.fetch_channel_rss("UCrDwWp7EBBv4NwvScIpBDOA")

    assert fetched is True, "a feed recovered on retry must count as fetched"
    assert [v["id"] for v in videos] == ["abc123"]
    assert len(calls) == 3, f"expected 3 HTTP attempts, got {len(calls)}"
    assert waits == [5.0, 10.0], f"expected increasing waits, got {waits}"


def test_a_feed_that_never_recovers_is_attempted_four_times_then_failed(monkeypatch):
    """Clause 1's ceiling, and clause 2's failure half at the fetch seam."""
    calls, waits = [], []
    monkeypatch.setattr(yt_mod, "sleep", waits.append)

    def dead_get(url, headers=None, timeout=None):
        calls.append(url)
        raise urllib.error.HTTPError(url, 500, "Server Error", {}, None)

    monkeypatch.setattr(yt_mod, "_http_get", dead_get)

    videos, fetched = yt_mod.fetch_channel_rss("UCrDwWp7EBBv4NwvScIpBDOA")

    assert videos == []
    assert fetched is False, "an exhausted channel must be a coverage failure"
    assert len(calls) == yt_mod.FETCH_ATTEMPTS == 4
    assert waits == [5.0, 10.0, 20.0], f"expected 3 increasing waits, got {waits}"


def test_an_unreachable_feed_is_a_coverage_failure_while_an_idle_one_is_not(
        redirect_paths, monkeypatch, feed_stub):
    """Clause 2: the distinction `if not videos: continue` used to erase.

    One channel answers 404 to every attempt, the other answers 200 with a feed
    holding zero entries. Both yield zero videos; only one is a coverage failure.
    """
    monkeypatch.setattr(yt_mod, "RSS_FEED_URL", _stub_rss_url(feed_stub))
    monkeypatch.setattr(yt_mod, "sleep", lambda s: None)
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config",
                        lambda: _channels("UCdead", "UCidle"))
    feed_stub.outcomes = {"UCdead": 404, "UCidle": []}

    items, coverage = yt_mod.scan_youtube_channels()

    assert items == [], "neither channel had anything to report"
    assert (coverage.fetched, coverage.attempted) == (1, 2), (
        "the idle channel must be counted as fetched, the 404 channel must not")
    # Exactly half is not *strictly below* half, which is where clause 4 draws the
    # line; the degradation itself is pinned over the CLI at 1 fetched of 3.
    assert coverage.degraded is False, "half the feeds reachable is at, not under, the floor"


def test_the_run_persists_fetched_versus_attempted_counts_to_state(
        redirect_paths, monkeypatch, feed_stub):
    """Clause 3: the number has to outlive the run, in the file a reader checks."""
    monkeypatch.setattr(yt_mod, "RSS_FEED_URL", _stub_rss_url(feed_stub))
    monkeypatch.setattr(yt_mod, "sleep", lambda s: None)
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config",
                        lambda: _channels("UCdead", "UCidle"))
    feed_stub.outcomes = {"UCdead": 404, "UCidle": []}

    yt_mod.scan_youtube_channels()

    persisted = _state_json()["youtube_coverage"]
    assert persisted == {"fetched": 1, "attempted": 2}, (
        "one feed failed every attempt, so the state file must read 1 ok / 2 total")
    # The denominator is channels that produced an outcome, not lines of config:
    # nothing here was skipped for a missing id, so attempted equals the config size.
    assert feed_stub.hits.count("UCdead") == yt_mod.FETCH_ATTEMPTS, (
        "the failing channel must be retried on the wire, not just in intent")


# --- Backlog #1281: one cumulative backoff budget per scan ---------------------
#
# Measured 2026-09-20T03:36Z with the feed endpoint blacked out: two dead
# channels cost 100 s, so ~50 s per dead channel — 35 s of sleeping at 5/10/20 s
# plus 4 fast 404 round-trips plus the 0.2 s inter-channel pace. Across the 64
# channels in config/youtube-channels.yml the sleeping alone is 64 × 35 = 2240 s,
# already past the 1800 s `timeout_seconds` of autonomy task #30, the only job
# that runs this pipeline, so a blackout killed the run mid-stage and it wrote
# nothing to the vault. These tests pin the bound, not the hand lever
# (`INTEL_YOUTUBE_RETRY_WAIT_SECONDS`) that was being set per-run to dodge it.


def _shipped_channel_count() -> int:
    """How many channels the shipped config declares, counted as triage counted it.

    `load_youtube_channels_config` is monkeypatched in the scan tests and resolves
    from `Path.home()` in production, so a bound over "the full config" has to
    count the file the scheduled run actually reads: 63 lines carry `channel_id:`
    since #3328 removed the one whose feed 404s on every attempt (64 before it).
    """
    cfg = INTEL_DIR / "config" / "youtube-channels.yml"
    return sum(1 for line in cfg.read_text().splitlines() if "channel_id:" in line)


def _dead_channels_scan(monkeypatch, feed_stub, n, budget):
    """Arm a scan over `n` unreachable channels with `budget` seconds to sleep in.

    Waits are captured on the module-level `sleep` so the ladder is observable
    without wall clock; the retry-wait and budget env overrides are removed so the
    scenario is the default ladder under a declared budget, and the stub's `hits`
    are the record of how many requests each channel really got.
    """
    monkeypatch.setattr(yt_mod, "RSS_FEED_URL", _stub_rss_url(feed_stub))
    monkeypatch.delenv(yt_mod.RETRY_WAIT_ENV, raising=False)
    monkeypatch.delenv(yt_mod.BACKOFF_BUDGET_ENV, raising=False)
    monkeypatch.setattr(yt_mod, "BACKOFF_BUDGET_SECONDS", budget)
    waits = []
    monkeypatch.setattr(yt_mod, "sleep", waits.append)
    ids = tuple(f"UCdead{n}" for n in range(n))
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config", lambda: _channels(*ids))
    feed_stub.outcomes = {i: 404 for i in ids}
    return ids, waits


def test_the_default_backoff_budget_keeps_a_full_blackout_under_the_task_timeout(monkeypatch):
    """Clause 2: the worst case is now a declared number, and it fits in 1800 s.

    A scan stops sleeping once cumulative waiting reaches the module budget, so
    the most it can sleep over the whole shipped config is
    `min(channels × per-channel ladder, BACKOFF_BUDGET_SECONDS)` — 240 s today,
    against the 63 × 35 = 2205 s the unbounded ladder would spend.
    """
    monkeypatch.delenv(yt_mod.RETRY_WAIT_ENV, raising=False)
    monkeypatch.delenv(yt_mod.BACKOFF_BUDGET_ENV, raising=False)

    channels = _shipped_channel_count()
    # 63 since #3328 took the one 404-ing feed out of the config (64 before it).
    # The floor is here to prove the scenario is shipped-size rather than a two
    # channel stub, where the budget would never bind and this node would pass
    # for the wrong reason, so it tracks the file rather than a magic number.
    assert channels >= 63, f"expected the 63-channel config, counted {channels}"
    ladder_per_dead_channel = sum(
        yt_mod.RETRY_BASE_WAIT_SECONDS * (2 ** n) for n in range(yt_mod.FETCH_ATTEMPTS - 1))
    assert ladder_per_dead_channel == 35.0, (
        f"a dead channel's ladder is the 5/10/20 s the comments measure, got "
        f"{ladder_per_dead_channel} s")
    unbounded = channels * ladder_per_dead_channel
    assert unbounded > 1800, (
        f"{unbounded} s of unbounded sleeping no longer exceeds task #30's timeout, so "
        "the budget is no longer what bounds a blackout — re-derive this clause")
    bounded = min(unbounded, yt_mod.BACKOFF_BUDGET_SECONDS)
    assert bounded < 1800, (
        f"max sleeping across a scan is {bounded} s, not under the 1800 s that a "
        "scheduled run of #30 is allowed")

    comment = Path(yt_mod.__file__).read_text()
    assert "37 minutes" not in comment, (
        "the module still states the unbounded ladder as the cost a blackout pays")
    assert f"{yt_mod.BACKOFF_BUDGET_SECONDS:g} s" in comment, (
        "the module comment must state the bounded figure this test just computed")


def test_a_blackout_stops_backing_off_once_the_cumulative_budget_is_spent(
        redirect_paths, monkeypatch, feed_stub):
    """Clause 1: sleeping is bounded by the budget, not by the channel count.

    Twelve unreachable channels at the default ladder would sleep 12 × 35 = 420 s.
    With a 20 s budget the scan may sleep at most 20 s in total — 5 s and 10 s
    still fit, so the ladder runs while it fits, and the 20 s wait that would
    breach the bound is refused instead of taken. Every channel after the refusal
    is asked once on the wire, which is the count the stub recorded, not one the
    scanner asserts about itself.
    """
    ids, waits = _dead_channels_scan(monkeypatch, feed_stub, 12, budget=20.0)

    items, coverage = yt_mod.scan_youtube_channels()

    assert sum(waits) <= 20.0, (
        f"the scan slept {sum(waits)} s against a 20 s budget: {waits}")
    backoff_waits = [w for w in waits if w >= yt_mod.RETRY_BASE_WAIT_SECONDS]
    assert backoff_waits == [5.0, 10.0], (
        f"backoff must run while the budget lasts and stop at the wait that will not "
        f"fit it, got {backoff_waits}")
    assert feed_stub.hits.count(ids[0]) == 3, (
        f"the first dead channel gets the attempts the budget still allowed, got "
        f"{feed_stub.hits.count(ids[0])} of {yt_mod.FETCH_ATTEMPTS}")
    one_attempt = [i for i in ids[1:] if feed_stub.hits.count(i) == 1]
    assert len(one_attempt) == 11, (
        f"channels after the budget fired must each be tried once, got {one_attempt}")
    assert len(feed_stub.hits) == 14, (
        f"3 + 11 single-attempt requests, not 12 × 4: {len(feed_stub.hits)} requests")
    assert items == []
    assert (coverage.fetched, coverage.attempted) == (0, 12)


def test_firing_the_budget_says_which_channels_it_reduced_and_keeps_the_denominator(
        redirect_paths, monkeypatch, feed_stub, capsys):
    """Clause 3: the bound is legible in the run and coverage keeps every channel.

    A reader of the run record has to be able to tell "we stopped asking" from
    "the endpoint is dead", and the degraded signal still needs the full
    denominator — a budget that quietly dropped channels from `attempted` would
    turn a blackout into a healthy-looking 0 of 1.
    """
    ids, _waits = _dead_channels_scan(monkeypatch, feed_stub, 12, budget=20.0)

    _items, coverage = yt_mod.scan_youtube_channels()

    out = capsys.readouterr().out
    reduced = sum(1 for i in ids if feed_stub.hits.count(i) == 1)
    assert reduced == 11, "the wire must show 11 channels reduced to one attempt"
    assert "stopped backing off" in out, out[-1500:]
    assert f"{reduced} remaining channel" in out, (
        f"the budget line must name how many channels it reduced; expected {reduced}\n"
        + out[-1500:])
    assert coverage.describe() == "fetched 0 feeds of 12 attempted", (
        "every tried channel stays in the denominator, so the CLI's degraded line "
        "still sees a blackout and not a 0-of-1 quiet night")


def test_a_scan_that_stays_inside_the_budget_retries_exactly_as_before(
        redirect_paths, monkeypatch, capsys):
    """Clause 4: the budget bounds the cumulative wait, never a channel inside it.

    Triage measured 8/12 channels recovering on one attempt and 10/12 within four
    (youtube_scanner.py:66-68), so recovery is the thing the budget must not
    touch. Here a dead channel burns 35 s of the default 240 s budget and a second
    channel still recovers on its 3rd attempt with the untouched 5/10 s waits —
    and nothing prints about the budget, because nothing reached it.
    """
    monkeypatch.delenv(yt_mod.RETRY_WAIT_ENV, raising=False)
    monkeypatch.delenv(yt_mod.BACKOFF_BUDGET_ENV, raising=False)
    waits = []
    monkeypatch.setattr(yt_mod, "sleep", waits.append)
    hits = {}

    def flaky_get(url, headers=None, timeout=None):
        channel = url.split("channel_id=")[-1]
        hits[channel] = hits.get(channel, 0) + 1
        if channel == "UCflaky" and hits[channel] < 3:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if channel == "UCflaky":
            return _atom_body(["abc123"])
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(yt_mod, "_http_get", flaky_get)
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config",
                        lambda: _channels("UCdead", "UCflaky"))

    items, coverage = yt_mod.scan_youtube_channels()

    out = capsys.readouterr().out
    assert hits == {"UCdead": 4, "UCflaky": 3}, (
        f"a dead channel still gets all four attempts and a flaky one still gets "
        f"three inside an unspent budget, got {hits}")
    assert waits == [5.0, 10.0, 20.0, yt_mod.CHANNEL_PACING_SECONDS, 5.0, 10.0], (
        f"the ladder and the pace must be unchanged while the budget lasts, got {waits}")
    assert sum(waits) == pytest.approx(50.2), (
        "35 s of the dead channel plus one pace plus 15 s of the flaky channel")
    assert [i.title for i in items] == ["Video abc123"], (
        "a feed that recovers on the 3rd attempt must still yield its video")
    assert (coverage.fetched, coverage.attempted) == (1, 2)
    assert "stopped backing off" not in out, (
        "an unspent budget must not print a reduction line")


def test_a_blackout_run_over_the_cli_fires_the_budget_and_still_fails_on_coverage(
        tmp_path, feed_stub):
    """Clause 3 and 5 across the process seam: the bound, then the degraded exit.

    Five channels, none reachable, and a 0.3 s budget: the budget has to fire
    inside the run, and firing it must not soften the #739 signal — the run still
    prints `YouTube stage DEGRADED` with both counts after the writer and exits
    non-zero (it is deliberately exit 1, so the skill forbids wrapping this
    command as `a || b || c`).
    """
    home, _feeds = _cli_home(tmp_path)
    _cli_channels(home, "UCa", "UCb", "UCc", "UCd", "UCe")
    feed_stub.outcomes = {i: 404 for i in ("UCa", "UCb", "UCc", "UCd", "UCe")}
    env = _cli_feed_env(feed_stub)
    env["INTEL_YOUTUBE_BACKOFF_BUDGET_SECONDS"] = "0.3"

    _day, proc = _run_cli(home, 6, "--scan", extra_env=env)

    assert "stopped backing off" in proc.stdout, proc.stdout[-2500:]
    assert "4 remaining channel" in proc.stdout, (
        "the first channel spent the budget, the other four are one-attempt each\n"
        + proc.stdout[-2500:])
    assert proc.returncode != 0, (
        f"firing the budget must not rescue a blackout run into exit 0\n{proc.stdout[-2500:]}")
    assert "Pipeline Complete" not in proc.stdout, proc.stdout[-2500:]
    lowered = proc.stdout.lower()
    assert "degraded" in lowered, proc.stdout[-2500:]
    assert "0 feeds of 5 attempted" in lowered, (
        f"the degraded line must still name both counts\n{proc.stdout[-2500:]}")
    assert feed_stub.hits.count("UCa") == 3, (
        "the budget fires after the waits that fit, on the wire as well as in the "
        f"printout; UCa got {feed_stub.hits.count('UCa')} requests")
    assert all(feed_stub.hits.count(i) == 1 for i in ("UCb", "UCc", "UCd", "UCe")), (
        f"later channels are one attempt each: {[feed_stub.hits.count(i) for i in ('UCb', 'UCc', 'UCd', 'UCe')]}")


def _cli_channels(home, *ids):
    """Write the channels config where the scanner looks for it, under scratch HOME."""
    cfg = home / "lloyd" / "scripts" / "intel-pipeline" / "config" / "youtube-channels.yml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("channels:\n" + "".join(
        f"  - channel_id: {i}\n    name: {i}\n    handle: '@{i}'\n" for i in ids))


def _cli_feed_env(feed_stub):
    """Point the CLI's YouTube scanner at the stub, with retry waits that are not 5 s.

    Both are read as environment by the package, which is what lets the *real*
    `python -m intel_pipeline` process — not an in-process call — talk to the stub.
    """
    return {"INTEL_YOUTUBE_RSS_URL": _stub_rss_url(feed_stub),
            "INTEL_YOUTUBE_RETRY_WAIT_SECONDS": "0.05"}


def test_a_run_that_lost_most_feeds_fails_and_names_both_counts(tmp_path, feed_stub):
    """Clause 4, over the CLI seam: exit status plus a line a reader can act on.

    Three channels, two unreachable: coverage 1/3 is strictly under half. Before
    this the same run printed `YouTube scanner: 0 items` and `=== Pipeline
    Complete ===` and exited 0 (backlog #739, measured on 2026-09-10 at 1/64).
    """
    home, _feeds = _cli_home(tmp_path)
    _cli_channels(home, "UCa", "UCb", "UCc")
    feed_stub.outcomes = {"UCa": ["vid_a"], "UCb": 404, "UCc": 500}

    _day, proc = _run_cli(home, 6, "--scan", extra_env=_cli_feed_env(feed_stub))

    assert proc.returncode != 0, (
        f"a run that reached 1 of 3 feeds must not exit 0\n{proc.stdout[-2500:]}")
    assert "Pipeline Complete" not in proc.stdout, (
        "the success banner is what made a blackout indistinguishable\n"
        + proc.stdout[-2500:])
    lowered = proc.stdout.lower()
    assert "degraded" in lowered, proc.stdout[-2500:]
    assert "1" in lowered and "3" in lowered, (
        f"the degraded line must name both counts\n{proc.stdout[-2500:]}")


def test_a_healthy_run_still_exits_zero_and_still_prints_complete(tmp_path, feed_stub):
    """Clause 5: the new failure signal must not fire on a partially-idle day.

    Every configured feed answers 200; two of the three hold no entries, which is
    what an idle channel looks like and is not degradation. Coverage 3/3.
    """
    home, feeds = _cli_home(tmp_path)
    _cli_channels(home, "UCa", "UCb", "UCc")
    feed_stub.outcomes = {"UCa": ["vid_a"], "UCb": [], "UCc": []}

    _day, proc = _run_cli(home, 6, "--scan", extra_env=_cli_feed_env(feed_stub))

    assert proc.returncode == 0, (
        f"three feeds fetched, two idle, must be a normal run\n{proc.stdout[-2500:]}\n"
        f"{proc.stderr[-1500:]}")
    assert "Pipeline Complete" in proc.stdout, proc.stdout[-2500:]
    # The subprocess wrote its state under the scratch HOME, not the in-process
    # `state_mod.STATE_FILE`, so the coverage key is read from where it landed.
    persisted = json.loads((feeds / "scanner-state.json").read_text())
    assert persisted["youtube_coverage"] == {"fetched": 3, "attempted": 3}


# --- Backlog #856: a keyword matches whole words, not substrings --------------

# The `interests.md` topic lines verbatim as of vault commit `752b85e6^` — the
# document one commit *before* #852 appended five bare AI words to `## AI & LLMs`
# — so 64 keywords, duplicates included, loaded by the real loader. It is pinned
# at that shape rather than re-synchronised with today's vault file: every count in
# this section (36 containment admits → 33 whole-word keeps) was measured against
# it, and the #852 section below compares its own copy against it, so the two
# documents differ by exactly the change #852 landed and by nothing else.
# `PROFILE_MD` above cannot
# express this defect: none of its keywords is short enough to hide inside an
# English word, and the defect is exactly that — the robotics keyword `DOF`
# matched the `dof` inside "handoff", which admitted an openclaw Linux-update
# commit, filed it under `robotics`, and scored it 10/10 urgent on the keyword
# path.
INTERESTS_LIVE_MD = """---
title: Interests
---
# Interests

## Robotics
humanoid,actuator,servo,DOF,gait,locomotion,bipedal,quadruped,legged,robot dog,\
unitree,go2,gripper,compliant mechanism,3d printed robot,ros2,gr00t,isaac lab,\
sim to real,imitation learning,behavior cloning,whole-body control,\
dexterous manipulation,gr00t,unitree,nvidia omniverse,nvidia isaacsim,\
unitree go2,unitree r1,unitree g1

## AI & LLMs
qwen,vllm,quantization,gguf,inference,speculative decoding,mixture of experts,\
moe,local llm,llama.cpp,mcp protocol,agent framework,tool use,function calling,\
agentic,orchestration,foundation model,reinforcement learning,embodied ai,\
openclaw

## Voice & TTS
text to speech,tts,voice cloning,voice synthesis,qwen-tts,speech synthesis,\
speech recognition,asr

## Hardware
3d printing,PETG,planetary gear,actuator design,printed robotics,inmoov
"""

# Frozen 2026-09-14/15/16 raw corpus: the items the containment rule admitted,
# with `provenance` and the counts it was cut to. It is a file rather than the
# live `_pipeline` tree because that tree keeps growing — triage counted 21
# admits over the same three dates on 09-16, mid-write, while the settled files
# admit 36 of 267. JSONL, not JSON: `.gitignore` ignores `*.json` and is a
# denied path, so a `.json` fixture would sit untracked and the test would only
# pass in the worktree that generated it.
KEYWORD_ADMITS_FIXTURE = (REPO_ROOT / "tests" / "fixtures" / "intel_pipeline"
                          / "keyword_admits_2026-09-14_16.jsonl")

# The two items that reached the pipeline *only* because a keyword was a
# substring of a bigger word, plus the one true positive that must survive.
HANDOFF_CRON_ITEM = "github:openclaw/openclaw:commit:eec1712a"
HANDOFF_UI_ITEM = "github:openclaw/openclaw:commit:ead35525"
OPENCLAW_ENV_KEYS_ITEM = "github:openclaw/openclaw:issue:146645"
AGIBOT_DOF_ITEM = "github:isaac-sim/IsaacLab:issue:7789"

#: The three rows #2463's address ablation costs out of this corpus, measured 2026-10-09:
#: each carries its only `openclaw` inside a GitHub URL in the issue body — 149706 and
#: 150131 a self-link to `…/issues/45233`, 147886 a link at a docs blob — and no keyword in
#: its title or its prose. The accepted cost of that item, in a frozen corpus.
OPENCLAW_SELF_LINK_ITEMS = {
    "github:openclaw/openclaw:issue:147886",
    "github:openclaw/openclaw:issue:149706",
    "github:openclaw/openclaw:issue:150131",
}

AGIBOT_TITLE = "Agibot/g2 ik7d teleop"
AGIBOT_SUMMARY = ("Integrates AgiBot's `ik_7d` 7-DoF redundant-arm IK solver as an "
                  "out-of-tree Isaac Lab teleoperation environment "
                  "(`Isaac-Teleop-G2-Ik7d-v0`).")
HANDOFF_CRON_SUMMARY = (
    "* fix(cron): honor tool allowlists across harnesses\n"
    "* test(update): simplify managed handoff fixture\n"
    "* test(update): preserve timeout narrowing in fixture cleanup")


def _live_profile(tmp_path):
    """The live keyword lists, through the real loader, from a redirected HOME."""
    (tmp_path / "obsidian" / "interests.md").write_text(INTERESTS_LIVE_MD)
    return profile_mod.load_profile()


def _fixture_corpus():
    """Header record first, then one item per line — see the fixture's own comment."""
    lines = KEYWORD_ADMITS_FIXTURE.read_text().splitlines()
    header = json.loads(lines[0])
    header["items"] = [json.loads(l) for l in lines[1:] if l.strip()]
    return header, [FeedItem.from_dict(r) for r in header["items"]]


def _containment_admits(items, profile):
    """The pre-fix rule, restated so the delta is measured and not remembered."""
    keywords = profile_mod.get_all_keywords(profile)
    return [it for it in items
            if any(k.lower() in f"{it.title} {it.summary}".lower() for k in keywords)]


def test_a_short_keyword_buried_in_a_bigger_word_stops_matching(redirect_paths):
    """Clause 1: the commit message that fired the defect matches nothing.

    Pre-fix this returned the robotics topic with `matched_keywords: ['DOF']`,
    which is what made an openclaw update look like a robotics item.
    """
    profile = _live_profile(redirect_paths)

    matched = profile_mod.keyword_match(
        "fix(update): allow config and service locks before handoff storage "
        "is initiated", profile)

    assert matched == [], (
        "a keyword embedded inside the word 'handoff' still matched: "
        f"{[(t['name'], t['matched_keywords']) for t in matched]}")


def test_a_whole_word_dof_still_matches_the_robotics_topic(redirect_paths):
    """Clause 2: the boundary rule must cost no true positive.

    Both texts are live. `AGIBOT_TITLE`/`AGIBOT_SUMMARY` is the corpus's one
    genuine `DoF` hit (2026-09-15, written as `7-DoF`), and the hyphenated
    `6-DoF` is the spelling the field writes the spec in.
    """
    profile = _live_profile(redirect_paths)

    matched = profile_mod.keyword_match(f"{AGIBOT_TITLE} {AGIBOT_SUMMARY}", profile)
    robotics = [t for t in matched if t["name"] == "robotics"]
    hyphenated = profile_mod.keyword_match("a 6-DoF redundant arm", profile)

    assert robotics, f"the genuine DoF item stopped matching: {matched}"
    assert "DOF" in robotics[0]["matched_keywords"]
    assert [t["matched_keywords"] for t in hyphenated] == [["DOF"]], (
        "the hyphenated spelling must match the robotics topic and nothing else")


def test_a_multi_word_phrase_still_matches_without_a_boundary(redirect_paths):
    """Clause 3: phrases keep plain containment, so prose inflection is not a miss.

    `\\brobot dog\\b` cannot match "robot dogs"; the space is already the
    boundary, and a phrase split by a hyphen ("sim-to-real") is prose too.
    """
    profile = _live_profile(redirect_paths)

    matched = profile_mod.keyword_match(
        "everything we know about robot dogs in 2026", profile)

    assert [t["name"] for t in matched] == ["robotics"]
    assert matched[0]["matched_keywords"] == ["robot dog"]


def test_a_punctuation_bearing_keyword_still_matches(redirect_paths):
    """`llama.cpp` and `qwen-tts` are the profile's keywords with punctuation
    inside. Their edge characters are word characters, so a `\\b` at each end
    bounds the whole keyword — the shape the boundary rule is claimed for.
    """
    profile = _live_profile(redirect_paths)
    keywords = profile_mod.get_all_keywords(profile)

    assert "llama.cpp" in profile_mod.match_keywords(
        "quantising llama.cpp models for the desktop", keywords)
    assert "qwen-tts" in profile_mod.match_keywords(
        "qwen-tts finished the clone in 2.3s", keywords)


def test_stage1_filter_admits_every_item_that_matched_on_a_whole_word(redirect_paths):
    """Clause 4: over the frozen 09-14→09-16 corpus, admission drops from 36 to
    33 and the three losses are the substring-only items — no more, no less.

    The denominator is the fixture's own count, re-measured against the pre-fix
    rule in the same call, so a fixture that quietly changed size cannot leave
    this test green.

    Re-pinned for #2463, which adds one more step to the same ladder and costs three
    further rows. `boundary_admits` below is the rule this test was written for, the
    whole-word match on the unabridged gate text, re-measured rather than remembered:
    36 → 33 is that rule's doing and nothing else. `stage1_filter` then matches the same
    rule on the text with its addresses taken out and admits 30. The three extra losses
    are `OPENCLAW_SELF_LINK_ITEMS` — each an openclaw issue whose only `openclaw` is
    inside a GitHub URL in its own body — which is #2463's accepted cost arriving in a
    frozen corpus, the same shape as the three substring-only losses two rules earlier:
    a keyword's spelling occurring in the text was being read as an interest signal.
    """
    profile = _live_profile(redirect_paths)
    payload, items = _fixture_corpus()

    kept = scoring_mod.stage1_filter(items, profile)
    contained = _containment_admits(items, profile)
    boundary_admits = {it.id for it in items
                       if profile_mod.keyword_match(it.stage1_text(), profile)}
    lost = {it.id for it in items} - {it.id for it in kept}
    kept_ids = {it.id for it in kept}

    assert payload["matched_keywords"] == profile_mod.get_all_keywords(profile), (
        "the keyword list the corpus was frozen against and the keyword list "
        "INTERESTS_LIVE_MD loads are no longer the same list, so the counts "
        "below describe a different profile")
    assert payload["counts"]["containment_admits"] == 36 == len(contained), (
        f"the pre-fix rule admits {len(contained)} of {len(items)} fixture items, "
        f"not the 36 the fixture records")
    assert len(boundary_admits) == 33, (
        f"the whole-word rule on the unabridged gate text admits "
        f"{len(boundary_admits)}, not the 33 this test was written against, so the "
        "step from it to the ablated count below is no longer the one being pinned")
    assert len(kept) == 30, (
        f"36 → 33 on the boundary rule and 33 → 30 on the address ablation, losing "
        f"only the two named sets; {len(kept)} kept, lost {sorted(lost)}")
    assert boundary_admits - kept_ids == OPENCLAW_SELF_LINK_ITEMS, (
        "the address ablation must cost exactly the three self-linked openclaw issues: "
        f"{sorted(boundary_admits - kept_ids)}")
    assert lost == ({HANDOFF_CRON_ITEM, HANDOFF_UI_ITEM, OPENCLAW_ENV_KEYS_ITEM}
                    | OPENCLAW_SELF_LINK_ITEMS), (
        f"the substring-only and address-only admits must be the only losses: "
        f"{sorted(lost)}")
    assert AGIBOT_DOF_ITEM in kept_ids, (
        "the genuine 7-DoF item must still be admitted")


def test_a_substring_only_item_scores_below_the_vault_floor_without_the_model(
        redirect_paths, monkeypatch):
    """Clause 5: on the keyword-fallback path the fabricated match *was* the score.

    Pre-fix, with `INTEL_DISABLE_LLM=1`, this item came back `relevance 10 |
    urgency urgent | category robotics | why 'Matches: DOF'` — above
    `RELEVANCE_FLOOR = 4`, so it would have been written to the vault under
    `knowledge/robotics/`. The model overwrites these fields when it answers
    (clause 5 is about the path where it does not).
    """
    profile = _live_profile(redirect_paths)
    monkeypatch.setenv("INTEL_DISABLE_LLM", "1")
    item = _item(HANDOFF_CRON_ITEM, source="github",
                 title="fix(cron): honor tool allowlists across harnesses (#149375)",
                 summary=HANDOFF_CRON_SUMMARY)

    scored = scoring_mod.stage2_score([item], profile)[0]

    assert vw_mod.below_floor(scored), (
        f"a substring-only match still clears the floor: {scored.relevance}/10 "
        f"{scored.urgency} {scored.category} — {scored.why}")
    assert scored.relevance < vw_mod.RELEVANCE_FLOOR
    assert scored.urgency == "low"
    assert scored.category == "general"
    assert "DOF" not in scored.why


def test_a_whole_word_item_still_scores_urgent_on_the_keyword_path(redirect_paths,
                                                                   monkeypatch):
    """The control clause 5 needs: below-floor must not mean everything-scores-1.

    The same env-disabled path, on the real robotics item: robotics has no
    declared weight, so the keyword fallback is weight 1.0 × 10 = 10, urgent,
    category robotics, and it is written.
    """
    profile = _live_profile(redirect_paths)
    monkeypatch.setenv("INTEL_DISABLE_LLM", "1")
    item = _item(AGIBOT_DOF_ITEM, source="github",
                 title=AGIBOT_TITLE, summary=AGIBOT_SUMMARY)

    scored = scoring_mod.stage2_score([item], profile)[0]

    assert scored.relevance == 10 and not vw_mod.below_floor(scored)
    assert scored.urgency == "urgent" and scored.category == "robotics"
    # generate_why emits `list(set(...))`, whose order varies with the process
    # hash seed, so the set is what is pinned — this item's text carries both
    # `DOF` and `Isaac Lab`.
    assert scored.why.startswith("Matches: ")
    assert set(scored.why[len("Matches: "):].split(", ")) == {"isaac lab", "DOF"}


def test_a_vault_path_no_longer_files_a_substring_only_item_under_robotics(redirect_paths):
    """The other route a fabricated match took: `determine_vault_path` also
    consults `keyword_match`, so a false robotics match misfiles an unrelated
    YouTube note into `knowledge/robotics/`."""
    profile = _live_profile(redirect_paths)
    substring_item = ScoredItem(
        id="yt-handoff", source="youtube",
        title="Fixing handoff storage locks in the update service",
        url="https://example.com/yt-handoff",
        summary="why managed updates fail during service activation",
        discovered_at="2026-09-11T00:00:00Z", relevance=6, urgency="morning",
        why="Matches: DOF", category="robotics")
    whole_word_item = ScoredItem(
        id="yt-dof", source="youtube", title="A 6-DoF arm teleop session",
        url="https://example.com/yt-dof", summary="teleop retargeting",
        discovered_at="2026-09-11T00:00:00Z", relevance=6, urgency="morning",
        why="Matches: DOF", category="robotics")

    substring_path = vw_mod.determine_vault_path(substring_item, profile)
    whole_word_path = vw_mod.determine_vault_path(whole_word_item, profile)

    assert substring_path.parts[-2:] == ("feeds", "youtube-uncategorized.md"), (
        f"a substring-only match still routes to {substring_path}")
    assert whole_word_path.parts[-2:] == ("robotics", "youtube-digest.md"), (
        f"the genuine match must keep its topic note, got {whole_word_path}")


#: One topic for the routing assertions below: `inference`, at a weight no other
#: keyword in this file's fixtures reaches.
ROUTING_PROFILE = {"topics": [{"name": "ai-llms", "weight": 0.9,
                               "keywords": ["inference"]}]}


def _routed(source: str, title: str, summary: str, **over) -> ScoredItem:
    """A scored row for a non-YouTube source, which no scanner gives a
    `gate_description` (#2241 kept that field for the one scanner with pre-strip text).
    """
    return ScoredItem(id=f"{source}:o/r:1", source=source, title=title,
                      url=over.pop("url", "https://github.com/o/r/pull/1"),
                      summary=summary, discovered_at="2026-10-07T23:00:00Z",
                      relevance=6, urgency="morning", why="Matches: inference",
                      projects=[], category="ai-llms", **over)


def test_routing_the_gate_text_moves_no_other_source_path():
    """Clause 4 (#2380): only the YouTube branch of `determine_vault_path` reads
    `stage1_text()`. arXiv and Hacker News still route on `title + " " + summary` — the
    topic note with the keyword present, the uncategorized feed with it absent — GitHub
    routes by repo and type and consults no keyword at all, and an arXiv row whose
    keyword sat only in a `gate_description` (a shape no non-YouTube scanner produces
    today) would still take the feed file. Widening the text is therefore confined to
    the one branch that had the split, and no other source's destination moves."""
    keyword_in = "Inference serving: batching and KV reuse"
    keyword_out = "A note about sourdough hydration"

    assert vw_mod.determine_vault_path(
        _routed("arxiv", keyword_in, "Paper text"), ROUTING_PROFILE).parts[-2:] == (
        "ai-llms", "papers.md")
    assert vw_mod.determine_vault_path(
        _routed("arxiv", keyword_out, "Paper text"), ROUTING_PROFILE).parts[-2:] == (
        "feeds", "arxiv-uncategorized.md")
    assert vw_mod.determine_vault_path(
        _routed("hackernews", "Show HN: a batching proxy", keyword_in),
        ROUTING_PROFILE).parts[-2:] == ("ai-llms", "news.md")
    assert vw_mod.determine_vault_path(
        _routed("hackernews", "Show HN: a bread timer", keyword_out),
        ROUTING_PROFILE).parts[-2:] == ("feeds", "hn-uncategorized.md")

    # GitHub never asks `keyword_match`, so a keyword present or absent is the same path.
    github_kwargs = {"source_tags": ["pr"]}
    assert (vw_mod.determine_vault_path(
        _routed("github", keyword_in, "Body", **github_kwargs), ROUTING_PROFILE)
        == vw_mod.determine_vault_path(
            _routed("github", keyword_out, "Body", **github_kwargs), ROUTING_PROFILE))
    assert vw_mod.determine_vault_path(
        _routed("github", keyword_in, "Body", **github_kwargs),
        ROUTING_PROFILE).parts[-2:] == ("r", "prs.md")

    # The one case the widened text could have moved: an arXiv row carrying gate text
    # and no keyword in its stored summary. It does not, because the widening is in the
    # YouTube branch and nowhere else.
    gate_only = _routed("arxiv", keyword_out, "Paper text",
                        gate_description=keyword_in)
    assert gate_only.stage1_text().endswith(keyword_in)
    assert vw_mod.determine_vault_path(gate_only, ROUTING_PROFILE).parts[-2:] == (
        "feeds", "arxiv-uncategorized.md")


def test_the_cli_drops_a_substring_only_item_before_the_day_file(tmp_path):
    """The process boundary the unit tests cannot cross: the `python -m
    intel_pipeline` subprocess autonomy task #30 spawns, its own HOME, the
    interests file read from disk by the real loader, and the keyword-fallback
    path with the engine off. One raw day, two items — only the genuine 7-DoF
    one may reach the day file.
    """
    home, feeds = _cli_home(tmp_path)
    (home / "obsidian" / "interests.md").write_text(INTERESTS_LIVE_MD)
    today = _today_str()
    (feeds / "raw" / f"{today}.jsonl").write_text("\n".join([
        _item(HANDOFF_CRON_ITEM, source="github",
              title="fix(cron): honor tool allowlists across harnesses (#149375)",
              summary=HANDOFF_CRON_SUMMARY).to_json(),
        _item(AGIBOT_DOF_ITEM, source="github",
              title=AGIBOT_TITLE, summary=AGIBOT_SUMMARY).to_json(),
    ]) + "\n")

    day, proc = _run_cli(home, 6, "--score", extra_env={"INTEL_DISABLE_LLM": "1"})

    assert proc.returncode == 0, proc.stderr[-2000:]
    rows = [json.loads(l) for l in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines() if l.strip()]

    assert [r["id"] for r in rows] == [AGIBOT_DOF_ITEM], (
        "the handoff-substring item must be dropped before scoring, and the "
        f"genuine DoF item must survive: {rows}\n{proc.stdout[-2000:]}")
    assert (rows[0]["relevance"], rows[0]["category"]) == (10, "robotics"), (
        f"the surviving item keeps its keyword-fallback grade: {rows[0]}")


# --- Backlog #852: the keyword list has to reach AI-aggregate titles -----------
#
# `## AI & LLMs` in `~/obsidian/interests.md` listed only compound phrases ("agent
# framework", "mcp protocol", "local llm"), and `keyword_match` tests each listed
# phrase literally, so a well-formed AI headline that never spelled a phrase out
# was dropped by `stage1_filter` before `stage2_score` — the model #570 exists to
# add — could ever see it. Measured on the settled raw day files beforehand: stage 1
# kept 0 of 35 YouTube items on 09-10 and 0 of 9 on 09-17, and all 18 YouTube
# titles carrying an AI word across 09-10/09-13/09-16 matched zero keywords — on the
# title alone *and* on title + summary, which is the text `stage1_filter` tests.
# YouTube is where it bites hardest, because #1155 leaves those rows with an empty
# summary, so the title is the only thing that can match.
#
# Vault commit `752b85e6` (2026-09-20) appended `agent`, `llm`, `mcp`, `openai`,
# `ai` to that line — 69 keywords, 67 distinct — and the whole-word rule #856
# landed is what makes listing a two-letter keyword like `ai` safe at all. The same
# probes afterwards: YouTube kept 8 of 24 on 09-16 (was 3) and 4 of 9 on 09-17
# (was 0), and the 8 AI-titled 09-09 items that printed False all print True.
#
# What is pinned below is the code half the vault edit depends on: the loader
# reading the real file, the gate's keep/drop on the two titles the acceptance
# names, and the `python -m intel_pipeline` process autonomy task #30 spawns. No
# `**Weight:**` is set anywhere here — a weight below 0.4 skips the stage-2 model
# call *and* cannot clear `vault_writer.RELEVANCE_FLOOR`, so it is an off switch,
# and relative weighting is Alan's call (#570 defect 3 says the same about the
# vocabulary itself, which is why the needs-human half of this item stays open
# after these tests land).

# INTERESTS_LIVE_MD plus the five words. Building the widened document as a
# substitution on the narrower one — rather than pasting a second interests.md —
# is what makes each comparison below one vocabulary against its own predecessor.
INTERESTS_852_MD = INTERESTS_LIVE_MD.replace(
    "reinforcement learning,embodied ai,openclaw\n",
    "reinforcement learning,embodied ai,openclaw,agent,llm,mcp,openai,ai\n")

# The five, and nothing more. `agi` and `skill` were deliberately not added: #570
# defect 3 warns that a broad AI vocabulary admits AI-headline noise, so widening
# this list further is a decision about what the pipeline cares about, not a
# recall fix.
NEW_AI_WORDS = ("agent", "llm", "mcp", "openai", "ai")

# The three titles the acceptance names, each one a real feed row with the
# `id`, empty `summary` (#1155) and channel-derived `source_tags` the scanner
# wrote. "Explains" and "Training" both contain `ai` inside a word — they are the
# two junk items the triage measured when it warned that the cheap half of this fix
# was unsafe without a boundary rule. "Why green rebar?" (2026-09-09, a YouTube
# Short about concrete reinforcement) matches no keyword under either vocabulary,
# and it arrives carrying a `source_tag`, which is the field #570 found opening the
# gate for every item a scanner emitted.
MCP_APPS_ITEM = "youtube:UCLKPca3kwwd-B59HNr-_lvA:waI44NP1abk"
MCP_APPS_TITLE = "Rebuilding the web for agents — Liad Yosef, MCP Apps"
LANTERN_ITEM = "youtube:UCTAgbu2l6_rBKdbTvEodEDw:coGsFZBfFz4"
LANTERN_TITLE = "LANTERNS Explains Why Guy Gardner Is the Green Lantern"
GREEN_REBAR_ITEM = "youtube:UCKqKiBDpq9j29bXbBx0cfOw:H-3SHxqsXlQ"
GREEN_REBAR_TITLE = "Why green rebar?"

# All 8 titles the item's probe names — every 2026-09-09 YouTube title carrying an
# AI word that matched zero keywords, verbatim from
# `_pipeline/.../feeds/intel-2026-09-09.jsonl`. Each row's `summary` is empty
# (#1155), so the title is the whole match text.
PROBE_09_09_TITLES = [
    "AI Just Did the Impossible: Reversed Human Aging",
    "Should you ask Astra to do this? #AGI #thisisAGI #openai #astra",
    "OpenAI JUST solved math....",
    "Abstraction Agent: LLM Engineers New State Space Geometry",
    "The Universal Remote Control for AI — Alex Hancock, Block",
    "MCP Apps: Give the Model Data, Give the User a UI — Dustin Mihalik, Indeed",
    "How long can your skills be before your agent forgets what you told it? "
    "— Laurie Voss, Arize AI",
    "500 Skills, Zero Fine-Tuning: LinkedIn's Playbook for AI Agents "
    "— Ajay Prakash, LinkedIn",
]


def _ai852_profile(tmp_path):
    """`load_profile()` on the interests.md #852 landed, from a redirected HOME."""
    (tmp_path / "obsidian" / "interests.md").write_text(INTERESTS_852_MD)
    return profile_mod.load_profile()


def _feed_video(item_id, title, tags):
    """One of the three real rows above, reconstructed with the fields the feed
    row actually carries: no summary, and the channel's own source tag."""
    return _item(item_id, source="youtube", title=title, summary="", tags=[tags])


@pytest.mark.live_vault
def test_the_interests_md_the_pipeline_loads_carries_the_bare_ai_words():
    """Clause 1, through the real loader from the real vault file.

    Not from a copy in this file: the defect was that the vocabulary *on disk*
    could not reach an AI-aggregate title, so the assertion has to run against the
    file `load_profile()` reads. Marked `live_vault` because the gate's hard
    `tests` rung deselects it — interests.md is under a person's pen between
    rounds, and this is the one assertion here that is not closed under the diff.
    Each of the five must also sit on the `## AI & LLMs` topic specifically: a bare
    word listed only under another topic files an AI item in the wrong note.
    """
    profile = profile_mod.load_profile()
    keywords = {k.lower() for k in profile_mod.get_all_keywords(profile)}
    ai_line = {k.lower() for k in
               [t["keywords"] for t in profile["topics"]
                if t["name"] == "ai-llms"][0]}

    missing = [w for w in NEW_AI_WORDS if w not in keywords]
    assert not missing, (
        f"interests.md loads without {missing}, so a title like "
        f"{MCP_APPS_TITLE!r} is dropped by stage1_filter before stage2_score ever "
        "sees it")
    off_topic = [w for w in NEW_AI_WORDS if w not in ai_line]
    assert not off_topic, (
        f"{off_topic} must belong to the `## AI & LLMs` topic, not merely to some "
        f"topic, or the item is filed under the wrong note: {sorted(ai_line)[-8:]}")


def test_the_five_bare_ai_words_match_their_own_words_and_nobody_elses(
        redirect_paths):
    """Clause 2 under the widened vocabulary: `ai` is a keyword now, and the
    whole-word rule is the only reason that is not a substring wildcard.

    `ai` (2 characters) and `mcp` (3) are the shapes the clause names. The two junk
    titles both contain `ai` inside a word and must match nothing; `local llm` must
    still match as a phrase, so the boundary rule was not bought by breaking every
    multi-word keyword.
    """
    profile = _ai852_profile(redirect_paths)
    keywords = profile_mod.get_all_keywords(profile)

    assert len(keywords) == 69, (
        "this file's copy of interests.md must hold INTERESTS_LIVE_MD's 64 "
        f"keywords plus the five, or it is not the vocabulary #852 landed: {len(keywords)}")

    on_topic = profile_mod.keyword_match(
        "Connect AI to Billions of Legal Documents", profile)
    assert [t["matched_keywords"] for t in on_topic] == [["ai"]], (
        f"the two-letter keyword must match its own word and no other topic: {on_topic}")
    assert on_topic[0]["name"] == "ai-llms"
    assert profile_mod.keyword_match("MCP Apps for the browser", profile)[0][
        "matched_keywords"] == ["mcp"], (
        "the three-letter keyword must match its own word")

    for junk, item_id in ((GREEN_REBAR_TITLE, GREEN_REBAR_ITEM),
                          (LANTERN_TITLE, LANTERN_ITEM),
                          ("Training Taste", "training-taste")):
        assert profile_mod.keyword_match(junk, profile) == [], (
            f"{junk!r} is the item the containment rule admitted via `ai` inside a "
            f"word ({item_id}); it must still match nothing")

    phrase = profile_mod.keyword_match(
        "quantising a local llm for the desktop", profile)
    assert [t["matched_keywords"] for t in phrase] == [["local llm", "llm"]], (
        "the existing phrase must still match verbatim — joined here by the new "
        f"bare `llm` inside it, which is the expected overlap: {phrase}")


def test_the_item_probe_titles_that_printed_false_now_all_match(redirect_paths):
    """The 8-item probe this item was filed on, re-run against the widened list.

    These are the titles from `feeds/intel-2026-09-09.jsonl` whose `False` the item
    recorded ("all 21 YouTube items scored 1/10, and 8 of those 21 titles contain an
    obvious AI/agent word while matching zero keywords"). Re-running the item's own
    command against today's vault prints True for all 8; this pins the same claim
    without reaching for `_pipeline`, which keeps moving.
    """
    profile = _ai852_profile(redirect_paths)

    unmatched = [t for t in PROBE_09_09_TITLES
                 if not profile_mod.keyword_match(t, profile)]
    assert not unmatched, (
        f"these on-topic AI titles still match no keyword: {unmatched}")


def test_the_loaded_profile_keeps_the_ai_video_and_still_drops_the_rebar(
        redirect_paths):
    """Clause 3 and the surviving half of clause 4, across the gate.

    `load_profile()` on the interests.md #852 landed, then `stage1_filter` on the
    three real feed rows. The MCP Apps title spells "agents" with an s and never
    says "agent framework" or "mcp protocol", so under INTERESTS_LIVE_MD's 64
    keywords it is dropped — the premise leg below is what stops this test passing
    if the hole ever closes somewhere else. The rebar Short is the item the gate
    exists to catch, and it carries a `source_tag`: an item whose title and summary
    match no keyword must be dropped even so.
    """
    after = _ai852_profile(redirect_paths)
    before = _live_profile(redirect_paths)
    videos = [_feed_video(MCP_APPS_ITEM, MCP_APPS_TITLE, "aiDotEngineer"),
              _feed_video(LANTERN_ITEM, LANTERN_TITLE, "Nerdist"),
              _feed_video(GREEN_REBAR_ITEM, GREEN_REBAR_TITLE, "buildwitt")]

    kept_before = {it.id for it in scoring_mod.stage1_filter(videos, before)}
    kept_after = {it.id for it in scoring_mod.stage1_filter(videos, after)}

    assert MCP_APPS_ITEM not in kept_before, (
        "the premise stopped holding: the 64-keyword vocabulary already keeps this "
        "item, so the recall hole this section pins is closed elsewhere")
    assert kept_after == {MCP_APPS_ITEM}, (
        f"only the AI video may survive stage 1; the rebar Short and the "
        f"substring-only `ai` titles must not: {sorted(kept_after)}")
    assert kept_before <= kept_after, (
        "widening a keyword list may only add admits — every new word is ANDed "
        f"with a whole-word test, never ORed with a wider match; lost "
        f"{sorted(kept_before - kept_after)}")


def test_the_cli_keeps_the_ai_video_into_the_day_file(tmp_path):
    """The process boundary the unit tests cannot cross.

    `python -m intel_pipeline --score`: the subprocess autonomy task #30 spawns,
    its own HOME, the interests file read from disk by the real loader, and the
    keyword-fallback path with the engine off. One raw day, the three real feed
    rows — only the AI video may reach the day file, and it must keep the grade the
    keyword path gives it rather than being silently down-rated on its way to the
    writer.
    """
    home, feeds = _cli_home(tmp_path)
    (home / "obsidian" / "interests.md").write_text(INTERESTS_852_MD)
    (feeds / "raw" / f"{_today_str()}.jsonl"
     ).write_text("\n".join([
         _feed_video(MCP_APPS_ITEM, MCP_APPS_TITLE, "aiDotEngineer").to_json(),
         _feed_video(LANTERN_ITEM, LANTERN_TITLE, "Nerdist").to_json(),
         _feed_video(GREEN_REBAR_ITEM, GREEN_REBAR_TITLE, "buildwitt").to_json(),
     ]) + "\n")

    day, proc = _run_cli(home, 6, "--score", extra_env={"INTEL_DISABLE_LLM": "1"})

    assert proc.returncode == 0, proc.stderr[-2000:]
    rows = [json.loads(line) for line in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines() if line.strip()]

    assert [r["id"] for r in rows] == [MCP_APPS_ITEM], (
        f"the AI video must reach the day file and the two junk-shaped ones must "
        f"be dropped before scoring: {rows}\n{proc.stdout[-2000:]}")
    assert (rows[0]["relevance"], rows[0]["category"]) == (10, "ai-llms"), (
        f"the surviving item keeps the keyword-fallback grade, filed under its own "
        f"topic: {rows[0]}")

# --- autonomy task #30's own text (#853 finding 2) -------------------------------
#
# `autonomy/30-intelligence-pipeline-scan-score.md` is the operating instruction the
# scheduled worker reads, and its prose is what clauses 3 and 4 are about. Same
# convention as tests/test_automod_doc_claims.py: fail when the vault is present and
# the claim is stale, skip only when the vault is genuinely absent.

AUTONOMY_TASK_30 = Path.home() / "obsidian" / "autonomy" / (
    "30-intelligence-pipeline-scan-score.md")


def _task_30_text() -> str:
    if not AUTONOMY_TASK_30.exists():
        pytest.skip(f"no vault checkout at {AUTONOMY_TASK_30.parent}")
    return AUTONOMY_TASK_30.read_text(encoding="utf-8")


def test_autonomy_task_30_names_the_scorer_that_ships():
    """Clause 3: the task file names the model that scores, and claims no 122B.

    `scoring.py:43-45` sends model `"primary"` to `localhost:8096/v1/chat/completions`,
    and that endpoint answers `{"id": "Qwen3.8-Flash-Next-nvfp4"}` (re-read live at
    `/v1/models` on 2026-09-22). The worker running this task reads this file, so a
    stale model name in it is what makes a later run re-derive #570 from scratch.
    """
    text = _task_30_text()

    assert "122B" not in text, (
        "the task still names the retired scorer:\n"
        + "\n".join(line for line in text.splitlines() if "122B" in line))
    assert "`primary`" in text, "the task never names the model that scores"
    assert "Qwen3.8-Flash-Next-nvfp4" in text, (
        "the task does not name the model behind `primary`")
    front = text.split("---")[1] if text.startswith("---") else ""
    assert "primary" in front, (
        "the front-matter `description:` is what the scheduler board and the MCP "
        f"reader show, and it does not name the scorer:\n{front}")


def test_autonomy_task_30_states_the_write_floor():
    """Clause 4: stage 4 and Notes state the floor gate; the stale lines are gone.

    `vault_writer.py:44` is the 4, and the writer prints
    `Held N item(s) below relevance floor 4` — the file has to say the same thing.
    """
    text = _task_30_text()

    for stale in ("writes all scored items", "No threshold"):
        assert stale not in text, (
            f"the task still teaches {stale!r}:\n"
            + "\n".join(line for line in text.splitlines() if stale in line))
    assert "vault_writer.RELEVANCE_FLOOR" in text, (
        "the task never names the constant that gates writes")
    assert "(4)" in text, "the task does not state the floor's value"


def test_autonomy_task_30_still_parses_as_scheduler_config():
    """The seam another process reads: the prose edit must not damage the schema.

    This file is live configuration — `autonomy._parse_task_file` feeds the scheduler
    and the Mission Control board. A rewrite that renames `id:` to `task_id:` or drops
    `timeout_seconds:` leaves the task dispatching on defaults, or listed on a board
    with values only one reader can see, with nothing red about it. So the schema is
    asserted, not assumed.
    """
    if not AUTONOMY_TASK_30.exists():
        pytest.skip(f"no vault checkout at {AUTONOMY_TASK_30.parent}")
    from app import autonomy

    parsed = autonomy._parse_task_file(AUTONOMY_TASK_30)
    assert parsed is not None, "the scheduler's parser returns nothing for task 30"
    assert not parsed.get("_yaml_broken"), (
        "task 30 parses degraded: the scheduler then recovers fields by regex, and a "
        "degraded read can silently drop the schedule or the turn budget")

    for field, expected in {"id": 30, "skill_name": "intelligence-pipeline",
                            "frequency": "daily", "timeout_seconds": 1800,
                            "agent_id": "researcher"}.items():
        assert parsed.get(field) == expected, (
            f"task 30 lost or changed {field}: want {expected!r}, "
            f"got {parsed.get(field)!r}")
    assert parsed["body"].strip(), "task 30 has no body for the worker to read"


# --- Backlog #1380: an item the call cap left ungraded is not a written item ----
#
# `stage2_score` assigned `_keyword_fallback`'s score *before* it decided whether to
# spend a model call, and the fallback is `max_weight * 10` against a profile where
# no topic sets `**Weight:**` — so every whole-word match scored the loader's 1.0
# default × 10 = 10. Measured over `intel-2026-09-22.jsonl`: 258 stage-1 survivors
# against `LLM_MAX_CALLS = 40`, relevance `{10: 222, 9: 10, 8: 5, 6: 2, 3: 2, 2: 12,
# 1: 5}`, 40 rows carrying a model `why` and 218 carrying `Matches: <topic>`. Cross-
# referenced against `vault-written.json`: 104 writes, **101 of them keyword-only at
# relevance 10**, and of the 19 items `RELEVANCE_FLOOR` held, 0 were keyword-only —
# the floor is arithmetically inert on an ungraded item, which scores exactly 10 or
# exactly 1 and never anything between 4 and 10. The run summary made that day read
# as fully graded, because `LLM scored {graded} of {calls}` prints "40 of 40":
# `calls` is the budget, not the survivor count.
#
# The fix is by *cause*, not magnitude: each scored item carries `grade_source`
# naming what produced its relevance, and the writer bars exactly
# `call_cap` — eligible for a call, budget already spent. `no_usable_grade` and
# `keyword` keep writing, because the case below named `INTEL_DISABLE_LLM=1` is what
# the keyword fallback exists for, and a bar that reached it turns an engine outage
# into a zero-write day.
#
# Deliberately untouched then; #2092 documented it instead of changing it. A
# `**Weight:**` at or below `LLM_KEYWORD_THRESHOLD` — 0.3, not the ~0.4 this comment
# used to say, and 0.34 still gets its call — skips the stage-2 call *and* leaves a
# keyword score that cannot clear the floor, so weights are an off switch and their
# relative values are Alan's call (see the #852 note above). The sentence now sits
# in `interests.md` beside the field format, and the run prints the
# `SWITCHED_OFF_MARK` line for any such topic loaded: the nodes at the bottom of
# this file pin both, and the one of them that reads the vault file keeps the prose
# honest about the two numbers this paragraph names.

CAP_OUTCOMES = ("model", "no_usable_grade", "call_cap", "keyword")


def _knowledge_text(tmp_path) -> str:
    root = tmp_path / "obsidian" / "knowledge"
    return "\n".join(p.read_text() for p in root.rglob("*.md")) if root.exists() else ""


def test_stage2_score_names_which_outcome_produced_each_relevance(redirect_paths):
    """Clause 1: four outcomes, one run, and two of them score identically.

    `max_llm_calls=2` over four items: the first is asked and answers with a usable
    5; the second is asked and answers 97, which `_clamp_relevance` refuses as a
    failed grade; the third is eligible but the budget is spent; the fourth matches
    only the 0.2-weight Wearables topic, so stage 2 never considers asking. Their
    relevance is 5, 9, 9, 2 — and the two 9s are the point: identical numbers with
    different causes, one of which must never be written.
    """
    profile = _profile(redirect_paths)

    def model(prompt):
        model.n += 1
        return _reply(relevance=97 if model.n == 2 else 5)(prompt)
    model.n = 0

    scored = scoring_mod.stage2_score(
        [_item("asked-clean", source="youtube", title="vllm speculative decoding",
               summary="vllm"),
         _item("asked-junk", source="youtube", title="vllm mixture of experts",
               summary="vllm"),
         _item("cap-refused", source="youtube", title="vllm quantization notes",
               summary="vllm"),
         _item("never-eligible", source="youtube", title="IMU wrist calibration",
               summary="imu drift on the wrist mount")],
        profile, llm_call=model, max_llm_calls=2)

    assert [s.grade_source for s in scored] == list(CAP_OUTCOMES)
    assert [s.relevance for s in scored] == [5, KW_SCORE_09, KW_SCORE_09, 2], (
        "the junk grade must keep the fallback score, as it did before #1380; only "
        f"the cause it is filed under is new: {[s.relevance for s in scored]}")
    assert scoring_mod.stage2_score.last_cap_refused == 1
    assert scoring_mod.stage2_score.last_llm_calls == 2
    assert set(CAP_OUTCOMES) == {models_mod.GRADE_MODEL,
                                 models_mod.GRADE_NO_USABLE_GRADE,
                                 models_mod.GRADE_CALL_CAP,
                                 models_mod.GRADE_KEYWORD}


def test_write_all_to_vault_refuses_the_item_the_call_cap_left_ungraded(redirect_paths,
                                                                       capsys):
    """Clause 2, across the seam the unit tests cannot fake: the day file.

    One item graded 6 and one left at the keyword 9 by a 1-call budget, both above
    `RELEVANCE_FLOOR = 4` — so the floor is *not* what holds the second one, and the
    only thing that can is `refused_by_call_cap`. The score then goes out through
    `to_json` and comes back through `load_scored_items`, because in production the
    writer is a different process from the scorer.
    """
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=6)
    scored = scoring_mod.stage2_score(
        [_item("graded", source="youtube", title="vllm speculative decoding",
               summary="vllm"),
         _item("ungraded", source="youtube", title="vllm mixture of experts",
               summary="vllm")],
        profile, llm_call=llm, max_llm_calls=1)

    assert [s.grade_source for s in scored] == ["model", "call_cap"]
    assert [s.relevance for s in scored] == [6, KW_SCORE_09]

    day = _write_day(redirect_paths, scored)
    reloaded = vw_mod.load_scored_items(day)
    assert [vw_mod.refused_by_call_cap(i) for i in reloaded] == [False, True], (
        "the cause did not survive the JSONL round trip")

    written = vw_mod.write_all_to_vault(day)

    assert written == 1, "the ungraded item was written"
    assert _knowledge_sections(redirect_paths) == 1
    text = _knowledge_text(redirect_paths)
    assert "https://example.com/ungraded" not in text
    assert "https://example.com/graded" in text
    out = capsys.readouterr().out
    assert "Held 1 item(s) the stage-2 model was never asked about" in out, out


def test_run_summary_names_the_survivors_the_call_cap_never_asked(redirect_paths,
                                                                 capsys):
    """Clause 3: `LLM scored 40 of 40` was the sentence that hid 218 items.

    Four eligible survivors, a 2-call budget. The old summary printed "LLM scored 2
    of 2 items it was asked about", which is true and useless: it names the budget,
    not the day. The gap must be its own figure, and the graded line must not be
    able to read as a full grading of the four.
    """
    profile = _profile(redirect_paths)
    items = [_item(f"v{i}", source="youtube", title="vllm thing", summary="vllm")
             for i in range(4)]

    scored = scoring_mod.run_scoring_pipeline(items, profile,
                                              llm_call=RecordingLLM(relevance=6),
                                              max_llm_calls=2)

    out = capsys.readouterr().out
    assert len(scored) == 4
    assert "LLM scored 2 of 2 items it was asked about" in out
    assert "NEVER ASKED: 2 of 4" in out, out
    assert "stage-2 call budget of 2" in out, out
    assert "LLM scored 4" not in out, "the graded line still reads as a full grading"


def test_a_day_the_call_cap_reaches_no_prints_no_unasked_figure(redirect_paths, capsys):
    """Guards the line above against passing by always printing something.

    The same four items with a 4-call budget: every survivor is asked, so there is
    no gap to name and the summary must say nothing about one.
    """
    profile = _profile(redirect_paths)
    items = [_item(f"v{i}", source="youtube", title="vllm thing", summary="vllm")
             for i in range(4)]

    scoring_mod.run_scoring_pipeline(items, profile,
                                     llm_call=RecordingLLM(relevance=6),
                                     max_llm_calls=4)

    out = capsys.readouterr().out
    assert "LLM scored 4 of 4 items it was asked about" in out
    assert "NEVER ASKED" not in out, out


def test_a_model_outage_still_writes_every_keyword_graded_item(redirect_paths,
                                                              monkeypatch, capsys):
    """Clause 4, the purpose clause: the bar is scoped to cap overflow.

    Five eligible items, a 2-call budget, and the engine off by env — the shape of a
    batch run taken while the model is down. Not one of the five may be filed as
    `call_cap`, because the model was not run short of calls, it was never asked to
    run at all; and all five must reach the vault at the keyword fallback score the
    sibling test above pins at 10/urgent for the scorer alone. A bar that leaked into
    this path would turn an engine outage into a zero-write day.
    """
    profile = _profile(redirect_paths)
    monkeypatch.setenv("INTEL_DISABLE_LLM", "1")
    items = [_item(f"k{i}", source="youtube", title="vllm speculative decoding",
                   summary="vllm") for i in range(5)]

    scored = scoring_mod.stage2_score(items, profile, max_llm_calls=2)

    assert scoring_mod.stage2_score.last_llm_calls == 0
    assert scoring_mod.stage2_score.last_cap_refused == 0
    assert {s.grade_source for s in scored} == {"keyword"}

    written = vw_mod.write_all_to_vault(_write_day(redirect_paths, scored))

    assert written == 5, "an engine outage must not become a zero-write day"
    out = capsys.readouterr().out
    assert "never asked about" not in out.lower(), out


def test_a_feed_file_predating_the_grade_cause_still_writes(redirect_paths):
    """The default on a missing `grade_source` is a behaviour, not a label.

    `intel-<date>.jsonl` files written before #1380 carry no cause at all. Were the
    missing key read as `call_cap`, re-running `--write` over such a day would write
    nothing — the zero-write day this change must never cause — so both directions
    are pinned: a cause that is there survives the round trip, and one that is not
    there is `keyword`, which is writable.
    """
    graded = ScoredItem(**{**_item("rt1", source="youtube", title="vllm thing",
                                   summary="vllm").to_dict(),
                           "relevance": 6, "urgency": "morning",
                           "why": "Directly relevant", "projects": [],
                           "category": "ai-llms", "grade_source": "model"})
    assert "call_cap" not in graded.to_json()
    assert ScoredItem.from_json(graded.to_json()).grade_source == "model"

    legacy = {**_item("rt2", source="youtube", title="vllm thing",
                      summary="vllm").to_dict(), "relevance": 10,
              "urgency": "urgent", "why": "Matches: vllm", "projects": [],
              "category": "ai-llms"}
    assert "grade_source" not in legacy
    day = "2026-09-11"
    (redirect_paths / "lloyd" / "_pipeline" / "vault-derived" / "memory" / "feeds"
     / f"intel-{day}.jsonl").write_text(json.dumps(legacy) + "\n")

    reloaded = vw_mod.load_scored_items(day)

    assert [i.grade_source for i in reloaded] == ["keyword"]
    assert not vw_mod.refused_by_call_cap(reloaded[0])
    assert vw_mod.write_all_to_vault(day) == 1


def test_cli_run_past_the_call_cap_writes_only_what_the_model_graded(tmp_path):
    """The whole acceptance check, across both real process boundaries.

    `python -m intel_pipeline --score` is the process autonomy task #30 spawns, and
    the model is a loopback HTTP peer; `--write` then runs as a **second** process,
    which is what makes this the seam test rather than a unit test with extra steps:
    `write_all_to_vault` re-reads `intel-<date>.jsonl` from disk, so a cause held
    only in the scoring process would be absent exactly where the refusal has to
    act. `LLM_MAX_CALLS + 2` eligible items, the stub grading each 6 — above the
    floor — so every refusal is attributable to the cap and to nothing else. The home
    carries the seen ids a real dedup state holds, because
    `vault_writer.state_loss_suspected` refuses an over-100-row day whose
    `scanner-state.json` is empty and a day at the #4117 budget is over that floor by
    itself — unseeded, this node would be testing that guard rather than the cap.
    """
    home, feeds = _cli_home(tmp_path)
    _seed_dedup_state(feeds)
    today = _today_str()
    cap = scoring_mod.LLM_MAX_CALLS
    items = [_item(f"yt{i}", source="youtube", title="vllm speculative decoding",
                   summary="vllm") for i in range(cap + 2)]
    (feeds / "raw" / f"{today}.jsonl").write_text(
        "\n".join(i.to_json() for i in items) + "\n")

    day, score_proc = _run_cli(home, 6, "--score")

    assert score_proc.returncode == 0, score_proc.stderr[-2000:]
    rows = [json.loads(l) for l in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines() if l.strip()]
    assert len(rows) == cap + 2
    causes = [r["grade_source"] for r in rows]
    assert causes.count("model") == cap, "the budget did not get spent before it cut off"
    assert causes.count("call_cap") == 2
    assert f"NEVER ASKED: 2 of {cap + 2}" in score_proc.stdout, score_proc.stdout[-1500:]

    day2, write_proc = _run_cli(home, 6, "--write")

    assert day2 == day and write_proc.returncode == 0, write_proc.stderr[-2000:]
    assert "Held 2 item(s) the stage-2 model was never asked about" in write_proc.stdout
    knowledge = home / "obsidian" / "knowledge"
    assert sum(_entries(p) for p in knowledge.rglob("*.md")) == cap, (
        "the digest grew past the graded set")
    assert sum(_sections(p) for p in knowledge.rglob("*.md")) == 1, (
        "the graded day opened a `## <date>` heading per item (#3259 clause 1)")
    text = "\n".join(p.read_text() for p in knowledge.rglob("*.md"))
    refused_urls = [r["url"] for r in rows if r["grade_source"] == "call_cap"]
    assert len(refused_urls) == 2
    assert not [u for u in refused_urls if u in text], (
        f"a cap-refused item reached the vault: {refused_urls}")

    # The triage measure itself: written ids cross-referenced against the day file,
    # split on the `Matches:` prefix that only the keyword fallback emits. Today it
    # is 101; after this change it must be 0.
    written_ids = json.loads((feeds / "vault-written.json").read_text())["written"]
    by_id = {r["id"]: r for r in rows}
    assert [i for i in written_ids
            if (by_id[i].get("why") or "").startswith("Matches:")] == [], (
        f"keyword-only writes reached the vault: {written_ids}")


def test_write_item_to_vault_refuses_the_cap_item_on_its_own_surface(redirect_paths,
                                                                    capsys):
    """The refusal belongs on every route into the vault, not just the batch one.

    `write_all_to_vault` filters the day before it prints the held count, but
    `write_item_to_vault` is public and reachable with no filter in front of it, so
    a guard living only on the batch path is a guard on one of two write surfaces.
    Called directly with a cap-refused item, it must write nothing and leave no
    digest behind — and the floor must not be what stops it, or the test would pass
    for the wrong reason.
    """
    profile = _profile(redirect_paths)
    ungraded = ScoredItem(**{**_item("cap1", source="youtube",
                                     title="vllm mixture of experts",
                                     summary="vllm").to_dict(),
                             "relevance": KW_SCORE_09, "urgency": "urgent",
                             "why": "Matches: vllm", "projects": [],
                             "category": "ai-llms",
                             "grade_source": models_mod.GRADE_CALL_CAP})
    assert not vw_mod.below_floor(ungraded), (
        "a floor-refused item cannot test the call-cap refusal")

    assert vw_mod.write_item_to_vault(ungraded, profile) is False
    assert _knowledge_sections(redirect_paths) == 0, (
        "the direct write surface wrote an ungraded item")
    assert "https://example.com/cap1" not in _knowledge_text(redirect_paths)
    assert "Refusing" in capsys.readouterr().out


def test_a_spent_budget_refuses_the_unasked_and_keeps_the_asked_junk(redirect_paths,
                                                                    capsys):
    """Where clause 2 stops and clause 4 begins, told apart by cause alone.

    Four eligible survivors, a 2-call budget, and a model answering 97 — a grade
    `_clamp_relevance` refuses, so the two asked items keep the keyword 9 and the
    two the budget never reached carry the same 9. All four scores are identical,
    which is the point: the only difference between writing and refusing is whether
    a call was ever made. The asked-but-junk pair must still be written, because
    refusing them is what turns a degraded engine into a zero-write day; the
    unasked pair must not be.
    """
    profile = _profile(redirect_paths)
    scored = scoring_mod.stage2_score(
        [_item(f"j{i}", source="youtube", title="vllm thing", summary="vllm")
         for i in range(4)],
        profile, llm_call=RecordingLLM(relevance=97), max_llm_calls=2)

    assert [s.grade_source for s in scored] == [
        models_mod.GRADE_NO_USABLE_GRADE, models_mod.GRADE_NO_USABLE_GRADE,
        models_mod.GRADE_CALL_CAP, models_mod.GRADE_CALL_CAP]
    assert [s.relevance for s in scored] == [KW_SCORE_09] * 4, (
        "if the four differ by score the writer's split is not being attributed to "
        f"the cause: {[s.relevance for s in scored]}")

    written = vw_mod.write_all_to_vault(_write_day(redirect_paths, scored))

    assert written == 2, f"the asked-but-junk items did not survive: {written}"
    # Two entries, ONE dated section: #3259 clause 1. `_sections` here used to read 2, which
    # was the per-item heading this item removes; the entry count is what says both asked
    # items were written.
    assert _knowledge_entries(redirect_paths) == 2
    assert _knowledge_sections(redirect_paths) == 1
    out = capsys.readouterr().out
    assert "Held 2 item(s) the stage-2 model was never asked about" in out, out


# --- #1155: YouTube descriptions reach the gate, and the gate says what it dropped

# The live feed's shape (`GET .../feeds/videos.xml?channel_id=...` on
# 2026-09-17): the description sits under <media:group>, there is no
# <atom:summary>, and some entries carry an empty <media:description/>.
def _live_shaped_atom(entries):
    """`entries`: (video id, description or None-for-an-empty-element)."""
    body = "".join(
        f"<entry><id>yt:video:{v}</id><title>Video {v}</title>"
        f"<published>2026-09-19T00:00:00Z</published>"
        f'<link rel="alternate" href="https://youtu.be/{v}"/>'
        f"<media:group><media:title>Video {v}</media:title>"
        + (f"<media:description>{d}</media:description>" if d is not None
           else "<media:description/>")
        + "</media:group></entry>"
        for v, d in entries)
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<feed {_ATOM_NS}><title>channel</title>{body}</feed>')


LIVE_DESCRIPTION = "00:00 - Exciting News / 45:44 - Practical Business with vllm"


def test_a_live_shaped_entry_yields_its_nested_description(monkeypatch):
    """Clause 1: `media:group/media:description` is read; the direct-child
    lookup answered None on every live entry and `atom:summary` does not
    exist in a YouTube feed, so `description` fell through to "" for 329 of
    329 September rows."""
    monkeypatch.setattr(yt_mod, "_http_get", lambda url, headers=None, timeout=None:
                        _live_shaped_atom([("abc", LIVE_DESCRIPTION)]))

    videos, fetched = yt_mod.fetch_channel_rss("UCnested")

    assert fetched is True
    assert [v["description"] for v in videos] == [LIVE_DESCRIPTION]


def test_a_flat_description_and_atom_summary_still_read(monkeypatch):
    """Clause 1's parenthesis: the fallbacks that were there stay there."""
    monkeypatch.setattr(yt_mod, "_http_get", lambda url, headers=None, timeout=None:
                        _atom_body(["flat"]))
    videos, _ = yt_mod.fetch_channel_rss("UCflat")
    assert videos[0]["description"] == "desc flat"

    summary_only = (f'<?xml version="1.0" encoding="UTF-8"?><feed {_ATOM_NS}>'
                    f"<entry><id>yt:video:s</id><title>S</title>"
                    f"<summary>from atom summary</summary></entry></feed>")
    monkeypatch.setattr(yt_mod, "_http_get", lambda url, headers=None, timeout=None:
                        summary_only)
    videos, _ = yt_mod.fetch_channel_rss("UCsummary")
    assert videos[0]["description"] == "from atom summary"


def test_an_empty_nested_description_is_an_empty_summary_not_an_error(
        redirect_paths, monkeypatch):
    """Clause 2: 3 of the 15 live entries carry <media:description/>; they
    still parse, and the scan turns them into `FeedItem.summary == ""` beside
    a sibling whose description is delivered (and clipped to the 500-char cap).

    The clip is `body.clip_body`'s now (#1561), not a `[:500]` byte slice. This
    description is one unbroken run of `x`, so there is no whitespace anywhere
    inside the cap for the clip to land on: it keeps the full width and marks the
    cut, which is the shape the helper already returned for the three GitHub shapes
    and the one case where its "at most `limit`" sentence runs one character over
    (recorded on #1561, not fixed here — it would move every GitHub clip by a
    character). What this row now has and did not have before is the marker: a
    summary that ran out of budget says so instead of ending mid-token silently.
    """
    long_desc = "x" * 700
    monkeypatch.setattr(yt_mod, "_http_get", lambda url, headers=None, timeout=None:
                        _live_shaped_atom([("full", long_desc), ("bare", None)]))
    monkeypatch.setattr(yt_mod, "sleep", lambda s: None)
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config",
                        lambda: _channels("UCmixed"))

    items, coverage = yt_mod.scan_youtube_channels()

    by_id = {i.id.rsplit(":", 1)[-1]: i for i in items}
    assert set(by_id) == {"full", "bare"}
    assert by_id["bare"].summary == ""
    full = by_id["full"].summary
    assert full.startswith("x" * 400)
    assert full.endswith(body_mod.ELLIPSIS), "a capped summary reached the note unmarked"
    assert len(full) <= 501
    assert (coverage.fetched, coverage.attempted) == (1, 1)


def test_the_gate_keeps_a_video_whose_description_matches_and_drops_the_same_title_bare(
        redirect_paths):
    """Clause 3: the summary reaches `stage1_filter`. Same title both times —
    one the description says `vllm`, the other carries nothing — and only the
    first survives, so a description-only match is no longer terminal."""
    profile = _profile(redirect_paths)
    described = _item("d", title="Tuesday stream", summary="we go through the new vllm release")
    bare = _item("b", title="Tuesday stream", summary="")

    kept = scoring_mod.stage1_filter([described, bare], profile)

    assert [i.id for i in kept] == ["d"]


def test_the_stage1_line_names_every_dropped_title(redirect_paths, capsys):
    """Clause 4: the count stays, and the titles follow it."""
    profile = _profile(redirect_paths)
    items = [_item("hit", title="vllm thing", summary="vllm"),
             _item("m1", title="Intelligence is Everywhere", summary=""),
             _item("m2", title="Best local music generator", summary=""),
             _item("m3", title="GPT 6 builds 3D worlds", summary="")]

    scoring_mod.run_scoring_pipeline(items, profile, llm_call=RecordingLLM(5))

    out = capsys.readouterr().out
    assert "Stage 1 kept 1 of 4 items (3 matched no interest keyword)" in out, out
    for title in ("Intelligence is Everywhere", "Best local music generator",
                  "GPT 6 builds 3D worlds"):
        assert f"  dropped: {title}" in out, out
    assert "dropped: vllm thing" not in out
    assert "more)" not in out, "no fold line when everything fit"


def test_the_drop_list_folds_past_twenty_and_is_absent_when_nothing_dropped(
        redirect_paths, capsys):
    """Clause 4's two edges: the first 20 are named and the rest counted; a run
    that dropped nothing prints no drop list at all."""
    profile = _profile(redirect_paths)
    misses = [_item(f"m{i}", title=f"Unrelated video {i:02d}", summary="")
              for i in range(25)]
    scoring_mod.run_scoring_pipeline(
        [_item("hit", title="vllm thing", summary="vllm")] + misses,
        profile, llm_call=RecordingLLM(5))
    out = capsys.readouterr().out
    named = [line for line in out.splitlines() if line.startswith("  dropped: ")]
    assert named == [f"  dropped: Unrelated video {i:02d}" for i in range(20)], named
    assert "  (+5 more)" in out, out

    scoring_mod.run_scoring_pipeline(
        [_item("hit", title="vllm thing", summary="vllm")],
        profile, llm_call=RecordingLLM(5))
    out = capsys.readouterr().out
    assert "dropped" not in out, out
    assert "Stage 1" not in out, out


# --- Backlog #2081: the call budget is allocated, not spent in arrival order ----
#
# `stage2_score` granted its `max_llm_calls` to whoever stood first in the caller's
# list, and `run_scoring_pipeline` handed it the stage-1 survivors in the order the
# day's raw file holds them: `state.save_raw_items` opens it `"a"` (state.py:77), so
# each scan pass of the day appends its own block — that pass's GitHub rows in
# `github-repos.yml` order, then its videos in feed order. Which survivor went
# ungraded was therefore a positional property of two config files and of the clock.
#
# The first day the cap bound is the day that cost something. Measured over
# `intel-2026-10-02.jsonl` (42 survivors, `LLM_MAX_CALLS = 40`, in four
# `discovered_at` minute-stamps at 05:02, 13:10, 21:12 and 21:13Z): the two items
# refused were the LAST TWO ROWS of the day file — both YouTube videos, each
# still carrying the keyword fallback's relevance 10 — so both headlined the run's
# own `=== Top Results ===` block as `[URGENT] 10/10` while the writer was refusing
# them. Meanwhile 21 of the 40 grades the budget did buy came in below
# `vault_writer.RELEVANCE_FLOOR = 4` and wrote nothing: 20 of the 33 graded GitHub
# items, against 1 of the 7 graded videos. Survivors had also doubled in ten days
# (21, 16, 25, 21, 26, 21, 22, 31, 31, 42 over 2026-09-23…10-02), so the cap was
# going to bind more often, not less.
#
# The item's own proposed key — order by `keyword_score` — is a measured no-op and
# is deliberately NOT implemented: `keyword_score` is `max(topic weight)` and every
# one of those 42 survivors scores exactly 1.0 (no topic in `interests.md` sets
# `**Weight:**`, and weights are Alan's call, ruled 2026-09-27 on #1380), so sorting
# by it refuses the same two videos. What discriminates on that day is the feed
# source, which is already on `FeedItem.source` and needs no model call to read.
#
# Untouched by every test below: #1380's rule that a `call_cap` item is never
# written. Ordering changes who is asked, never what an ungraded item may do.

SURVIVORS_2026_10_02 = (REPO_ROOT / "tests" / "fixtures" / "intel_pipeline"
                        / "intel_survivors_2026-10-02.jsonl")

# The keyword vocabulary that day admitted them, reduced to the 15 phrases that
# matched at least one row. See `_survivor_profile` for why it is bundled.
SURVIVOR_PROFILE_2026_10_02 = (REPO_ROOT / "tests" / "fixtures" / "intel_pipeline"
                               / "interests_2026-10-02.md")

# The two videos the 2026-10-02 run refused, by their YouTube video ids: the day's
# two headlining items, both absent from `feeds/vault-written.json`.
CAP_REFUSED_VIDEO_IDS = ("pAnLpiAG6Es", "50IgNjRtwNE")

# What #2081 quotes as that day's scoring report, restated here as the number the
# repo pins. `vault_writer.RELEVANCE_FLOOR` is 4, and the histogram is over the 40
# model grades only. The fixture's `report_as_run` holds the same object read off the
# committed day witness; clause 5's two nodes are what tie these literals to it.
DAY_REPORT_AS_RUN = {
    "grade_source": {"model": 40, "call_cap": 2},
    "graded_relevance_histogram": {"1": 12, "2": 9, "4": 1, "6": 4, "8": 11,
                                   "9": 1, "10": 2},
    "below_relevance_floor_4": 21,
    "relevance_floor": 4,
    "call_cap_ids": ["youtube:UCLKPca3kwwd-B59HNr-_lvA:pAnLpiAG6Es",
                     "youtube:UCNA9ph14moX5Ywxk9Y1qEJA:50IgNjRtwNE"],
    "call_cap_relevance": [10],
}

# The day witness itself, in the vault repo — the surface the item's numbers were
# read from, and the thing clause 5 asks to be committed rather than re-derived from
# a runtime store that keeps no history.
VAULT_WITNESS_2026_10_02 = (Path.home() / "obsidian" / "backlog" / "data"
                            / "intel-2026-10-02.jsonl")

# A profile whose single topic carries an explicit weight of 1.0, so an item that
# matches it scores `keyword_score` 1.0 — the value every 2026-10-02 survivor
# scored. Clause 3 needs two survivors that tie on that number and differ only in
# source, which this profile makes expressible without editing `interests.md`.
TIE_WEIGHT_PROFILE_MD = """---
title: Interests
---
# Interests

## Inference
**Weight:** 1.0
vllm, speculative decoding
"""


def _survivor_fixture():
    """Header record first, then one FeedItem per line — see the fixture's own note."""
    lines = SURVIVORS_2026_10_02.read_text().splitlines()
    header = json.loads(lines[0])
    items = [FeedItem.from_dict(json.loads(l)) for l in lines[1:] if l.strip()]
    return header, items


def _survivor_profile(tmp_path):
    """The day's own keyword vocabulary, through the real loader.

    Bundled instead of read live because the gate's `tests` rung deselects
    `live_vault` tests — interests.md is under a person's pen between rounds, and a
    replay of one frozen day must not move with it. The file is that day's live
    topics reduced to the keywords that matched at least one fixture row, and it
    declares no `**Weight:**` because the live file declares none: the loader's 1.0
    default is what makes every one of the 42 rows score `keyword_score` 1.0.
    """
    (tmp_path / "obsidian" / "interests.md").write_text(
        SURVIVOR_PROFILE_2026_10_02.read_text())
    return profile_mod.load_profile()


def _require_replayable_day(items, profile) -> None:
    """Precondition of the day replay: raise if the fixture is no longer that day.

    These are premises the replay consumes, not claims about the code under test, so
    they live here rather than as assertions inside a clause test — a fixture that
    drifted must report itself as the broken thing instead of showing up as a
    suspicious pass or an unexplained failure. Two premises.

    * 40 of the day's 42 survivors are stage-1 eligible, so 40 items press on the
      replay's 38-call budget and the cap actually binds. All 42 were eligible when
      this day was cut; #2463's address ablation took `github:openclaw/openclaw:issue:
      143216` and `:issue:157151` out of it, each carrying its only `openclaw` inside a
      URL in the issue body and nothing in its title or prose. That is the accepted cost
      standing up in a frozen day, and the clause test's budget moved two below the
      admitted count with it so the overflow scenario is still the thing under test.
    * `keyword_score` is degenerate over them (every survivor scores the same),
      which is why source leads the allocation key. Should Alan re-scale the interest
      weights (#1380, ruled 2026-09-27), keyword score starts ordering survivors and
      this fixture stops being the discriminating case.
    """
    if len(items) != 42:
        raise AssertionError(f"fixture holds {len(items)} rows, not the day's 42")
    admitted = len(scoring_mod.stage1_filter(items, profile))
    if admitted != 40:
        raise AssertionError(
            "the bundled vocabulary no longer admits the day the way this replay's "
            f"38-call budget assumes: {admitted} of {len(items)} rows are eligible, "
            "against 40 expected — 42 before #2463's two address-only drops")
    scores = {profile_mod.keyword_score(f"{i.title} {i.summary}", profile)
              for i in items}
    if len(scores) != 1:
        raise AssertionError(
            f"keyword_score now discriminates over this fixture ({sorted(scores)}), "
            "so it no longer pins the case source-first allocation was chosen for — "
            "re-read #2081 clause 3 before trusting a pass here")


def test_the_call_budget_is_spent_by_feed_source_not_arrival_order(redirect_paths):
    """Clause 1: 5 GitHub + 3 YouTube eligible survivors, a 3-call budget.

    The day's shape in miniature: GitHub concatenated first, videos last — which is
    exactly the order that made 2026-10-02 refuse both of its videos. Pre-fix the
    three calls went to `gh0..gh2` and every video came back `call_cap`; now the
    budget is allocated by the documented source-first key, so all three videos are
    asked, exactly 3 calls are made, and the 5 GitHub commits are what overflow.
    """
    profile = _profile(redirect_paths)
    items = ([_item(f"gh{i}", source="github", title="vllm speculative decoding",
                    summary="vllm") for i in range(5)]
             + [_item(f"yt{i}", source="youtube", title="vllm mixture of experts",
                      summary="vllm") for i in range(3)])
    llm = RecordingLLM(relevance=6)

    scored = scoring_mod.stage2_score(items, profile, llm_call=llm, max_llm_calls=3)

    assert scoring_mod.stage2_score.last_llm_calls == 3, (
        f"the budget is not what decided this: "
        f"{scoring_mod.stage2_score.last_llm_calls} calls made")
    assert [s.grade_source for s in scored if s.source == "youtube"] == \
        ["model", "model", "model"], (
        "a YouTube item came back unasked: "
        f"{[(s.id, s.grade_source) for s in scored]}")
    assert [s.grade_source for s in scored if s.source == "github"] == \
        ["call_cap"] * 5, (
        "the overflow landed somewhere other than the source whose grades the "
        f"floor threw away: {[(s.id, s.grade_source) for s in scored]}")
    assert [s.id for s in scored] == [i.id for i in items], (
        "allocation order must decide who is asked, not reshape the day file the "
        "writer reads back")


def test_replaying_the_2026_10_02_overflow_grades_both_headlining_videos(
        redirect_paths):
    """Clause 2: the day itself, from the checked-in fixtures, under a binding budget.

    The day's 42 survivors, admitted by the day's own bundled vocabulary down to 40 —
    #2463's address ablation costs that day two GitHub rows whose only keyword sat
    inside a URL — and run against `max_llm_calls=38`, two below the admitted count, so
    the budget is what binds. It used to be the real default of 40 against 42 admitted;
    at that default the day now refuses nothing (`last_cap_refused` reads 0), which is
    the ablation's cost landing on a real day and worth saying out loud. The budget
    moved with the denominator rather than the scenario being dropped with it, because
    source-first allocation only shows itself under pressure.

    The two videos the run refused come back `model`, and the two items that overflow
    are GitHub rows, the source whose grades 20 of 33 then fell below the floor. Every
    assertion below reads the output of `run_scoring_pipeline`; what the fixtures still
    hold the day is `_require_replayable_day`'s job, and the `last_llm_calls == 38` /
    `last_cap_refused == 2` pair is what stops this passing vacuously — were the
    allocation not spending the budget, the replay would have nothing left to
    allocate and would have to say so in red.
    """
    header, items = _survivor_fixture()
    profile = _survivor_profile(redirect_paths)
    _require_replayable_day(items, profile)

    scored = scoring_mod.run_scoring_pipeline(items, profile,
                                              llm_call=RecordingLLM(relevance=6),
                                              max_llm_calls=38)

    assert len(scored) == 40, (
        f"stage 1 admitted {len(scored)} of the day's 42, which is not the 40 "
        "`_require_replayable_day` pins the budget against")
    assert scoring_mod.stage2_score.last_llm_calls == 38
    assert scoring_mod.stage2_score.last_cap_refused == 2
    for video_id in CAP_REFUSED_VIDEO_IDS:
        hit = [s for s in scored if video_id in s.id]
        assert len(hit) == 1, f"{video_id} is not in the day's fixture"
        assert hit[0].grade_source == models_mod.GRADE_MODEL, (
            f"{hit[0].id} was refused again: {hit[0].grade_source}")
    refused = [s for s in scored if s.grade_source == models_mod.GRADE_CALL_CAP]
    assert {s.source for s in refused} == {"github"}, (
        f"the overflow went to {[s.id for s in refused]}")
    assert not {s.id for s in refused} & set(header["call_cap_as_run"]), (
        "the replay refused an item the real run refused, so the allocation did not "
        f"move: {sorted(s.id for s in refused)}")


def test_the_allocation_key_is_not_keyword_score_alone(redirect_paths):
    """Clause 3: two survivors that tie on keyword_score, decided by source.

    Both match exactly one topic at an explicit weight of 1.0, so the stage-1
    keyword signal is identical and cannot break the tie — which is the exact state
    of all 42 survivors of 2026-10-02. With a 1-call budget the GitHub commit is the
    one the arrival order puts first, so pre-fix it is the one asked; the documented
    key must ask the video instead.
    """
    (redirect_paths / "obsidian" / "interests.md").write_text(TIE_WEIGHT_PROFILE_MD)
    profile = profile_mod.load_profile()
    gh = _item("gh-tie", source="github", title="vllm speculative decoding",
               summary="vllm")
    yt = _item("yt-tie", source="youtube", title="vllm speculative decoding",
               summary="vllm")

    for item in (gh, yt):
        text = f"{item.title} {item.summary}"
        assert len(profile_mod.keyword_match(text, profile)) == 1, item.id
        assert profile_mod.keyword_score(text, profile) == 1.0, item.id

    scored = scoring_mod.stage2_score([gh, yt], profile,
                                      llm_call=RecordingLLM(relevance=6),
                                      max_llm_calls=1)

    assert [s.grade_source for s in scored] == ["call_cap", "model"], (
        "the video is the ranked-higher survivor of this pair, so it is the one a "
        f"1-call budget must ask: {[(s.id, s.grade_source) for s in scored]}")
    assert scoring_mod.stage2_score.last_cap_refused == 1


# ── #3144 (#2314 owed 3): the allocation rank and the eligibility read are two texts ──
#
# The prose above `SOURCE_ALLOCATION_RANK` called the rank component "the same number
# that decided the item was worth asking". Since #2314 that sentence has been false in
# both directions — eligibility reads `gate_match_text(item)`, the rank reads
# `f"{item.title} {item.summary}"` — and #3144 rules the split stays rather than
# reconciling it. A reader cannot check a comment that merges two reads by reading it:
# the pair has to be run. So the prose is pinned by its own source text, and each
# direction of the split is pinned by the two numbers it produces.

SCORING_TEXT = Path(scoring_mod.__file__).read_text()


def _eligibility_comment_block() -> str:
    """The contiguous `#` comment run directly above the eligibility read.

    Located from the read itself rather than by line number, so an edit above it moves
    the block with it instead of silently returning nothing — the failure the prose
    being pinned here is an example of.
    """
    marker = "kw_score = keyword_score(gate_match_text(item), profile)"
    lines = SCORING_TEXT.splitlines()
    at = next((i for i, line in enumerate(lines) if line.strip() == marker), None)
    assert at is not None, f"scoring.py no longer has the line `{marker}`"
    start = at
    while start > 0 and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    block = "\n".join(lines[start:at])
    assert block, f"`{marker}` has no comment block above it"
    return block


def _prose(site: str) -> str:
    """A comment run or docstring reflowed into one line of prose.

    Both sites wrap at column ~85, so a phrase a ruling states can straddle a line break
    with the comment marker in the middle of it — "the text the grader is\n# shown". A
    raw-substring check would then grade where the wrapper broke a sentence, and a passing
    node would be a coincidence of reflow rather than of the ruling being present. Comment
    markers go first, then every run of whitespace collapses to one space.

    The forbidden-phrase checks run against the raw text AS WELL, because collapsing is
    also the direction that can invent an adjacency ("owed" at one line's end and
    "on #2314" at the next) and a deferral must not be able to hide by being unwrapped.
    """
    return " ".join(
        " ".join(line.lstrip().removeprefix("#") for line in site.splitlines()).split())


def _allocation_header_item(number: int) -> str:
    """One numbered component of the `SOURCE_ALLOCATION_RANK` header block."""
    lines = SCORING_TEXT.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.startswith(f"# {number}. ")), None)
    assert start is not None, f"header item {number} is not in scoring.py"
    end = start + 1
    while end < len(lines) and lines[end].startswith("#") \
            and not re.match(r"# \d+\. ", lines[end]):
        end += 1
    return "\n".join(lines[start:end])


def test_no_prose_calls_the_allocation_number_the_number_that_decided_eligibility():
    """Clause 1: the equality claim is gone, and the block no longer lists the rank as owed.

    Two halves, both read from `scoring.py`'s own bytes. First, the phrase itself:
    `grep -n 'same number that' scoring.py` returned exactly one hit (the header item
    above `SOURCE_ALLOCATION_RANK`), so the whole file must be free of it. Second, the
    forward pointer above the eligibility read, which used to name "those three" as owed
    a ruling on #2314 while listing four readers, "the allocation ranking above" among
    them — the rank's own ruling was settled separately by #3144 owed 3, and #3384
    settled the other three, so the sentence this node used to split the block on is now
    gone. It splits on the rank's own sentence instead, which is the seam that has to
    stay: three readers on one side of it, the rank's ruling on the other. Anchoring on
    the owed sentence is precisely what made the old prose impossible to delete, and an
    anchor that moves with the ruling is the point of locating the block from the read.
    """
    assert "same number" not in SCORING_TEXT, (
        "a comment in scoring.py again calls one read 'the same number' as the other; "
        "eligibility and the allocation rank read two different texts")

    readers, found, rank = _prose(_eligibility_comment_block()).partition(
        "allocation ranking above")
    assert found, (
        "the eligibility block no longer separates the readers that stay on the stripped "
        f"copy from the allocation rank, so neither list can be checked:\n"
        f"{_prose(_eligibility_comment_block())}")

    for reader in ("`_score_prompt`", "fallback's own score", "`_keyword_fallback`",
                   "project matching", "`match_projects`"):
        assert reader in readers, f"{reader} is no longer named as staying stripped"
    assert "allocation" not in readers.lower(), (
        "the allocation ranking is back among the readers whose copy is still unsettled, "
        "which #3144 owed 3 settled")
    assert "no longer on that list" in rank, rank
    for marker in ("#3144", "owed 3", 'f"{item.title} {item.summary}"'):
        assert marker in rank, (
            f"the eligibility block does not record the rank's ruling ({marker} missing)")


def test_the_eligibility_block_owes_its_three_readers_to_no_open_item():
    """Clause 2: the pointer above the read is a ruling, and sends nobody anywhere.

    Both parents are closed — #2314 and #3144 are each `status: done` in the vault — and
    the block above `kw_score` still sent a reader to #2314 for a ruling on the prompt,
    the fallback's own score and project matching that had been made four days after that
    item closed. A pointer into a closed item is not a TODO: following it returns nothing,
    and the reader concludes the code has no answer when the answer exists. So the block
    is pinned on the ruling itself, cited by owed entry, and on there being no remaining
    deferral in it.
    """
    block = _eligibility_comment_block()
    prose = _prose(block)
    assert "owed on #2314" not in block, (
        "the block defers to #2314 again, which is closed and has nothing left to say")
    assert "open scope question" not in block, block
    assert "nothing left owed" in prose, (
        "the block does not say outright that nothing remains owed for these readers")
    assert "#3144 owed 1" in prose, "the block does not cite the ruling that closed it"
    for phrase in ("by ruling", "not by omission"):
        assert phrase in prose.lower(), (
            f"the block does not call the three readers' copy a ruling ({phrase} missing)")


def test_stage1_filter_records_the_ruling_on_its_three_sibling_readers():
    """Clause 1: `stage1_filter`'s own docstring answers, instead of asking.

    The docstring has named this function's three sibling readers of `item.summary` since
    #2241 and called widening them "an open scope question on that item". #3144 owed 1
    answered it on 2026-10-26: the three stay on the stripped copy, because all three emit
    published output and widening them would push the link-block and channel boilerplate
    the strip exists to remove back into `knowledge/`. The gain figure that ruling quoted —
    zero `grade_source: call_cap` rows over the four days then on file — was a sample of
    four quiet days, and #4117 measured a day that produced 89 such rows out of 129
    survivors on 2026-11-13; the docstring now says the widening's own gain has never been
    measured and attributes that day's refusals to the call budget, which is what they were.
    An answered question left written as open is how
    the next round re-opens it. Read off the function, not by line number, so relocating
    the prose cannot make this node silently vacuous.
    """
    doc = scoring_mod.stage1_filter.__doc__ or ""
    prose = _prose(doc)
    assert doc.strip(), "stage1_filter has no docstring"
    assert "open scope question" not in doc, (
        "the docstring points at a question #3144 owed 1 answered on 2026-10-26")
    for reader in ("_score_prompt", "_keyword_fallback", "match_projects"):
        assert reader in prose, (
            f"{reader} is no longer named as reading the stripped published copy")
    assert "#3144 owed 1" in prose, "the docstring does not cite the ruling that closed it"
    for reason in ("the text the grader is shown",
                   "the stand-in relevance a writer may publish",
                   "project attribution"):
        assert reason in prose, f"the published-copy reason is missing ({reason})"


def test_neither_prose_site_leaves_the_three_readers_open_or_owed_elsewhere():
    """Clause 4 of #3384: both homes for this ruling say the same decided thing.

    The ruling has two reading places — `stage1_filter`'s docstring, where a reader first
    meets the strip, and the block above the eligibility read, where they meet the one line
    that was widened away from it. Previous passes rewrote one of them and left the other,
    which is how the pair ended up carrying two different claims about the same three
    readers: one called the question open, the other owed on a closed item. Both sites are
    graded here from `scoring.py`'s own bytes on the same three conditions — neither
    forbidden pointer, all three readers named, the ruling cited by owed entry — so prose
    that merely says the matter is settled elsewhere cannot pass: naming the readers is
    what makes the sentence checkable, and deferring is the defect itself. The forbidden
    pointers are looked for both as written and reflowed, so neither can survive by
    straddling a wrap.
    """
    sites = (("stage1_filter's docstring", scoring_mod.stage1_filter.__doc__ or ""),
             ("the eligibility comment block", _eligibility_comment_block()))
    for name, site in sites:
        prose = _prose(site)
        assert site.strip(), f"{name} has no text to record the ruling"
        for gone in ("owed on #2314", "open scope question"):
            assert gone not in site, f"{name} still says {gone!r}"
            assert gone not in prose, f"{name} says {gone!r} across a line break"
        for reader in ("_score_prompt", "_keyword_fallback", "match_projects"):
            assert reader in prose, f"{name} does not name {reader} as staying stripped"
        assert "#3144 owed 1" in prose, f"{name} does not cite #3144 owed 1"


def test_both_allocation_prose_sites_name_the_two_texts_and_call_the_split_a_ruling():
    """Clause 2: header item 2 and the function's own docstring both name both texts.

    `stage2_allocation_order.__doc__` is read rather than the function's source because
    the rank tuple below the docstring contains the stripped expression itself: grading
    the function body could not fail without the docstring existing.
    """
    header = _allocation_header_item(2)
    doc = scoring_mod.stage2_allocation_order.__doc__ or ""
    assert header.strip(), "the header block has no item 2"
    assert doc.strip(), "stage2_allocation_order has no docstring"

    for name, site in (("SOURCE_ALLOCATION_RANK header item 2", header),
                       ("stage2_allocation_order's docstring", doc)):
        assert "gate_match_text(item)" in site, (
            f"{name} does not name the text eligibility reads")
        assert 'f"{item.title} {item.summary}"' in site, (
            f"{name} does not name the text the rank reads")
        assert "#2314 owed 3" in site, (
            f"{name} does not record which owed entry rules the split")
        assert "rule" in site.lower(), (
            f"{name} does not say the split is a ruling rather than an accident")
        assert "same number" not in site.lower(), (
            f"{name} again merges the two reads into one number")


def test_a_survivor_kept_only_by_its_gate_description_is_ranked_last_of_its_source(
        redirect_paths):
    """Clause 3: the rank's own text is what puts a gate-only keep behind its peer.

    Two YouTube survivors of the one weight-1.0 topic in `TIE_WEIGHT_PROFILE_MD`, so the
    source component ties at 0 and only the keyword component can order them. Both are
    eligible at 1.0 — `gate_match_text` carries the keyword for both, which is what
    #2314 widened it for — but the rank scores `gate_only` at 0.0 because its keyword sat
    only in `gate_description`, which the strip removed from `summary`. So the ordering
    spends a 1-call budget on `stripped`, and the cap lands on the item that was just as
    worth asking: the split is a rule about who is asked first, and this is that rule's
    consequence across the `stage2_score` loop that consumes the order.
    """
    (redirect_paths / "obsidian" / "interests.md").write_text(TIE_WEIGHT_PROFILE_MD)
    profile = profile_mod.load_profile()
    assert len(profile["topics"]) == 1, profile["topics"]
    assert float(profile["topics"][0]["weight"]) == 1.0

    stripped = _item("yt-stripped-match", title="vllm release notes",
                     summary="A release note for the server.")
    gate_only = _item("yt-gate-only", title="A paper",
                      summary="A paper about a serving benchmark.",
                      gate_description="The paper benchmarks vllm throughput.")

    assert [i.id for i in scoring_mod.stage1_filter([gate_only, stripped], profile)] \
        == ["yt-gate-only", "yt-stripped-match"], "both rows must reach stage 2"
    for item in (gate_only, stripped):
        assert profile_mod.keyword_score(
            scoring_mod.gate_match_text(item), profile) == 1.0, item.id

    assert profile_mod.keyword_score(
        f"{gate_only.title} {gate_only.summary}", profile) == 0.0, gate_only.id
    assert profile_mod.keyword_score(
        f"{stripped.title} {stripped.summary}", profile) == 1.0, stripped.id

    order = scoring_mod.stage2_allocation_order([gate_only, stripped], profile)
    assert order == [1, 0], (
        "the gate-only keep scores 0.0 on the rank and must be allocated AFTER the "
        "stripped-match survivor, not before it: "
        f"{[[gate_only, stripped][i].id for i in order]}")

    asked = RecordingLLM(relevance=6)
    scored = scoring_mod.stage2_score([gate_only, stripped], profile,
                                      llm_call=asked, max_llm_calls=1)
    assert [s.grade_source for s in scored] == ["call_cap", "model"], (
        f"the ordering above decides the 1-call budget: "
        f"{[(s.id, s.grade_source) for s in scored]}")
    assert len(asked.asked) == 1 and "Item title: vllm release notes" in asked.asked[0], (
        f"the stripped-match survivor is the one asked: {asked.asked}")
    assert scoring_mod.stage2_score.last_cap_refused == 1


def test_a_keyword_only_inside_an_address_ranks_on_the_stripped_copy_and_not_on_the_gate(
        redirect_paths):
    """Clause 4: the opposite divergence, as two numbers rather than as prose.

    `#2463` ablates URL substrings out of the gate copy and nothing else, so the keyword
    here is present in exactly one of the two reads: the rank scores it 1.0 and the
    eligibility read scores it 0.0. The two numbers are the clause; the three assertions
    after them say what that shape costs, which is nothing at all — stage 1 gates on the
    same ablated text and drops the row, and handed to `stage2_score` directly it is
    never a candidate for a call, so it spends no slot and no call even though it ranks
    first among its source peers.
    """
    (redirect_paths / "obsidian" / "interests.md").write_text(TIE_WEIGHT_PROFILE_MD)
    profile = profile_mod.load_profile()
    row = _item("kw-in-url", title="Benchmarks",
                summary="Details at https://vllm.io/run")

    assert profile_mod.keyword_score(
        scoring_mod.gate_match_text(row), profile) == 0.0, "the gate must not see it"
    assert profile_mod.keyword_score(
        f"{row.title} {row.summary}", profile) == 1.0, "the rank must see it"

    assert scoring_mod.stage1_filter([row], profile) == [], (
        "stage 1 gates on the same ablated text, so this row is never ranked at all")

    asked = RecordingLLM(relevance=6)
    scored = scoring_mod.stage2_score([row], profile, llm_call=asked, max_llm_calls=1)
    assert scored[0].grade_source == models_mod.GRADE_KEYWORD, (
        f"a row scoring 0.0 on the eligibility read is never a candidate for a call: "
        f"{scored[0].grade_source}")
    assert asked.asked == [], "an ineligible row must not consume a call"
    assert scoring_mod.stage2_score.last_cap_refused == 0, (
        "an ineligible row must not consume a slot either")


def test_a_call_cap_item_never_headlines_the_top_results_block(tmp_path):
    """Clause 4, across the process boundary the block is printed in.

    `python -m intel_pipeline --score` is the process autonomy task #30 spawns, so
    the run goes over it: 20 GitHub items concatenated ahead of enough videos to make
    `LLM_MAX_CALLS + 1` eligible survivors — exactly one row past the budget
    `scoring.LLM_MAX_CALLS` carries on this tree, whatever that number is — and the
    stub model grading everything 6. The margin is deliberately one item over the cap, so the
    whole exclusion the block performs is one row wide — a renderer that filtered by
    anything other than grade would have to get that single row wrong to look right,
    and the `refused == {cap-18} == the day file's only call_cap row` check below is
    what says the cap is the thing deciding it.

    Every item matches the CLI profile's `AI & LLMs` topic, which declares
    `**Weight:** 0.9`, so an item the cap never asks keeps `_keyword_fallback`'s
    `int(round(0.9 * 10))` = 9, and `determine_urgency` calls 9 `urgent` while the
    graded 6s are only `morning`. That is what makes the block assertion bite: any
    `[URGENT]` line in it is an item the cap refused, since no model grade in this
    run can reach 8. Pre-fix the unasked row was the last of the concatenation —
    `yt20`, `[URGENT]` at `Relevance: 9/10` — the block printed no `grade_source` at
    all, and named the URL `write_all_to_vault` was about to refuse.

    The day file is read back too, because it is the artefact `vault_writer`
    consumes in the separate `--write` phase: `stage2_score` walks the allocation
    order but returns caller order, so the rows must still arrive `cap + 1`-strong and
    in raw order with a single `call_cap` row, whatever the budget did on the way in.
    """
    home, feeds = _cli_home(tmp_path)
    today = _today_str()
    cap = scoring_mod.LLM_MAX_CALLS
    items = ([_item(f"gh{i}", source="github", title="vllm speculative decoding",
                    summary="vllm") for i in range(20)]
             + [_item(f"yt{i}", source="youtube", title="vllm speculative decoding",
                      summary="vllm") for i in range(cap + 1 - 20)])
    assert len(items) == cap + 1, (
        "the day is built one row past the budget, so this must track "
        f"`scoring.LLM_MAX_CALLS` wherever it is sized: {scoring_mod.LLM_MAX_CALLS}")
    (feeds / "raw" / f"{today}.jsonl").write_text(
        "\n".join(i.to_json() for i in items) + "\n")

    day, proc = _run_cli(home, 6, "--score")

    assert proc.returncode == 0, proc.stderr[-2000:]
    rows = [json.loads(l) for l in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines()]
    assert [r["id"] for r in rows] == [i.id for i in items], (
        "the allocation order must not reshape the day file the writer reads back")
    sources = [r["grade_source"] for r in rows]
    assert sources.count("model") == cap, (
        f"the budget did not spend itself exactly: {sources}")
    refused = [r["id"] for r, s in zip(rows, sources) if s == "call_cap"]
    assert refused == ["gh19"], (
        "the overflow must land on the one GitHub item the key ranks last, not on "
        f"the tail of the concatenation: {refused}")
    assert dict((r["id"], r["grade_source"]) for r in rows)["yt20"] == "model", (
        "the last video is the last row of the file, past the cap's position, and "
        "ahead of every commit on the key, so it must be asked")

    assert "=== Top Results ===" in proc.stdout, proc.stdout[-2000:]
    top = proc.stdout.split("=== Top Results ===", 1)[1]
    entries = [ln for ln in top.splitlines() if ln.startswith("[")]
    assert len(entries) == 5, top[:3000]
    assert "[URGENT]" not in top, (
        "a cap-refused item at the fallback 9 headlined the block again:\n"
        + top[:1500])
    assert top.count("Grade: model") == 5, (
        "every entry must carry its own grade_source: " + top[:600])
    shown = {ln.split("URL: ", 1)[1].strip() for ln in top.splitlines()
             if "URL: " in ln}
    refused_urls = {f"https://example.com/{rid}" for rid in refused}
    assert len(shown) == 5, top[:600]
    assert not (shown & refused_urls), (
        f"{sorted(shown & refused_urls)} was never asked, so it may not be in the "
        "block:\n" + top[:1500])
    assert "https://example.com/gh0" in shown, (
        "the block must still show what the model graded\n" + top[:1500])
    # Relevance ordering cannot be what filtered the block, and this says so with
    # numbers: the one row it excluded carries the keyword fallback's 9 and every row
    # it shows carries the model's 6, so the block passed over the day's highest score
    # precisely because that row was never graded.
    day_rows = {json.loads(l)["id"]: json.loads(l) for l in
                (feeds / f"intel-{day}.jsonl").read_text().splitlines() if l.strip()}
    assert len(day_rows) == cap + 1, len(day_rows)
    scored = {i: ScoredItem.from_dict(r) for i, r in day_rows.items()}
    assert {scored[rid].relevance for rid in refused} == {KW_SCORE_09}, (
        f"the excluded rows do not carry the fallback 9: "
        f"{[(rid, scored[rid].relevance) for rid in refused]}")
    assert all(s.relevance == 6 for s in scored.values()
               if s.grade_source == "model"), "the stub grades every row 6"
    # And the block selects through the writer's own predicate, not a copy of it: the
    # one row it passed over is the one row `refused_by_call_cap` refuses, read off
    # the file this run wrote.
    assert {i for i, s in scored.items()
            if vw_mod.refused_by_call_cap(s)} == set(refused), (
        "refused_by_call_cap disagrees with the block's exclusion, so the block is "
        "not selecting through the writer's predicate after all")


def test_the_writer_omits_from_its_ledger_the_row_the_block_excluded(tmp_path):
    """Clause 4's other half: `--score`'s excluded row is `--write`'s non-write.

    The block lives in the scoring phase; `vault-written.json` is written by a
    separate `--write` phase of the same CLI over the same day file. Running both
    phases against the stub and the real `LLM_MAX_CALLS` budget therefore puts a test across the
    seam #2081's argument rests on — the row the block hid is the row the ledger
    never gains, and the rows the block showed are all in it. This is the 2026-10-02
    evidence (`pAnLpiAG6Es` and `50IgNjRtwNE` ABSENT from `feeds/vault-written.json`)
    reproduced as a test instead of a report, on a cap-bound day. The dedup state is
    seeded for the same reason as the node above: this day is `LLM_MAX_CALLS + 1` rows,
    past `STATE_LOSS_MIN_SCORED_ITEMS`, and an empty state would hand the write phase
    to `state_loss_suspected` before the ledger assertion could run.
    """
    home, feeds = _cli_home(tmp_path)
    _seed_dedup_state(feeds)
    today = _today_str()
    cap = scoring_mod.LLM_MAX_CALLS
    items = ([_item(f"gh{i}", source="github",
                    title="vllm speculative decoding", summary="vllm")
              for i in range(20)]
             + [_item(f"yt{i}", source="youtube",
                      title="vllm speculative decoding", summary="vllm")
              for i in range(cap + 1 - 20)])
    (feeds / "raw" / f"{today}.jsonl").write_text(
        "\n".join(i.to_json() for i in items) + "\n")

    _, scored_proc = _run_cli(home, 6, "--score")
    assert scored_proc.returncode == 0, scored_proc.stderr[-2000:]
    top = scored_proc.stdout.split("=== Top Results ===", 1)[1]
    rows = [json.loads(l) for l in
            (feeds / f"intel-{today}.jsonl").read_text().splitlines() if l.strip()]
    excluded = [r["id"] for r in rows if r["grade_source"] == "call_cap"]
    assert excluded == ["gh19"], excluded
    assert "URL: https://example.com/gh19" not in top, top[:800]

    _, write_proc = _run_cli(home, 6, "--write")
    assert write_proc.returncode == 0, write_proc.stderr[-2000:]
    state_path = feeds / "vault-written.json"
    assert state_path.exists(), (
        "the write phase left no ledger under the redirected home: "
        + write_proc.stdout[-600:])
    written = json.loads(state_path.read_text())["written"]
    assert "gh19" not in written, (
        "the writer recorded the row the block had already hidden, so the two "
        "surfaces disagree about who was refused")
    shown = [r["id"] for r in rows if r["grade_source"] == "model"]
    assert set(shown) <= set(written), (
        "graded rows the block was entitled to show are missing from the ledger: "
        f"{sorted(set(shown) - set(written))[:5]}")



def _day_report(rows):
    """#2081's day report, re-derived from rows that carry scoring output.

    Deliberately a re-derivation and not a read of the fixture header: the numbers
    the item quotes have to fall out of the witness bytes, or the test would only be
    proving that a file says what it says.
    """
    graded = [r for r in rows if r.get("grade_source") == models_mod.GRADE_MODEL]
    refused = [r for r in rows
               if r.get("grade_source") == models_mod.GRADE_CALL_CAP]
    histogram = {}
    for r in graded:
        histogram[str(r["relevance"])] = histogram.get(str(r["relevance"]), 0) + 1
    return {
        "grade_source": {models_mod.GRADE_MODEL: len(graded),
                         models_mod.GRADE_CALL_CAP: len(refused)},
        "graded_relevance_histogram": dict(sorted(histogram.items())),
        "below_relevance_floor_4": sum(
            1 for r in graded if r["relevance"] < vw_mod.RELEVANCE_FLOOR),
        "relevance_floor": vw_mod.RELEVANCE_FLOOR,
        "call_cap_ids": [r["id"] for r in refused],
        "call_cap_relevance": sorted({r["relevance"] for r in refused}),
    }


def test_the_day_report_the_item_quotes_is_pinned_inside_the_repo():
    """Clause 5, the half that holds under the gate (`-m "not live_vault"`).

    #2081's numbers are about one run on one day, and the runtime store that holds
    that run's day file keeps no history. The pinned numbers therefore live in the
    fixture header as `report_as_run`, and this node is what stops them being prose:
    the literals this round quoted (40 `model` / 2 `call_cap`, the graded histogram,
    21 grades below `RELEVANCE_FLOOR`, the two refused ids, both at relevance 10)
    must equal what the fixture records, and the structural facts those numbers rest
    on — 42 rows, 33 GitHub and 9 YouTube, and the two refused ids sitting at rows
    41 and 42 of a list the pre-fix budget walked in order — must still be what the
    fixture's own rows say.
    """
    header, items = _survivor_fixture()

    assert header["report_as_run"] == DAY_REPORT_AS_RUN, header["report_as_run"]
    assert header["counts"]["rows"] == len(items) == 42, len(items)
    assert {i.source for i in items} == {"github", "youtube"}
    assert sum(1 for i in items if i.source == "github") == 33
    assert sum(1 for i in items if i.source == "youtube") == 9
    assert [i.id for i in items[-2:]] == DAY_REPORT_AS_RUN["call_cap_ids"], (
        "the two refused rows are no longer the last two, so the day this fixture "
        "pins is not the day the cap bound on")
    assert vw_mod.RELEVANCE_FLOOR == header["report_as_run"]["relevance_floor"] == 4


def test_the_day_fixture_header_describes_the_row_order_the_bytes_hold():
    """The provenance header's row-order claim, graded against the rows themselves.

    The first round of this item shipped a header that said "33 GitHub items in
    `github-repos.yml` order, then 9 YouTube videos in feed order" over bytes that
    are a day's accumulation across scan passes, and the review rung caught it by
    reading the file. So a fixture whose header is prose nobody re-runs is a defect:
    the pass groups the header counts must be the groups the rows carry, and every
    minute-stamp the rows carry must be named in the header.
    """
    header, items = _survivor_fixture()

    groups = []
    for item in items:
        stamp = item.discovered_at[:16]
        if groups and groups[-1]["discovered_from"] <= stamp <= groups[-1]["discovered_to"]:
            groups[-1]["discovered_to"] = stamp
        else:
            groups.append({"discovered_from": stamp, "discovered_to": stamp,
                           "rows": 0, "github": 0, "youtube": 0})
        groups[-1]["rows"] += 1
        groups[-1][item.source] += 1

    assert groups == header["counts"]["pass_groups"], (
        f"header says {header['counts']['pass_groups']}, rows say {groups}")
    for group in groups:
        # The header names each pass by its `HH:MMZ` clock time, not by the full
        # ISO stamp the rows carry.
        assert f'{group["discovered_from"][11:16]}Z' in header["provenance"], group
    assert "NOT one github-then-youtube concatenation" in header["provenance"], (
        "the header stopped disclaiming the single-concatenation reading the first "
        "round got wrong")


@pytest.mark.live_vault
def test_the_committed_vault_day_witness_still_reads_as_the_pinned_report():
    """Clause 5, the vault half: the committed witness re-derives the pinned report.

    `backlog/data/intel-2026-10-02.jsonl` on the vault's main (`1bdb798c`) is the
    surface #2081 was written from. This node recomputes the report from those bytes
    and requires them to equal both the literals above and the fixture header — three
    copies of one day that can now only drift together. Marked `live_vault` because
    it reads a person's vault, which no round under test controls, so the gate's
    `tests` rung deselects it; the clause is NOT pinned by this node alone —
    `test_the_day_report_the_item_quotes_is_pinned_inside_the_repo` pins the same
    numbers where the gate can see it, and this is the bridge that keeps the vault
    copy honest about them.
    """
    require_live_data(VAULT_WITNESS_2026_10_02,
                      "the 2026-10-02 intel day witness committed under backlog/data",
                      kind="file")
    rows = [json.loads(l) for l in
            VAULT_WITNESS_2026_10_02.read_text().splitlines() if l.strip()]

    assert _day_report(rows) == DAY_REPORT_AS_RUN, _day_report(rows)
    assert len(rows) == 42, len(rows)
    refused_ids = [r["id"] for r in rows if r.get("grade_source")
                   == models_mod.GRADE_CALL_CAP]
    assert len(refused_ids) == 2, refused_ids
    for video_id in CAP_REFUSED_VIDEO_IDS:
        assert any(video_id in rid for rid in refused_ids), (
            f"{video_id} is not among the refused: {refused_ids}")
    header, items = _survivor_fixture()
    assert header["report_as_run"] == _day_report(rows)
    assert [r["id"] for r in rows] == [i.id for i in items], (
        "the witness and the repo fixture are no longer the same 42 rows in the "
        "same order, so the replay is not a replay of the day the cap bound on")


# ══ #2092: a sub-threshold `**Weight:**` is an off switch, and the run says so ══
#
# The trap this section closes: `**Weight:**` reads like a dial and behaves like a
# switch. `stage2_score` asks the model only when `keyword_score > LLM_KEYWORD_THRESHOLD`
# (0.3, scoring.py:31), `keyword_score` is `max(weight)` over the matched topics
# (profile.py:206-208), and when no call is made the item's relevance is
# `round(weight * 10)` against the writer's `RELEVANCE_FLOOR` (vault_writer.py:47).
# So a topic at 0.2 gets no model grade for an item matching *only* it, and that
# item's 2/10 cannot clear a floor of 4: the topic is off, not turned down. Two
# details the item's own wording got wrong and this section pins against the code
# rather than a typed number: the edge is 0.3 and not 0.4 (0.34 still gets its
# call), and the zeroing reaches only items that match that topic alone — an item
# also matching a 1.0 topic scores 1.0, is graded, and is filed under the *other*
# topic, because the bucket is `max(matched_topics, key=weight)`.
#
# Nothing in `interests.md` sets a weight today (loader default 1.0,
# profile.py:62), so this is armed-not-triggered: the line below prints on the day
# a weight is written, which is the day nobody is watching.

OFF_SWITCH_MD = """---
title: Interests
---
# Interests

## Wearables
**Weight:** 0.2
**Keywords:** imu, wrist

## AI & LLMs
**Keywords:** vllm, agent
"""

# The same two topics with the `**Weight:**` line absent, which is the state of the
# live `interests.md`: every topic takes the loader's 1.0 default.
ALL_DEFAULT_MD = OFF_SWITCH_MD.replace(
    "**Weight:** 0.2\n**Keywords:** imu, wrist", "**Keywords:** imu, wrist")

# Weight 0.2's keyword-only relevance, computed the way `_keyword_fallback`
# computes it, so the number in the warning and the number on the item are the
# same measurement and cannot drift apart.
KW_SCORE_02 = max(1, min(10, int(round(0.2 * 10))))


def _written_profile(tmp_path, text: str) -> dict:
    """Write an interests.md and load it through the real loader."""
    (tmp_path / "obsidian" / "interests.md").write_text(text)
    return profile_mod.load_profile()


def _off_switch_lines(out: str) -> list:
    """The run-output lines naming a switched-off topic, by the marker the code owns.

    Selecting on `scoring_mod.SWITCHED_OFF_MARK` rather than on prose this file
    wrote is what lets the silent-profile node below mean something: a test that
    searched for its own sentence could only ever find what it expected, and a
    renamed marker would make an absent line and an absent feature look alike.
    """
    return [ln for ln in out.splitlines() if scoring_mod.SWITCHED_OFF_MARK in ln]


def test_a_sub_threshold_weight_prints_the_topic_that_cannot_be_graded_or_written(
        redirect_paths, capsys):
    """Clause 2, and it names the behaviour behind the sentence.

    One topic carries `**Weight:** 0.2`; the item matches only that topic. The
    output must name the topic as one the run can neither grade nor write, and the
    line must carry the two numbers that made it so — the weight it tripped over
    and the threshold value, the latter read from the code rather than typed here
    so a re-tuned threshold cannot leave this node asserting a stale number.

    Asserted alongside the line, because a warning that contradicts the run is
    worthless: the model was never asked about the item, its relevance is the
    keyword score 2, and 2 is below the writer's floor, so `write_all_to_vault`
    holds it. Those three facts are what the line claims.
    """
    from intel_pipeline import vault_writer as VW

    profile = _written_profile(redirect_paths, OFF_SWITCH_MD)
    wearable = _item("imu-1", title="a new imu wrist board", summary="wrist imu")

    scored = scoring_mod.run_scoring_pipeline([wearable], profile,
                                              llm_call=RecordingLLM(9))
    out = capsys.readouterr().out

    lines = _off_switch_lines(out)
    assert len(lines) == 1, (
        f"exactly one switched-off line expected, got {lines}\n--- run output "
        "---\n{out}")
    line = lines[0]
    assert "wearables" in line.lower(), (
        f"the line must name the topic it is about: {line}")
    assert "0.2" in line, f"the line must carry the weight it tripped over: {line}"
    assert str(scoring_mod.LLM_KEYWORD_THRESHOLD) in line, (
        f"the line must carry the threshold value the weight tripped: {line}")
    assert "graded" in line and "written" in line, (
        f"the line must say the topic can neither be graded nor written: {line}")

    # The three claims above, measured on the run itself.
    assert scored[0].grade_source == models_mod.GRADE_KEYWORD, (
        "the item was graded by something other than keywords, so the warning's "
        f"cause is false: {scored[0].grade_source}")
    assert scored[0].relevance == KW_SCORE_02, (
        f"expected the keyword-only relevance {KW_SCORE_02}: {scored[0].relevance}")
    assert VW.below_floor(scored[0]) is True, (
        "the warning says the item is never written; the writer's own gate says "
        "otherwise")


def test_a_profile_with_no_weight_declared_prints_no_switched_off_line(
        redirect_paths, capsys):
    """Clause 3: the line is a finding about a weight, not a banner on every run.

    Same two topics, same item, with the `**Weight:**` line gone — the live
    `interests.md` state, where every topic takes the 1.0 default. The fixture is
    asserted to be that state first, because an absent line proves nothing if the
    profile quietly kept a weight: a test that cannot tell "no warning" from "no
    switch" would pass on a broken loader.
    """
    profile = _written_profile(redirect_paths, ALL_DEFAULT_MD)
    assert [t.get("weight") for t in profile["topics"]] == [1.0, 1.0], (
        "this fixture is supposed to be today's live profile, weights unset: "
        f"{[(t['name'], t.get('weight')) for t in profile['topics']]}")

    scored = scoring_mod.run_scoring_pipeline(
        [_item("imu-2", title="a new imu wrist board", summary="wrist imu")],
        profile, llm_call=RecordingLLM(9))
    out = capsys.readouterr().out

    assert _off_switch_lines(out) == [], (
        "a profile declaring no weight was told it switched something off:\n" + out)
    assert scored[0].grade_source == models_mod.GRADE_MODEL, (
        "the control that keeps the assertion above from being vacuous: with no "
        "weight declared the item is graded by the model, so the same run that "
        "prints nothing is a run the warning had a chance to speak in "
        f"(got {scored[0].grade_source})")


def test_the_switched_off_line_names_the_topic_no_item_matched(redirect_paths,
                                                               capsys):
    """Clause 4: the line is a property of the profile, not of the day's items.

    The item matches only the 1.0 topic, so the 0.2 topic produces no symptom at
    all this run — nothing is dropped, nothing is held, the model grades the one
    survivor and the summary reads as a clean day. If the warning were derived from
    what stage 2 refused, this is precisely the run that would stay silent, and it
    is the run where the topic is invisible: an item that matches the off topic AND
    a 1.0 topic is graded and filed under the other topic, so a low-weight topic
    can lose its exclusive matches and gain no visible loss at all.
    """
    profile = _written_profile(redirect_paths, OFF_SWITCH_MD)

    scored = scoring_mod.run_scoring_pipeline(
        [_item("vllm-1", title="vllm agent serving", summary="vllm")],
        profile, llm_call=RecordingLLM(9))
    out = capsys.readouterr().out

    lines = _off_switch_lines(out)
    assert len(lines) == 1 and "wearables" in lines[0].lower(), (
        f"the off topic must be named on a day nothing matched it: {lines}\n{out}")
    assert "imu" not in " ".join(i.title + " " + i.summary for i in scored), (
        "the fixture stopped being the case: an item matched the off topic, so "
        "this is clause 2's run and not clause 4's")
    assert [s.grade_source for s in scored] == [models_mod.GRADE_MODEL], (
        "the healthy-looking day is the point of this node: the one survivor was "
        f"graded by the model: {[s.grade_source for s in scored]}")


def test_the_interests_md_weight_paragraph_calls_an_off_switch_an_off_switch():
    """Clause 1, against the file a person actually edits, not a copy in this one.

    Unmarked, and deliberately so. `test_the_interests_md_the_pipeline_loads_carries_the_bare_ai_words`
    above is `live_vault` because it counts keywords, and keywords move under a
    person's pen between rounds; that reason does not reach this node, which reads
    one paragraph and asserts only what #2092 made true — that the paragraph beside
    the `**Weight:**` format names the threshold and the floor as the code defines
    them, says the effect is an off switch and not a dial, scopes it to items
    matching only that topic, and says weights do not rank topics. An unrelated
    keyword edit cannot break that; deleting the sentence is the regression the node
    is for, and a `live_vault` mark would hide it from the gate's `tests` rung,
    which is the difference between pinning clause 1 and describing it.

    The two numbers come from the modules, never typed, and the paragraph is
    located by its `**Weight:**` mention rather than a line number, so the
    assertion is that the doc and the code agree — not that the doc still has the
    bytes this round wrote.
    """
    import os

    from intel_pipeline import vault_writer as VW

    raw = os.environ.get("LLOYD_OBSIDIAN_VAULT")
    vault = Path(raw).expanduser() if raw else Path.home() / "obsidian"
    path = vault / "interests.md"
    if not path.exists():
        pytest.fail(f"clause 1 of #2092 is unpinned: no interests.md at {path}. "
                    "The claim is about that file, so no file is no evidence.")

    paragraphs = [p for p in path.read_text().split("\n\n") if "**Weight:**" in p]
    assert paragraphs, (
        f"{path} no longer explains the `**Weight:**` field anywhere, so the "
        "sentence this clause is about has nowhere to live")
    paragraph = " ".join(paragraphs[0].split())

    threshold = str(scoring_mod.LLM_KEYWORD_THRESHOLD)
    assert threshold in paragraph, (
        f"the paragraph must state the threshold as the code defines it "
        f"(LLM_KEYWORD_THRESHOLD={threshold}), not a hand-typed number a later "
        f"re-tune leaves wrong: {paragraph}")
    assert "0.4" not in paragraph, (
        "0.4 is the number #2092's own wording got wrong: 0.34 still gets its "
        f"model call, so a paragraph quoting it is wrong in both directions: "
        f"{paragraph}")
    assert str(VW.RELEVANCE_FLOOR) in paragraph, (
        f"the paragraph must name the writer's relevance floor "
        f"({VW.RELEVANCE_FLOOR}) — the off switch has two halves and the second "
        f"is what stops a write: {paragraph}")
    assert "off switch" in paragraph, (
        f"the clause's own word for what a sub-threshold weight is: {paragraph}")
    assert "dial" in paragraph, (
        "the reading the paragraph exists to stop is a dial, so it has to name it "
        f"and refuse it: {paragraph}")
    assert "only" in paragraph, (
        "a low weight zeroes only the items that match that topic alone — an item "
        "also matching a 1.0 topic is graded and filed under the other topic, so a "
        f"paragraph without the scope invites blaming this for written items: "
        f"{paragraph}")
    assert "rank" in paragraph, (
        "the clause's second half: weights do not rank topics, the model's grade "
        f"does: {paragraph}")


def _one_weight_run(tmp_path, capsys, weight):
    """Run the pipeline over a profile whose Wearables topic carries `weight`.

    `PROFILE_FILE` is rebound with a `MonkeyPatch` the helper undoes, not the
    `redirect_paths` fixture, so a single test can read two profiles. The captured
    output is returned drained, because the caller is asserting on it.
    """
    (tmp_path / "interests.md").write_text(
        OFF_SWITCH_MD.replace("**Weight:** 0.2", f"**Weight:** {weight:g}"))
    monkey = pytest.MonkeyPatch()
    monkey.setattr(profile_mod, "PROFILE_FILE", tmp_path / "interests.md")
    try:
        profile = profile_mod.load_profile()
        scored = scoring_mod.run_scoring_pipeline(
            [_item(f"w-{weight}", title="a new imu wrist board", summary="wrist imu")],
            profile, llm_call=RecordingLLM(9))
    finally:
        monkey.undo()
    return profile, scored, capsys.readouterr().out


def test_the_line_fires_at_the_threshold_and_not_one_hundredth_above_it(tmp_path,
                                                                       capsys):
    """The edge is the threshold, not the 0.4 #2092's wording quoted — both sides.

    A paragraph saying "below 0.4" is wrong twice, and each half costs something
    different: someone who set 0.35 believing it was off would watch items the
    pipeline does write and disbelieve the warning, and someone who set 0.32
    believing it was a dial would watch them disappear. So: 0.3 gets the line,
    because eligibility is strictly `keyword_score > threshold` (scoring.py:336) and
    a topic at the threshold is never eligible; 0.34 gets no line, and the witness
    that it is not off is the model's own grade on its item.
    """
    at, scored_at, out_at = _one_weight_run(tmp_path, capsys, 0.3)
    assert [t["weight"] for t in at["topics"] if t["name"] == "wearables"] == [0.3], (
        "the loader must read 0.3 as written or the run below is not the case")
    assert len(_off_switch_lines(out_at)) == 1, (
        f"a topic at exactly the threshold is off and must be named:\n{out_at}")
    assert [s.grade_source for s in scored_at] == [models_mod.GRADE_KEYWORD], (
        "the line would be a lie if something had graded the item: "
        f"{[s.grade_source for s in scored_at]}")

    above, scored_above, out_above = _one_weight_run(tmp_path, capsys, 0.34)
    assert _off_switch_lines(out_above) == [], (
        "0.34 clears the threshold, so naming it off is the false alarm this node "
        f"exists to catch:\n{out_above}")
    assert [s.grade_source for s in scored_above] == [models_mod.GRADE_MODEL], (
        "0.34 is not named because the item was graded by the model — "
        f"{[s.grade_source for s in scored_above]}")


# ── backlog #2139: the first model grade per item id is kept and reused ────────
#
# Greedy and seeded (#1232) did not stop the grade moving, because the flip is not
# sampling. Measured 2026-10-03 by replaying byte-identical `_score_prompt` output
# for `youtube:UC0C-17n9iuUQPylguM1d-lQ:pvXmMntEIPY` against the live `primary`
# engine: relevance 3 five times in a row in one process, then 4 once two other
# items' prompts were interleaved between the calls. `RELEVANCE_FLOOR = 4` with a
# strict `<` makes that one integer a write/refuse decision, and the two artifacts
# then disagree by construction — `--score` truncates and rewrites
# `intel-<date>.jsonl` (`__main__.py:150`) so the day file keeps the newest grade,
# while the writer dedupes by item id (`is_written`, `vault_writer.py:229`) so the
# vault keeps the first. The fix is a store keyed by item id, append-only, first row
# winning; the five nodes below are the item's five clauses.

def _seed_grade_store(rows) -> None:
    """Append rows to the redirected grade store, as an earlier pass left them.

    Written in the one-object-per-line shape `append_grade` writes, so the tests
    drive the real reader instead of a fixture-shaped shortcut of it.
    """
    scoring_mod.GRADE_STORE.parent.mkdir(parents=True, exist_ok=True)
    with open(scoring_mod.GRADE_STORE, "a") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def _stored(item_id, relevance, **fields):
    """One store row, shaped like the grade `RecordingLLM` would have produced."""
    row = {"id": item_id, "relevance": relevance,
           "why": "Directly relevant to the agent-architecture thread",
           "projects": ["Lloyd"], "category": "ai-llms"}
    row.update(fields)
    return row


def _eligible(item_id, source="youtube", word="speculative decoding"):
    """An item stage 1 admits and stage 2 would want to ask (keyword 0.9 > 0.3)."""
    return _item(item_id, source=source, title=f"vllm {word}", summary="vllm")


def test_a_stored_grade_is_returned_even_when_the_model_would_answer_differently(
        redirect_paths):
    """Clause 1, on the one number that changes an outcome.

    The store holds `borderline` at 4 — the floor itself — and the injected engine
    would answer 3. `below_floor` is `relevance < RELEVANCE_FLOOR`, so the stored 4
    is written and that fresh 3 would not be: prefer the live answer and this fails
    on the relevance AND on the writer's own predicate for it.
    """
    profile = _profile(redirect_paths)
    _seed_grade_store([_stored("borderline", 4)])
    llm = RecordingLLM(relevance=3)

    scored = scoring_mod.stage2_score([_eligible("borderline")], profile, llm_call=llm)

    assert scored[0].relevance == 4, (
        f"the store holds 4 and the pass returned {scored[0].relevance}: a grade "
        "already recorded must beat a re-draw")
    assert scored[0].grade_source == models_mod.GRADE_MODEL, (
        "a reused grade is still the model's grade — the writer must keep accepting it")
    assert llm.asked == [], "an id already in the store must not be put to the model"
    assert scoring_mod.stage2_score.last_llm_calls == 0
    assert not vw_mod.below_floor(scored[0]), "the stored 4 must clear the floor"
    assert vw_mod.below_floor(
        _scored(_eligible("borderline"), vw_mod.RELEVANCE_FLOOR - 1)), (
        "the 3 the engine would have drawn is a refuse, so 4-vs-3 is not a rounding "
        "difference — it is write-versus-drop")


def test_two_scoring_passes_over_one_item_set_return_identical_relevance(
        redirect_paths):
    """Clause 1's stated check: pass two moves nobody's relevance.

    Three eligible items. Pass one asks the model, which says 4. Pass two is handed
    an engine that would say 3 — the exact floor crossing measured live on
    2026-10-03 — and must return the same three numbers, having asked nothing. The
    store also has to stay append-only: a second pass that rewrote it would read as
    a correct answer here and silently lose the first grade.
    """
    profile = _profile(redirect_paths)
    items = [_eligible(f"yt{i}") for i in range(3)]

    first = scoring_mod.stage2_score(items, profile,
                                     llm_call=RecordingLLM(relevance=4))
    rows_after_first = scoring_mod.GRADE_STORE.read_text().splitlines()

    second_llm = RecordingLLM(relevance=3)
    second = scoring_mod.stage2_score(items, profile, llm_call=second_llm)

    assert [s.relevance for s in second] == [s.relevance for s in first] == [4, 4, 4], (
        f"pass one gave {[s.relevance for s in first]}, pass two gave "
        f"{[s.relevance for s in second]} — the day file rewrites itself, so any "
        "movement here is the vault and the day file disagreeing")
    assert second_llm.asked == [], "the second pass re-drew grades it already had"
    assert scoring_mod.stage2_score.last_llm_calls == 0
    assert scoring_mod.stage2_score.last_grade_cache_hits == 3
    assert scoring_mod.GRADE_STORE.read_text().splitlines() == rows_after_first, (
        "the store is append-only: a re-run must not rewrite or append the day over")


def test_a_cached_id_costs_no_call_and_a_new_id_raises_it_by_one(redirect_paths):
    """Clause 2: cache hits are free, a never-graded id still costs exactly one.

    `last_llm_calls` counts calls, so a pass answering three items from the store
    must report 0 — and adding one id the store has never seen must raise it to
    exactly 1, with that id carrying `grade_source="model"` and the live answer.
    """
    profile = _profile(redirect_paths)
    already = [_eligible("old1"), _eligible("old2", word="quantization")]
    _seed_grade_store([_stored("old1", 4), _stored("old2", 7)])

    scored = scoring_mod.stage2_score(already, profile,
                                      llm_call=RecordingLLM(relevance=2))

    assert scoring_mod.stage2_score.last_llm_calls == 0, (
        f"a fully-cached pass made {scoring_mod.stage2_score.last_llm_calls} calls")
    assert [s.relevance for s in scored] == [4, 7], (
        f"the stored grades must come back whole, not the engine's 2: "
        f"{[s.relevance for s in scored]}")

    llm = RecordingLLM(relevance=2)
    scored = scoring_mod.stage2_score(already + [_eligible("fresh1", word="moe")],
                                      profile, llm_call=llm)
    by_id = {s.id: s for s in scored}

    assert len(llm.asked) == 1, (
        f"one never-graded id must cost exactly one call, got {len(llm.asked)}")
    assert scoring_mod.stage2_score.last_llm_calls == 1
    assert by_id["fresh1"].grade_source == models_mod.GRADE_MODEL
    assert by_id["fresh1"].relevance == 2, (
        "an id the store has never seen is scored live, exactly as it was before the "
        f"store existed: got {by_id['fresh1'].relevance}")
    assert [by_id["old1"].relevance, by_id["old2"].relevance] == [4, 7]
    assert scoring_mod.load_grade_store()["fresh1"]["relevance"] == 2, (
        "the new grade must be recorded for the next pass, not just returned")


def test_the_grade_store_survives_into_the_next_process(tmp_path):
    """Clause 3, over the seam that makes it real: two `python -m intel_pipeline`
    processes, which is how task #30 actually runs — a fresh interpreter per tick.

    Pass one grades `yt1` at 6 through the loopback stub. Pass two, a fresh process
    with nothing memoised, is handed a stub that would answer 3, and must not so much
    as open a connection to it: the store on disk is the only thing the two runs
    share. The stub records the prompts it received, so "zero calls" is a count of
    requests that arrived, not an inference from a counter the code set itself.
    """
    home, feeds = _cli_home(tmp_path)
    today = _today_str()
    (feeds / "raw" / f"{today}.jsonl").write_text(_RAW_DAY)

    first_prompts: list = []
    first = _score_pass(home, first_prompts, relevance=6)
    assert first.returncode == 0, first.stderr[-2000:]
    store = feeds / "grades.jsonl"
    assert store.exists(), (
        f"the scoring process wrote no grade store beside the day files\n{store}\n"
        + first.stdout[-2000:])
    assert {json.loads(l)["id"]: json.loads(l)["relevance"]
            for l in store.read_text().splitlines() if l.strip()} == {"yt1": 6}, (
        f"the store the subprocess left is not keyed by item id as designed: "
        f"{store.read_text()}")

    second_prompts: list = []
    second = _score_pass(home, second_prompts, relevance=3)
    assert second.returncode == 0, second.stderr[-2000:]

    assert second_prompts == [], (
        f"a fresh process re-asked the engine for an id the store already holds: "
        f"{len(second_prompts)} request(s) arrived")
    rows = [json.loads(l) for l in
            (feeds / f"intel-{today}.jsonl").read_text().splitlines() if l.strip()]
    assert {r["id"]: r["relevance"] for r in rows} == {"yt1": 6}, (
        f"the rewritten day file no longer holds the first grade: {rows}")
    assert "REUSED: 1" in second.stdout, (
        "a pass that asked nothing has to say why, or it reads as an engine outage\n"
        + second.stdout[-2500:])


def test_a_stored_grade_does_not_buy_another_item_out_of_the_call_cap(redirect_paths):
    """Clause 4: the cap bites the same ids it always bit, cache or no cache.

    Four eligible survivors — two YouTube, two GitHub — and a 2-call budget. Since
    #2081 the YouTube pair is asked first, so before any store existed both GitHub
    items left stage 2 `call_cap` and the writer refused them. With the YouTube pair
    already in the store the result must be identical item for item: a cache hit
    occupies the allocation slot it would have taken. Free the budget on a hit and
    the GitHub pair gets the calls the first pass never had, which is a second pass
    disagreeing with the first — the exact drift this item exists to kill.
    """
    profile = _profile(redirect_paths)
    items = [_eligible("yt-a"), _eligible("gh-a", source="github"),
             _eligible("yt-b", word="moe"), _eligible("gh-b", source="github",
                                                      word="prefix caching")]

    fresh = scoring_mod.stage2_score(items, profile,
                                     llm_call=RecordingLLM(relevance=5),
                                     max_llm_calls=2)

    assert [s.grade_source for s in fresh] == ["model", "call_cap", "model",
                                               "call_cap"], (
        "the 2-call budget goes to the YouTube pair in allocation order: "
        f"{[s.grade_source for s in fresh]}")
    assert [s.relevance for s in fresh] == [5, KW_SCORE_09, 5, KW_SCORE_09]
    assert scoring_mod.stage2_score.last_llm_calls == 2
    assert scoring_mod.stage2_score.last_cap_refused == 2

    _seed_grade_store([_stored("yt-a", 5), _stored("yt-b", 5)])
    llm = RecordingLLM(relevance=5)
    cached = scoring_mod.stage2_score(items, profile, llm_call=llm, max_llm_calls=2)

    assert llm.asked == [], (
        "a cache hit freed a call for an item the first pass never reached")
    assert scoring_mod.stage2_score.last_llm_calls == 0
    assert [s.grade_source for s in cached] == [s.grade_source for s in fresh], (
        f"the cap moved because the cache moved: {[s.grade_source for s in cached]} "
        f"vs {[s.grade_source for s in fresh]}")
    assert [s.relevance for s in cached] == [s.relevance for s in fresh], (
        f"{[s.relevance for s in cached]} vs {[s.relevance for s in fresh]}")
    assert scoring_mod.stage2_score.last_cap_refused == 2

    day = _write_day(redirect_paths, cached)
    reloaded = vw_mod.load_scored_items(day)
    assert [vw_mod.refused_by_call_cap(i) for i in reloaded] == [False, True, False,
                                                                 True], (
        "the overflow cause must still survive the day file for the writer to act on")
    assert vw_mod.write_all_to_vault(day) == 2, (
        "the writer must keep refusing exactly the two items the cap never asked")


def test_the_grade_store_ships_beside_the_day_files_and_the_fixture_moves_it(
        redirect_paths):
    """Clause 5, the one that keeps the other four off the production disk.

    Two halves, because the failure being guarded is silent: `GRADE_STORE` ships as
    a name in `_paths` beside `intel-<date>.jsonl` (so a re-run genuinely reads what
    an earlier process wrote), and `redirect_paths` rebinds the copy `scoring` holds.
    Forget the first and a pass reads grades from nowhere; forget the second and the
    suite appends real grades into the live …/memory/feeds/ on every run, with no
    assertion here able to notice.
    """
    assert paths_mod.GRADE_STORE.parent == paths_mod.FEEDS_DIR, (
        "the store must ship in the feeds runtime dir, beside the day files it is "
        f"there to keep consistent: {paths_mod.GRADE_STORE}")
    assert paths_mod.GRADE_STORE.name == "grades.jsonl"

    store = scoring_mod.GRADE_STORE
    assert str(store).startswith(str(redirect_paths)), (
        f"redirect_paths left the scorer writing to {store}")

    profile = _profile(redirect_paths)
    scoring_mod.stage2_score([_eligible("written")], profile,
                             llm_call=RecordingLLM(relevance=6))

    assert store.exists(), "the pass wrote no store where the fixture pointed it"
    assert [json.loads(l)["id"] for l in store.read_text().splitlines() if l.strip()] \
        == ["written"]
    assert scoring_mod.load_grade_store()["written"]["relevance"] == 6


# --- #2241: the stage-1 gate reads the description the stored summary lost -------

# A channel whose ENTIRE description is its own link block: the shape of the recorded
# row `youtube:UCzWnSedVeqUyze_R6M5BqwA:06pxcZkI9po` (310 chars upstream, and
# `strip_link_footer` returns "" for it), rebuilt here with one interest-profile
# keyword inside the channel's own label. No profile keyword occurs inside any URL
# here, so a keep below cannot be the path-segment artifact whole-word matching would
# otherwise accept (`…/ai/…` matches `ai`), and the fixture cannot silently gain one
# without the assertions below failing for a reason a reader can see.
#
# The writer-side half of the item pins this same text under the same name in
# tests/test_intel_pipeline_body.py.
URL_ONLY_DESCRIPTION = "\n".join([
    "🔗 Subscribe: https://www.youtube.com/@channelfolio?sub_confirmation=1",
    "💼 Business Inquiries: https://example.com/contact",
    "👉 vLLM deep dive source: https://github.com/example/deep-dive",
    "➡️ Twitter: https://x.com/channelfolio",
    "➡️ Patreon: https://www.patreon.com/channelfolio",
])

# The recorded row's title: no keyword of the fixture profile occurs in it.
LINK_FARM_TITLE = "Is automation the only way to save US manufacturing?"

# A stored `summary` that carries no keyword of the fixture profile, for the nodes that are
# about WHICH COPY DECIDES ELIGIBILITY (#2314, #2463). Those three used to run it empty, and
# an empty summary is now dropped by `stage2_score` on its own predicate — #5042's guard as
# widened by #5189 closes a row whose only keyword survives in the pre-strip copy — so an
# empty one in those nodes makes them assert the drop instead of the thing they test. A body
# is also the recorded shape: the 2026-10-06 row #2314 was written for carried 498 stored
# characters, and the node below that measures both copies still scores 0.0 on the row's own.
GATE_ONLY_SUMMARY = ("A factory-floor tour: why the line's throughput stalled for six "
                     "weeks, and what the crew changed afterwards.")


def test_the_gate_keeps_a_link_only_description_the_stored_summary_lost(redirect_paths):
    """Clause 1 (#2241): a link-only description is judged on the title alone.

    `strip_link_footer` deliberately returns "" for a body that WAS nothing but the
    footer, and the scanner stores that "" as `summary` — a decision the writer needs
    (do not paste a link farm into `knowledge/`) that was silently applied to the
    gate's input as well. Same title both times: the item carrying the pre-strip
    description survives on the keyword in the channel's label, the one holding the
    post-strip empty summary is dropped.

    The three asserts before the call are what make that a real keep and not a looser
    gate: the fixture is still the stripped-to-empty shape, and `vllm` occurs in
    neither its title nor any of its URL lines — only in its label.
    """
    profile = _profile(redirect_paths)
    assert body_mod.strip_link_footer(URL_ONLY_DESCRIPTION) == "", \
        "the fixture stopped being the shape under test"
    assert not profile_mod.match_keywords(LINK_FARM_TITLE, ["vllm"])
    # The one `vllm` in the fixture is the channel's own label ("👉 vLLM deep dive
    # source:"). The address half of that same line, and every other line's, must hold
    # no keyword: whole-word matching would accept `ai` out of `…/ai/…`, and a keep
    # bought that way is the false positive #2241's owed check looks for, not a recall
    # win — so this fixture may not be one.
    urls = " ".join(ln.split("https://", 1)[1] for ln in URL_ONLY_DESCRIPTION.splitlines()
                    if "https://" in ln)
    assert not profile_mod.match_keywords(
        urls, [kw for topic in profile["topics"] for kw in topic["keywords"]]), \
        f"a URL path of the fixture carries a profile keyword: {urls}"

    kept = scoring_mod.stage1_filter(
        [_item("pre-strip", title=LINK_FARM_TITLE, summary="",
               gate_description=URL_ONLY_DESCRIPTION),
         _item("post-strip", title=LINK_FARM_TITLE, summary="")],
        profile)

    assert [i.id for i in kept] == ["pre-strip"]


def test_the_description_only_keep_survives_the_day_file_hand_off(redirect_paths,
                                                                  monkeypatch):
    """Clause 2 (#2241): the keep is produced by a different process from the scan.

    Scoring never sees the scanner's objects — `__main__.py:129` re-reads the day's
    raw JSONL through `state.load_raw_items` → `FeedItem.from_dict`, so a value that
    lives only in the scan is invisible exactly where the gate has to act (the same
    seam #1379 had to cross with `published`). This drives the real scanner, which
    writes its rows through `state.save_raw_items`, and gates the re-read rows.

    The stored summary comes back empty and the gate text comes back whole: two
    consumers of one description, one field each.
    """
    profile = _profile(redirect_paths)
    monkeypatch.setattr(yt_mod, "_http_get", lambda url, headers=None, timeout=None:
                        _live_shaped_atom([("linkonly", URL_ONLY_DESCRIPTION)]))
    monkeypatch.setattr(yt_mod, "sleep", lambda s: None)
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config",
                        lambda: _channels("UClinkfarm"))

    items, _ = yt_mod.scan_youtube_channels()
    assert [i.title for i in items] == ["Video linkonly"], "the scan emitted no row"

    day_files = sorted(state_mod.RAW_DIR.glob("*.jsonl"))
    assert len(day_files) == 1, f"the scanner wrote {day_files}, not one day file"
    reread = state_mod.load_raw_items(day_files[0].stem)

    assert [i.id for i in scoring_mod.stage1_filter(reread, profile)] == [items[0].id], \
        "the description-only keep did not survive the raw day file"
    assert [(r.summary, r.gate_description) for r in reread] == \
        [("", URL_ONLY_DESCRIPTION)], "the hand-off moved the strip to the wrong consumer"


def test_a_raw_row_with_no_pre_strip_field_still_gates_on_title_and_summary(
        redirect_paths):
    """Clause 3 (#2241): the day files already on disk have no place for the field.

    Every `raw/<date>.jsonl` written before this change carries exactly the keys
    `FeedItem.to_dict` used to emit, and `published` (models.py:37-44) is the
    precedent for what an absent key must mean: the state the source did not supply,
    never a KeyError in a re-run of an old day — `--score --date` over a September
    file must not die on a field that postdates it. Such a row loads, and is gated on
    title + stored summary exactly as it is today.
    """
    profile = _profile(redirect_paths)
    rows = []
    for item in (_item("described", title=LINK_FARM_TITLE,
                       summary="the new vllm release"),
                 _item("bare", title=LINK_FARM_TITLE, summary="")):
        row = item.to_dict()
        row.pop("gate_description", None)
        assert "gate_description" not in row
        rows.append(json.dumps(row))
    state_mod.get_raw_path("2026-10-05").write_text("\n".join(rows) + "\n",
                                                    encoding="utf-8")

    reread = state_mod.load_raw_items("2026-10-05")

    assert [i.gate_description for i in reread] == ["", ""], \
        "a pre-change row must load as carrying no pre-strip text"
    assert [i.id for i in scoring_mod.stage1_filter(reread, profile)] == ["described"]


# --- #2463: a keyword inside a URL address cannot carry a gate keep ------------------

# `_keyword_occurs` bounds a single-word keyword with `\b` (profile.py:166-175), and `.`,
# `/` and `-` are all NON-word characters, so a keyword inside an address matches exactly
# as loudly as one inside a sentence: `ai` out of `figure.ai`, `gr00t` out of
# `…/gr00t-n1_6/`. Measured on 2026-10-09 over the 17 retained raw day files (2,595 rows,
# 732 stage-1 keeps), 16 rows are kept ONLY by a keyword sitting inside a URL domain or
# path segment — all 16 of them GitHub rows, 0 of the 1,316 YouTube ones.
#
# The fix ablates URL substrings out of the text the MATCHER reads. What `stage1_text()`
# returns, what `gate_description` and `summary` hold, what the day-file row carries and
# what `_entry_body` renders are all the same bytes as before, which is what the two
# byte-identity nodes below and in `tests/test_intel_pipeline_body.py` are for.
#
# `GATE_URL_RUN` is the reference the expectations below are measured against, written out
# here rather than imported from the module: an expectation computed with the module's own
# pattern could not notice that pattern eating prose. Since #2577 it is the NEWLINE-BOUNDED
# run, which is what the gate is supposed to do; no fixture between here and the #2577
# section has a keyword in the position the old class used to eat, so every expectation
# spelled against it below reads the same under both runs and had to be re-read, not merely
# re-run, when the class changed.
#
# `GATE_URL_RUN_AS_FILED` is the run the module compiled until #2577, whose `[^ ]` matches a
# newline. It stays spelled out because the delta the #2577 nodes assert is between these two
# runs, and a claim about what the old class did to the gate's input cannot be computed from
# code that no longer carries it.
GATE_URL_RUN = re.compile(r"https?://[^\s]+|www[^\s]+")
GATE_URL_RUN_AS_FILED = re.compile(r"https?://[^ ]+|www[^ ]+")

# The #2241 fixture above with ONE thing moved: the only keyword of the fixture profile
# that occurs anywhere in it, `vllm`, sits inside the ADDRESS on the last line instead of
# in the channel's own label. Same `LINK_FARM_TITLE`, and no keyword in the prose either
# side of it, so keep-versus-drop can only be about where that one keyword sits.
ADDRESS_ONLY_DESCRIPTION = "\n".join([
    "🔗 Subscribe: https://www.youtube.com/@channelfolio?sub_confirmation=1",
    "💼 Business Inquiries: https://example.com/contact",
    "➡️ Twitter: https://x.com/channelfolio",
    "👉 Bench notes and model cards: https://vllm-project.github.io/vllm/bench",
])

# The recorded GitHub shape (`github:openclaw/openclaw:issue:55372`): a body whose ONLY
# keyword is inside a markdown link's address, in a row whose title says nothing that any
# topic keyword matches. `vllm` stands in for the repo name, because the fixture profile
# has no `openclaw` keyword — the shape, not the string.
GITHUB_NO_KEYWORD_TITLE = "Feature request: option to silence the restart sentinel"
GITHUB_LINK_ONLY_BODY = (
    "Spun out of [the design thread]"
    "(https://github.com/openclaw/openclaw/pull/53940) and cross-checked against "
    "[the release notes](https://github.com/vllm-project/vllm/releases)."
)

# The same body with the keyword ALSO in its prose: the row that keeps surviving the gate,
# and therefore the row whose stored and published bytes can prove the ablation never left
# match time. Same text under the same name in tests/test_intel_pipeline_body.py.
GITHUB_PROSE_TITLE = "Adds an offline serve harness for the Orin bench"
GITHUB_PROSE_AND_LINK_BODY = (
    "Adds a vllm serve harness so the Orin bench can run the model offline, with the "
    "upstream thread at [openclaw#53940]"
    "(https://github.com/openclaw/openclaw/pull/53940)."
)


def test_a_keyword_inside_only_a_url_address_stops_carrying_a_stage1_keep(redirect_paths):
    """Clause 1 (#2463): the gate stops matching on the inside of an address.

    The pair IS the test. Unabridged, the two descriptions match the same topic on the same
    keyword and their shared title matches nothing, so the only variable left between a
    keep and a drop is where that keyword sits. The two `match_keywords` calls on the
    ablated text are the reference: the block that still holds `vllm` once the addresses are
    gone must stay, the one that loses it must go, and neither expectation is computed with
    the module's own pattern.
    """
    profile = _profile(redirect_paths)
    all_kw = [kw for t in profile["topics"] for kw in t["keywords"]]

    assert not profile_mod.match_keywords(LINK_FARM_TITLE, all_kw), \
        "the shared title gained a keyword, so the pair below is no longer one variable"
    assert [t["name"] for t in profile_mod.keyword_match(URL_ONLY_DESCRIPTION, profile)] \
        == [t["name"] for t in
            profile_mod.keyword_match(ADDRESS_ONLY_DESCRIPTION, profile)] == ["ai-llms"], \
        "the two blocks stopped matching on the same topic"
    assert [t["matched_keywords"] for t in
            profile_mod.keyword_match(ADDRESS_ONLY_DESCRIPTION, profile)] == [["vllm"]], \
        "the fixture's only keyword is no longer the one inside the address"
    assert profile_mod.match_keywords(
        GATE_URL_RUN.sub(" ", ADDRESS_ONLY_DESCRIPTION), all_kw) == [], \
        "the reference ablation left a keyword in the address-only block"
    assert profile_mod.match_keywords(
        GATE_URL_RUN.sub(" ", URL_ONLY_DESCRIPTION), all_kw) == ["vllm"], \
        "the reference ablation ate the prose keyword, so the keep below proves nothing"

    kept = scoring_mod.stage1_filter(
        [_item("address-only", title=LINK_FARM_TITLE, summary="",
               gate_description=ADDRESS_ONLY_DESCRIPTION),
         _item("prose-keyword", title=LINK_FARM_TITLE, summary="",
               gate_description=URL_ONLY_DESCRIPTION)],
        profile)

    assert [i.id for i in kept] == ["prose-keyword"], \
        "the gate still reads the inside of an address, or no longer reads prose"


def test_a_keyword_inside_only_a_url_address_buys_no_stage2_call(redirect_paths):
    """Clause 2 (#2463): eligibility is judged on the same text the gate matched on.

    #2314 moved WHO IS ASKED onto `item.stage1_text()`; this moves which copy of that text
    both reads see, so the gate and the eligibility test cannot disagree about one item.
    The three asserts before the calls are the premise in numbers: on the unabridged gate
    text the address-only row scores 0.9, above `LLM_KEYWORD_THRESHOLD`
    (scoring.py:38, `0.3`), so before this change it was a candidate for a call that the
    stage-1 drop means it never earns. The second half is the #2314 ruling staying intact:
    the prose keep must STILL be put to the model.

    Both rows carry a stored summary, the same one, so the pair stays one variable. Run
    empty, the prose half would also be #5189's ad-carried class and would be dropped before
    the call, which is a different predicate than the one this node grades; with a body the
    only difference between the two rows is still where its keyword sits.
    """
    profile = _profile(redirect_paths)
    address_item = _item("address-only", title=LINK_FARM_TITLE,
                         summary=GATE_ONLY_SUMMARY,
                         gate_description=ADDRESS_ONLY_DESCRIPTION)
    prose_item = _item("prose-keyword", title=LINK_FARM_TITLE,
                       summary=GATE_ONLY_SUMMARY,
                       gate_description=URL_ONLY_DESCRIPTION)

    assert profile_mod.keyword_score(address_item.stage1_text(), profile) == 0.9, \
        "the unabridged gate text stopped being the shape that buys a call"
    assert profile_mod.keyword_score(
        GATE_URL_RUN.sub(" ", address_item.stage1_text()), profile) == 0.0, \
        "the reference ablation left the address-only row above the threshold"
    assert profile_mod.keyword_score(
        GATE_URL_RUN.sub(" ", prose_item.stage1_text()), profile) == 0.9, \
        "the reference ablation took the prose keep's score with it"

    address_llm = RecordingLLM(relevance=6)
    prose_llm = RecordingLLM(relevance=6)
    address_scored = scoring_mod.stage2_score([address_item], profile,
                                              llm_call=address_llm)
    prose_scored = scoring_mod.stage2_score([prose_item], profile, llm_call=prose_llm)

    assert address_llm.asked == [], "an address-only keyword still buys a model call"
    assert address_scored[0].grade_source == models_mod.GRADE_KEYWORD, address_scored[0]
    assert len(prose_llm.asked) == 1, "the prose keep stopped being put to the model"
    assert prose_scored[0].grade_source == models_mod.GRADE_MODEL, prose_scored[0]


def test_url_ablation_is_match_time_only_stored_and_rendered_bytes_are_unchanged(tmp_path):
    """Clause 3 (#2463): the day-file row and the rendered body are the bytes they were.

    Every widening of the gate text has had to rule out the same leak, and this is the
    writer-facing half of that for #2463: an ablation that ran anywhere but at the match
    would show up as a stored or published copy that had lost its links. It drives the real
    `python -m intel_pipeline --score` process — the one autonomy task #30 spawns, and the
    process boundary a unit test cannot cross, since scoring re-reads `raw/<date>.jsonl`
    through `state.load_raw_items` — over a GitHub row whose body carries the keyword in
    prose AND an address in a markdown link, then reads the `intel-<date>.jsonl` row that
    pass wrote and renders it through `_entry_body`.

    The stored summary and the rendered body are asserted on the whole string, links
    included; the raw row is asserted to come back unmutated, because the ablated string
    must exist only as an argument to the matcher.
    """
    home, feeds = _cli_home(tmp_path)
    today = _today_str()
    kept_row = _item("ghkeep", source="github", title=GITHUB_PROSE_TITLE,
                     summary=GITHUB_PROSE_AND_LINK_BODY)
    # The dropped half rides in the same day file, so the assertion below is about a pass
    # that both ablated one row's verdict and did not touch either row's bytes.
    dropped_row = _item("gh-addronly", source="github", title=GITHUB_NO_KEYWORD_TITLE,
                        summary=GITHUB_LINK_ONLY_BODY)
    raw_text = kept_row.to_json() + "\n" + dropped_row.to_json() + "\n"
    (feeds / "raw" / f"{today}.jsonl").write_text(raw_text, encoding="utf-8")

    day, proc = _run_cli(home, 7, "--score")

    assert proc.returncode == 0, proc.stderr[-2000:]
    rows = [json.loads(l) for l in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines() if l.strip()]
    assert [r["id"] for r in rows] == ["ghkeep"], \
        f"the pass did not gate the way the unit tests above do: {rows}"
    row = rows[0]

    assert row["summary"] == GITHUB_PROSE_AND_LINK_BODY, repr(row["summary"])
    assert "[openclaw#53940](https://github.com/openclaw/openclaw/pull/53940)" \
        in row["summary"], "the stored summary lost the address"
    assert row["gate_description"] == "", \
        "a GitHub row carries no pre-strip copy; the gate text must stay absent"
    assert (feeds / "raw" / f"{today}.jsonl").read_text(encoding="utf-8") == raw_text, \
        "the scoring pass rewrote the raw row it read"

    rendered = vw_mod._entry_body(models_mod.ScoredItem.from_dict(row))
    assert rendered == GITHUB_PROSE_AND_LINK_BODY, repr(rendered)


def test_the_pinned_github_cost_an_address_link_alone_no_longer_carries_a_keep(
        redirect_paths):
    """Clause 4 (#2463): the cost of the change is pinned here rather than discovered late.

    16 of the 323 GitHub keeps in the retained corpus — 5% — go with this change, and this
    fixture is the shape of every one of them: a `github:*` row carries no
    `gate_description`, so `stage1_text()` is its title plus the body (models.py:85-95), a
    GitHub title never repeats the repo name, and so the tracked repo's keyword is often the
    one inside a body markdown link and nowhere else. The recorded instance is
    `github:openclaw/openclaw:issue:55372`, whose only `openclaw` sits inside
    `https://github.com/openclaw/openclaw/pull/53940`.

    A drop here is activity in a tracked repo going unreported, and the item says so out
    loud: whether the gate should instead start carrying the repo `full_name` would reverse
    the 2026-09-11 ruling quoted at scoring.py:283-289 ("Repo traffic is not an interest
    signal") and is a separate decision owed on #2463, not something this round takes.
    """
    profile = _profile(redirect_paths)
    all_kw = [kw for t in profile["topics"] for kw in t["keywords"]]
    github_row = f"{GITHUB_NO_KEYWORD_TITLE} {GITHUB_LINK_ONLY_BODY}"

    assert profile_mod.match_keywords(GITHUB_NO_KEYWORD_TITLE, all_kw) == [], \
        "the title gained a keyword, so the drop below would not be about the address"
    assert [t["matched_keywords"] for t in
            profile_mod.keyword_match(github_row, profile)] == [["vllm"]], \
        "the row stopped being a keep bought by the body's address alone"
    assert profile_mod.match_keywords(GATE_URL_RUN.sub(" ", github_row), all_kw) == [], \
        "the reference ablation left a keyword in the GitHub prose"

    kept = scoring_mod.stage1_filter(
        [_item("gh-link-only", source="github", title=GITHUB_NO_KEYWORD_TITLE,
               summary=GITHUB_LINK_ONLY_BODY)],
        profile)

    assert [i.id for i in kept] == [], \
        "a body markdown link alone still carried a GitHub keep"


# --- #2314: stage 2 is judged on the text stage 1 gated on -------------------------

# `LINK_FARM_TITLE` + `URL_ONLY_DESCRIPTION` above is the #2241 fixture reused for the
# other half of that change: `vllm` sits in the pre-strip description and nowhere in the
# title or the stored summary, so `keyword_score(f"{title} {summary}")` is 0.0 for the
# shape stage 2 has been reading, and 0.9 (the `ai-llms` weight in `PROFILE_MD`) for the
# shape the gate reads. Two numbers, one item: which one decides eligibility is the whole
# of #2314.
#
# A second pair for the off switch, matching ONLY the 0.2 `Wearables` topic
# (`imu`, `wrist`) — a weight at or below `LLM_KEYWORD_THRESHOLD`, so no call is owed
# whoever's copy the keyword sat in. Neither string contains a keyword of the 0.4, 0.7 or
# 0.9 topics, which is what makes the "no call" below a threshold verdict and not an
# ordering accident.
LOW_WEIGHT_TITLE = "Telemetry notes from the bench"
LOW_WEIGHT_PROSE = "imu + wrist telemetry from the bench rig"
LOW_WEIGHT_DESCRIPTION = "Sensor notes: " + LOW_WEIGHT_PROSE


def test_a_gate_only_keep_is_put_to_the_model_rather_than_keeping_the_stand_in(
        redirect_paths):
    """Clause 1 (#2314): eligibility is decided on the text stage 1 gated on.

    #2241 widened the gate to `item.stage1_text()` and stopped there, so a video kept on
    the channel's own label reaches stage 2 rated on the stripped summary alone. Measured
    on the real run that made this load-bearing
    (`youtube:UCLKPca3kwwd-B59HNr-_lvA:X6l4lpA0_NY`, 2026-10-06): the gate saw 2,148 chars
    and matched `ai-llms` at weight 1.0, the 498 stored chars score 0.0, 0.0 is not above
    `LLM_KEYWORD_THRESHOLD`, so the model was never consulted and the row shipped
    `_keyword_fallback`'s relevance 1 — the only `grade_source: keyword` row of the day's
    37 survivors, and below `RELEVANCE_FLOOR`. A survivor slot and a grade never taken.

    The three asserts before the call are the premise, so the pass below cannot be a
    looser gate: the same item is still kept by stage 1, still scores 0.0 on the text
    stage 2 used to read, and the model stand-in is what supplied the number.

    The stored summary is a body and not an empty string, deliberately: an empty one is
    dropped by `stage2_score` before the callable is reached (#5042 as widened by #5189, and
    `test_a_body_less_survivor_carried_by_the_pre_strip_prose_is_dropped_like_the_title_carry`
    is that node), so an empty fixture here would report a #2314 regression that no longer
    exists. The recorded row this item was written for had 498 stored characters, so a body
    is also the shape of the record; what #2314 moved is which copy buys the call, and both
    numbers below are unchanged.
    """
    profile = _profile(redirect_paths)
    item = _item("gate-only", title=LINK_FARM_TITLE, summary=GATE_ONLY_SUMMARY,
                 gate_description=URL_ONLY_DESCRIPTION)

    assert [i.id for i in scoring_mod.stage1_filter([item], profile)] == ["gate-only"], \
        "the premise is a stage-1 keep; a dropped item proves nothing here"
    assert profile_mod.keyword_score(f"{item.title} {item.summary}", profile) == 0.0, \
        "the stripped text stopped being the shape under test"
    assert profile_mod.keyword_score(item.stage1_text(), profile) == 0.9, \
        "the gate text stopped carrying the only match"

    llm = RecordingLLM(relevance=6)
    scored = scoring_mod.stage2_score([item], profile, llm_call=llm)

    assert len(llm.asked) == 1, "the item was never put to the model"
    assert scored[0].grade_source == models_mod.GRADE_MODEL, \
        f"a gate-only keep came back {scored[0].grade_source} again"
    assert scored[0].relevance == 6, \
        "the relevance must be the model's grade, not the no-match stand-in of 1"
    # The object the writer's rows are built from, pinned here so the day-file test below
    # cannot pass on a rebuild that happens to re-read the raw row (`#2314` clause 4).
    assert scored[0].gate_description == URL_ONLY_DESCRIPTION


def test_a_weight_at_or_below_the_threshold_still_buys_no_call_from_either_copy(
        redirect_paths):
    """Clause 2 (#2314): widening the text must not widen the threshold's off switch.

    `keyword_score` is `max(topic weight)` over the topics an item matched, and eligibility
    is that number `>` `LLM_KEYWORD_THRESHOLD` — the property #2092 documents as
    "a weight is an off switch, not a dial" (`topics_switched_off`). Reading the wider
    text must not turn a 0.2 topic into a graded one, whichever copy its keyword sits in,
    or the switch would be text-shaped rather than profile-shaped.

    The two relevances differ, and that difference is the scope this change did NOT take:
    `_keyword_fallback` still reads the stripped summary (the owed ruling on #2241), so the
    item matched only in the pre-strip copy gets the no-match `relevance = 1` while the one
    matched in its own summary gets `int(round(0.2 * 10))` = 2. Both are `keyword`, and the
    call count is the clause: zero.
    """
    profile = _profile(redirect_paths)
    stripped = _item("low-weight-stripped", title=LOW_WEIGHT_TITLE,
                     summary=LOW_WEIGHT_PROSE)
    pre_strip = _item("low-weight-pre-strip", title=LOW_WEIGHT_TITLE, summary="",
                      gate_description=LOW_WEIGHT_DESCRIPTION)

    assert [i.id for i in scoring_mod.stage1_filter([stripped, pre_strip], profile)] == \
        ["low-weight-stripped", "low-weight-pre-strip"], \
        "both must reach stage 2 as survivors, or 'no call' tests a drop"

    llm = RecordingLLM(relevance=6)
    scored = scoring_mod.stage2_score([stripped, pre_strip], profile, llm_call=llm)

    assert llm.asked == [], "a topic at or below the threshold must not buy a call"
    assert [s.grade_source for s in scored] == ["keyword", "keyword"], scored
    assert [s.relevance for s in scored] == [2, 1], scored


def test_a_gate_only_keep_reaches_the_day_file_graded_and_with_its_gate_text(tmp_path):
    """Clauses 1 and 4 (#2314), across the two boundaries the unit tests cannot.

    `python -m intel_pipeline --score` is the process autonomy task #30 spawns: it
    re-reads `raw/<date>.jsonl`, scores it, and writes `intel-<date>.jsonl` with one
    `ScoredItem.to_json()` per line (`__main__.py:150`), which is the only file the writer
    reads. Two things have to survive that hand-off and both were missing on 2026-10-06:
    the grade (every one of the day's 37 rows that could only be a model grade was one) and
    the gate text itself — all 37 rows of `intel-2026-10-06.jsonl` carry
    `gate_description: ""` while the raw rows hold up to 2,148 chars, because
    `stage2_score` rebuilds the `ScoredItem` field-by-field and omitted the key, so the
    dataclass default is what `to_dict` wrote. `ScoredItem.to_dict`/`from_dict` already
    round-trip it (`models.py:111`, `:163`): a serializer test would pass against a run
    still dropping it, which is why this one drives the real command and reads the real
    file. The model here is the same loopback stub the other CLI tests use.

    The stored summary comes back byte for byte as it went in, and it is a body rather than
    an empty string: an empty one is dropped by `stage2_score` before any grade (#5042 as
    widened by #5189), which would leave this node with no row to hand over and no grade to
    follow. The widening is of who is asked, never of what is published, and the row's own
    summary is the published half of that.
    """
    home, feeds = _cli_home(tmp_path)
    today = _today_str()
    (feeds / "raw" / f"{today}.jsonl").write_text(
        _item("gateonly", source="youtube", title=LINK_FARM_TITLE,
              summary=GATE_ONLY_SUMMARY,
              gate_description=URL_ONLY_DESCRIPTION).to_json() + "\n")

    day, proc = _run_cli(home, 7, "--score")

    assert proc.returncode == 0, proc.stderr[-2000:]
    rows = [json.loads(l) for l in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines() if l.strip()]
    assert len(rows) == 1, f"{rows}\n{proc.stdout[-2000:]}"
    row = rows[0]

    assert row["grade_source"] == models_mod.GRADE_MODEL, \
        f"the gate-only keep shipped {row['grade_source']} again: {row['relevance']}\n" \
        f"{proc.stdout[-2000:]}"
    assert row["relevance"] == 7, "the day file must carry the model's grade"
    assert row["gate_description"] == URL_ONLY_DESCRIPTION, \
        "the gate text was dropped between the scorer and the day file"
    assert row["summary"] == GATE_ONLY_SUMMARY, (
        f"the published copy is not the stored summary: {row['summary']!r}")
    assert "LLM scored 1 of 1" in proc.stdout, proc.stdout[-2000:]


# --- #2577: an address may not reach past the end of its own line ---------------------

# `_GATE_URL_RUN` compiled `[^ ]` until #2577, and `[^ ]` matches a newline as readily as a
# space: an address that ended a line took that newline, and the first token of the line
# after it, out of the gate's input along with itself. `re.search(r"[^ ]", "\n")` is the
# whole mechanism, and it fires on the shape a YouTube description is made of — a link block
# followed by a `Timestamps:` ledger — so the token that disappears is routinely a heading or
# a label rather than prose nobody needed. It is a silent failure in both directions: an item
# whose only keyword sat in that position was dropped with nothing logged, and nothing about
# a keep-rate says so. The six nodes below are the property, the class, the other branch of
# the alternation, the ablation still being intact, the recorded row this came from, and the
# keep this change adds arriving in the day file with its address still in it.

# The clause-1 shape. `gripper` (robotics, PROFILE_MD above) is the ONLY keyword of the
# fixture profile anywhere in this block, and it is the FIRST token of the line AFTER a
# line-final address — the exact position the old class ate. The title holds no keyword, so
# keep versus drop can only ever be about that one token.
LINE_FINAL_URL_TITLE = "Bench notes from the Tuesday session"
LINE_FINAL_URL_DESCRIPTION = "\n".join([
    "📎 Slides: https://example.com/talk-notes",
    "gripper calibration ran long, so the sweep moved to Thursday",
])

# The clause-4 shape, from the other side: an address that ENDS a line and holds the only
# keyword in the row. Bounding the class to one line must not hand this row back — the
# address still has to leave the gate input whole, stopping at the newline rather than
# running through it. `vllm` occurs inside the address and nowhere else; the title and the
# second line hold no keyword.
ADDRESS_AT_LINE_END_TITLE = "Field notes from the workshop"
ADDRESS_AT_LINE_END_DESCRIPTION = "\n".join([
    "👉 Bench notes: https://vllm-project.github.io/vllm/bench",
    "Calibration logs are in the shared folder",
])

# Clause 5's fixture: the damaged half of the retained row's `gate_description`, verbatim
# from byte 0 of its `Speaker info:` heading to the end of the field — 823 of its 2,352
# characters, and all five of its addresses, every one of them line-final. The row is
# youtube:UCLKPca3kwwd-B59HNr-_lvA:HGfsfKaVuGY in the retained raw corpus; the prose the
# field carries before this block has no address in it, so nothing a newline-bounded run
# could reach across is being left untested by cutting it. Two of the five addresses are
# `https://www.…`, so the first alternation branch takes those and only the bare
# `www.…` branch is unexercised here — which is what the node above this one is for.
WITNESS_TITLE = "Parsing the Epstein Files for JMail — Palak Agarwal & Omar Alhait, Reducto"
WITNESS_LINK_AND_TIMESTAMPS = "\n".join([
    "Speaker info:",
    "- https://palakagarwal.me/",
    "- https://www.linkedin.com/in/palak06/",
    "- https://www.linkedin.com/in/oalhait",
    "- https://github.com/oalhait",
    "- https://docs.reducto.ai/overview",
    "",
    "Timestamps:",
    "0:00 - Document processing and Reducto",
    "2:02 - The JMail case study",
    "3:10 - Omar on the parsing challenge",
    "5:27 - JFlights and handwritten logs",
    "6:35 - Configure and inspect extraction",
    "7:41 - Scaling the document pipeline",
    "9:07 - Deploy an API pipeline",
    "10:14 - Generate a resume schema",
    "12:38 - Schemas informed by document content",
    "13:48 - Redaction and PDF metadata",
    "15:34 - Nested schemas and citations",
    "17:41 - Figures and hybrid OCR",
    "19:23 - Parsing as the foundation",
    "21:30 - Benchmarks and practical evaluation",
    "23:44 - Product design and training data",
    "26:12 - Tailor document configurations",
    "27:59 - Interactive exercise instructions",
])


def test_a_keyword_that_is_the_first_token_after_a_line_final_url_keeps_its_item(
        redirect_paths):
    r"""Clause 1 (#2577): the line after an address is that line's own business.

    The four asserts before the call are the fixture's shape, because the node is worthless
    if the shape drifts: the keyword is the profile's, it is alone in the block, and it is
    the first token of the line that FOLLOWS the address. Then the pair — the as-filed run
    takes `gripper` along with `https://example.com/talk-notes\n`, so the matcher sees
    nothing and the row was dropped on the day the pattern shipped; the module's bounded run
    leaves the newline and the token standing, and the row is kept.
    """
    profile = _profile(redirect_paths)
    all_kw = [kw for t in profile["topics"] for kw in t["keywords"]]
    item = _item("keyword-under-an-address", title=LINE_FINAL_URL_TITLE, summary="",
                 gate_description=LINE_FINAL_URL_DESCRIPTION)

    assert profile_mod.match_keywords(LINE_FINAL_URL_TITLE, all_kw) == [], \
        "the title gained a keyword, so the keep below would not be about the address"
    assert LINE_FINAL_URL_DESCRIPTION.splitlines()[1].split(" ")[0] == "gripper", \
        "the fixture's keyword is no longer the first token of the line after the address"
    assert [t["matched_keywords"] for t in
            profile_mod.keyword_match(LINE_FINAL_URL_DESCRIPTION, profile)] == [["gripper"]], \
        "something besides `gripper` matched, so the pair below is not one variable"
    assert profile_mod.match_keywords(
        GATE_URL_RUN_AS_FILED.sub(" ", LINE_FINAL_URL_DESCRIPTION), all_kw) == [], \
        "the as-filed run no longer eats this token, so 'dropped today' is not what is pinned"

    assert profile_mod.match_keywords(
        scoring_mod.gate_match_text(item), all_kw) == ["gripper"], \
        "the gate's own copy of the text still lost the token after the address"

    kept = scoring_mod.stage1_filter([item], profile)
    assert [i.id for i in kept] == ["keyword-under-an-address"], \
        "a keyword one line below an address still cannot carry a stage-1 keep"


def test_the_gate_ablation_class_is_the_one_re_honours_and_not_a_posix_name():
    r"""Clause 2 (#2577): `[^\s]`, the class Python reads — not `[^[:space:]]`, the name it does not.

    Two byte-exact asserts go through the module's own function: an address that ends a line
    leaves the newline and the next line's first token standing — two spaces where `Watch ` met
    the substitution space — and an address inside one line still leaves whole. Then the shipped
    run is pinned to the newline-bounded class by its own pattern string, which is the assert
    that fails if anyone reaches for the spelling the item offered instead.

    That spelling, `[^[:space:]]`, is not a POSIX class to `re`. It compiles as the negated
    literal set `[`, `:`, `s`, `p`, `a`, `c`, `e` — the six characters the item names, plus the
    bracket Python also reads into the class — with its `*` left quantifying a literal `]`
    rather than the class. So on `https://example.com/…`, whose host begins with `e`, it matches
    nothing at all: `sub` returns its input with every address and every keyword in it still
    standing. The last assert is the witness for that, on this node's own input — strictly worse
    than the bug the spelling was offered for, and silent.
    """
    item = _item("line-final", title="Watch", summary="",
                 gate_description="https://example.com/robot\n"
                                  "Timestamps: 0:00 intro and realtime robotics demo")
    mid_line = _item("mid-line", title="Notes", summary="",
                     gate_description="see https://example.com/robot for the bench "
                                      "and beyond")

    assert GATE_URL_RUN_AS_FILED.sub(" ", item.stage1_text()) == \
        "Watch   0:00 intro and realtime robotics demo", \
        "the as-filed damage this change is for is no longer what the old run does"

    assert scoring_mod.gate_match_text(item) == \
        "Watch  \nTimestamps: 0:00 intro and realtime robotics demo", \
        "the bounded run did not stop at the newline, or took the next line with it"
    assert scoring_mod.gate_match_text(mid_line) == \
        "Notes see   for the bench and beyond", \
        "an address inside one line is no longer removed whole"
    assert "example.com" not in scoring_mod.gate_match_text(mid_line), \
        "the run stopped short of the address and left its host in the gate input"

    assert scoring_mod._GATE_URL_RUN.pattern == r"https?://[^\s]+|www[^\s]+", \
        "the run the module ships is not the newline-bounded class this clause names"

    posix = re.compile(r"https?://[^[:space:]]*|www[^[:space:]]*")
    assert posix.sub(" ", item.stage1_text()) == item.stage1_text(), \
        "the POSIX spelling does ablate something on this input, so it is not the trap"


def test_the_scheme_less_www_branch_of_the_run_is_newline_bounded_too():
    """Clause 3 (#2577): the second branch of the alternation got the same class.

    `www[^ ]+` had the identical looseness and no scheme to hide behind — a channel footer
    line reading `See www.example.com/talk` followed by anything reached into that anything.
    Both directions are pinned, because bounding a branch is as easy to overdo as to omit:
    line-final, the newline and the next line's first token survive; mid-line, the address
    still leaves whole. The as-filed run is asserted on the same two inputs first, so the
    node cannot pass against a fixture that quietly stopped being the buggy shape.
    """
    line_final = _item("www-line-final", title="Notes", summary="",
                       gate_description="See www.example.com/talk\nTimestamps: 0:00 and slides")
    mid_line = _item("www-mid-line", title="Notes", summary="",
                     gate_description="see www.example.com/talk for the bench")

    assert GATE_URL_RUN_AS_FILED.sub(" ", line_final.stage1_text()) == \
        "Notes See   0:00 and slides", \
        "the scheme-less branch no longer ate the next line, so the fix below proves nothing"
    assert GATE_URL_RUN_AS_FILED.sub(" ", mid_line.stage1_text()) == \
        "Notes see   for the bench", \
        "the reference run no longer removes a mid-line scheme-less address"

    assert scoring_mod.gate_match_text(line_final) == \
        "Notes See  \nTimestamps: 0:00 and slides", \
        "the www branch still crosses the newline, or the newline no longer survives"
    assert scoring_mod.gate_match_text(mid_line) == "Notes see   for the bench", \
        "a mid-line www address is no longer removed whole"
    assert "www.example.com" not in scoring_mod.gate_match_text(mid_line), \
        "the www run stopped short and left the host in the gate input"


def test_bounding_the_run_to_one_line_did_not_weaken_the_address_ablation(redirect_paths):
    """Clause 4 (#2577, as amended at the gate): nothing that had to stop being a keep got one.

    Three rows go through `stage1_filter` together and exactly one of them comes back. The
    shipped address-only fixture `ADDRESS_ONLY_DESCRIPTION` — the row whose only keyword sits
    inside a URL address, which is what the clause names as the DROPPED row after the review
    rung refused the filed wording (`URL_ONLY_DESCRIPTION`'s `vllm` is in the channel's own
    prose label, so that fixture is the KEPT half of the #2463 pair and no diff can drop it
    without breaking `test_the_gate_keeps_a_link_only_description_the_stored_summary_lost`) —
    and the same shape with its address at the END of a line, which is the row this change had
    every incentive to let back in: bounding the run to a line is exactly what would leave a
    line-final address's keyword standing if the class were wrong. Staying dropped is therefore
    this change's own risk, not a restatement of #2463. The third row is
    `URL_ONLY_DESCRIPTION`, kept, its five addresses asserted keyword-free first so the keep
    cannot be an address's doing. The #2463 node
    `test_a_keyword_inside_only_a_url_address_stops_carrying_a_stage1_keep` covers the same
    pair over the frozen corpus and is green in this file at the commit this node was written
    in.
    """
    profile = _profile(redirect_paths)
    all_kw = [kw for t in profile["topics"] for kw in t["keywords"]]
    address_at_line_end = _item("address-at-line-end", title=ADDRESS_AT_LINE_END_TITLE,
                                summary="",
                                gate_description=ADDRESS_AT_LINE_END_DESCRIPTION)
    address_only = _item("address-only-shipped", title=LINK_FARM_TITLE, summary="",
                         gate_description=ADDRESS_ONLY_DESCRIPTION)
    prose_keep = _item("prose-keyword", title=LINK_FARM_TITLE, summary="",
                       gate_description=URL_ONLY_DESCRIPTION)

    assert profile_mod.match_keywords(ADDRESS_AT_LINE_END_TITLE, all_kw) == [], \
        "the title gained a keyword, so the drop below would not be about the address"
    assert [t["matched_keywords"] for t in profile_mod.keyword_match(
        ADDRESS_AT_LINE_END_DESCRIPTION, profile)] == [["vllm"]], \
        "the row's only keyword is no longer the one inside its line-final address"
    assert [t["matched_keywords"] for t in profile_mod.keyword_match(
        ADDRESS_ONLY_DESCRIPTION, profile)] == [["vllm"]], \
        "the shipped address-only fixture is no longer the row the clause is about"
    assert profile_mod.match_keywords(
        scoring_mod.gate_match_text(address_at_line_end), all_kw) == [], \
        "bounding the class to a line let a line-final address keep its keyword"
    assert profile_mod.match_keywords(
        scoring_mod.gate_match_text(address_only), all_kw) == [], \
        "the ablation stopped removing an address that ends its line"
    assert profile_mod.match_keywords(scoring_mod.gate_match_text(prose_keep),
                                     all_kw) == ["vllm"], \
        "the prose keep was lost with the loosening, which is a different bug than this one"
    urls = " ".join(ln.split("https://", 1)[1] for ln in URL_ONLY_DESCRIPTION.splitlines()
                    if "https://" in ln)
    assert not profile_mod.match_keywords(urls, all_kw), \
        f"a URL path of the fixture gained a keyword: {urls}"

    kept = scoring_mod.stage1_filter([address_at_line_end, address_only, prose_keep], profile)
    assert [i.id for i in kept] == ["prose-keyword"], \
        "an address-only row came back as a keep, or the prose row lost its place"


# What the gate's text for the fixture has to come out as, spelled by hand: the title, one
# space, `Speaker info:`, the five bullets reduced to a dash and the substitution space each,
# a blank line, and then the ledger — every byte from its header down required to arrive
# exactly as it went in. Deliberately not computed from either pattern: an expectation built
# by substituting with a regex could not notice a regex eating prose, which is the same reason
# `GATE_URL_RUN` is written out rather than imported.
WITNESS_LEDGER = WITNESS_LINK_AND_TIMESTAMPS.split("\n\nTimestamps:", 1)[1]
WITNESS_GATE_TEXT = (WITNESS_TITLE + " Speaker info:\n"
                     + "-  \n" * 5 + "\nTimestamps:" + WITNESS_LEDGER)


def test_the_recorded_witness_row_loses_only_its_addresses_from_the_gate_text():
    """Clause 5 (#2577): the row that was the evidence, put through the gate's own function.

    One assert decides it, against an expectation written out by hand rather than substituted
    by a pattern: the whole gate text byte for byte, five bare bullets where the five addresses
    were and every byte of the `Timestamps:` ledger from its header down untouched. That single
    comparison is the clause "loses only URL substrings" made literal — an address deleted
    instead of replaced by one space leaves a bullet a character shorter and fails it, and so
    does a run that reached across one newline, which would drop a header character or a label
    along with the address it started at. `Timestamps:` and `0:00` are the two tokens the filed
    span swallowed, so the three asserts before it check the same fixture under the as-filed
    run, which is where they vanish: without those, the node would still pass on a block that
    had quietly stopped being damaged by the old class. The asserts after it name the survivors
    in the tokens a reader cares about, in case the whole-text compare fails on something an
    exact-bytes diff does not explain.
    """
    item = _item("witness-reducto", title=WITNESS_TITLE, summary="",
                 gate_description=WITNESS_LINK_AND_TIMESTAMPS)
    out = scoring_mod.gate_match_text(item)
    as_filed_spans = [m.group(0) for m in
                      GATE_URL_RUN_AS_FILED.finditer(WITNESS_LINK_AND_TIMESTAMPS)]
    as_filed = GATE_URL_RUN_AS_FILED.sub(" ", item.stage1_text())

    assert len(as_filed_spans) == 5, \
        f"the as-filed run ate {len(as_filed_spans)} spans here, not five: {as_filed_spans}"
    assert as_filed_spans[0] == "https://palakagarwal.me/\n-", \
        "the as-filed run no longer eats a bullet here, so the row stopped being the witness"
    assert as_filed_spans[-1] == "https://docs.reducto.ai/overview\n\nTimestamps:\n0:00", \
        f"the filed span is gone: {as_filed_spans[-1]!r}"
    assert "Timestamps:" not in as_filed, \
        "the as-filed run left the ledger header, so the row stopped being the witness"
    assert "0:00 - Document processing and Reducto" not in as_filed, \
        "the as-filed run left the first timestamp, so the row stopped being the witness"

    assert out == WITNESS_GATE_TEXT, repr(out)

    assert "https://" not in out and "www." not in out, \
        "an address survived the run over the recorded row"
    assert out.count("Timestamps:") == 1, \
        "the ledger header is still being eaten, or now appears twice"
    assert "0:00 - Document processing and Reducto" in out, \
        "the label that went with the swallowed header is still gone"
    labels = re.findall(r"(?m)^(\d+:\d+) - ", WITNESS_LINK_AND_TIMESTAMPS)
    assert len(labels) == 17, \
        f"the fixture's ledger changed length: {len(labels)} labels"
    assert [l for l in labels if l not in out] == [], \
        "a timestamp label did not survive the run"


def test_the_row_this_change_brings_back_is_stored_and_published_with_its_address(tmp_path):
    """The matcher-only half of the acceptance, across the one process boundary here.

    The change makes one more kind of row a keep, and the suspicion that goes with that is a
    published copy that was edited to get there. So this drives the real
    `python -m intel_pipeline --score` — the command autonomy task #30 spawns, which re-reads
    `raw/<date>.jsonl` in its own process and writes `intel-<date>.jsonl`, the only file the
    writer reads — over the clause-1 row, the one the as-filed class dropped. Four things are
    asserted about the row that comes out: it exists, which is this fix crossing into a second
    process; `summary` is the bytes that went in, address and all; the raw day file comes back
    unmutated, because the ablated string must exist only as an argument to the matcher; and
    `_entry_body` renders that body byte for byte with the address the gate never saw still in
    it.

    A GitHub row, not a YouTube one, because the two publish through different branches:
    `_entry_body`'s feed branch runs `strip_link_footer`, which since #2143 removes any
    block carrying a URL for reasons of its own, so a rendered feed body holding no address is
    that policy and says nothing about this change. The GitHub branch renders the body as it
    stands, which is the only place a byte-identity claim about the published copy means what
    it is being made to mean here — and on this row one string is both the gate's input and
    the published copy (`gate_description` is empty for a GitHub row, so `stage1_text()` is
    title plus summary), which is as tight as matcher-only can be pinned.
    """
    home, feeds = _cli_home(tmp_path)
    today = _today_str()
    raw_text = _item("gh-under-address", source="github", title=LINE_FINAL_URL_TITLE,
                     summary=LINE_FINAL_URL_DESCRIPTION).to_json() + "\n"
    (feeds / "raw" / f"{today}.jsonl").write_text(raw_text, encoding="utf-8")

    day, proc = _run_cli(home, 7, "--score")

    assert proc.returncode == 0, proc.stderr[-2000:]
    rows = [json.loads(l) for l in
            (feeds / f"intel-{day}.jsonl").read_text().splitlines() if l.strip()]
    assert [r["id"] for r in rows] == ["gh-under-address"], \
        f"a keyword under a line-final address did not reach the day file: {rows}"
    row = rows[0]

    assert row["summary"] == LINE_FINAL_URL_DESCRIPTION, repr(row["summary"])
    assert "https://example.com/talk-notes" in row["summary"], \
        "the stored copy lost the address the gate ablated"
    assert row["gate_description"] == "", \
        "a GitHub row carries no pre-strip copy; the gate text must stay absent"
    assert (feeds / "raw" / f"{today}.jsonl").read_text(encoding="utf-8") == raw_text, \
        "the scoring pass rewrote the raw row it read"

    rendered = vw_mod._entry_body(models_mod.ScoredItem.from_dict(row))
    assert rendered == LINE_FINAL_URL_DESCRIPTION, repr(rendered)


# --- #3328: one dead feed must not be invisible inside a green run ----------------
#
# Fauna Robotics' channel_id 404s on every attempt of every scan while its
# neighbours return 200, so the aggregate coverage line reads 63 of 64 — nowhere
# near the half-coverage DEGRADED floor #739 built — and the run prints
# `Pipeline Complete` at exit 0 forever. Three nodes: the entry is out of the
# shipped config with a comment naming what stood there; a scan names every
# channel that failed all its attempts, after the loop, carrying the number of
# consecutive scans it has failed; and that count is in scanner state, cleared by
# a feed that fetches. None of them re-tunes COVERAGE_FLOOR or the #1281 budget:
# this item's premise is that both work as designed and the gap is per-channel
# visibility.

DEAD_FAUNA_CHANNEL_ID = "UCLcYVpBD0O8NkQI-A8qAvfQ"
_STUB_CHANNELS = [
    {"channel_id": DEAD_FAUNA_CHANNEL_ID, "name": "Fauna Robotics",
     "handle": "FaunaRobotics"},
    {"channel_id": "UCidle", "name": "Idle Watch", "handle": "IdleWatch"},
]


def test_the_404ing_fauna_robotics_feed_is_out_of_the_shipped_config():
    """#3328 clause 1: the entry is gone, and the file says what stood there.

    The comment is part of the clause, not decoration: a `channel_id:` line
    disappearing from this file is otherwise indistinguishable from "never
    tracked", and the id is the one thing needed to re-check the channel in a
    browser or to revert the removal from git history. Asserted as text, because a
    YAML parse drops the comment the clause is about.
    """
    import yaml
    path = INTEL_DIR / "config" / "youtube-channels.yml"
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert f"channel_id: {DEAD_FAUNA_CHANNEL_ID}" not in text, \
        "the config still attempts the channel whose feed 404s on every attempt"
    assert "handle: FaunaRobotics" not in text, \
        "the entry was renamed rather than removed, so the scan still tries it"
    # Still parses, and the id survives only inside a comment.
    channels = yaml.safe_load(text)["channels"]
    assert DEAD_FAUNA_CHANNEL_ID not in [c["channel_id"] for c in channels]
    assert len(channels) == _shipped_channel_count(), \
        "the file's channel_id lines and its parsed entries disagree"
    # The CONTIGUOUS comment block holding the marker, not just the lines that
    # carry it: the sentence naming the 404 wraps across lines that name neither
    # the item nor the id, and a scan for markers alone fails a correct note.
    at = next(i for i, l in enumerate(lines) if "#3328" in l)
    head = at
    while head > 0 and lines[head - 1].lstrip().startswith("#"):
        head -= 1
    tail = at
    while tail + 1 < len(lines) and lines[tail + 1].lstrip().startswith("#"):
        tail += 1
    joined = " ".join(lines[head:tail + 1])
    assert "#3328" in joined, "the why-line does not name the item that removed it"
    assert "404" in joined, "the why-line does not say the feed 404s"
    assert "every" in joined.lower(), "the why-line does not say every attempt failed"
    # Ordered where the entry stood, between the two neighbours it sat between, so
    # a reader of the Robotics block meets the reason there and not at the file's
    # foot — which is where a "do not re-add this" note does no good.
    assert text.index("handle: ArticulatedRobotics") < text.index(DEAD_FAUNA_CHANNEL_ID) \
        < text.index("handle: sheenrobotics"), "the why-line is not where the entry was"


def test_a_channel_that_fails_every_attempt_is_named_after_the_loop_with_a_count(
        monkeypatch, redirect_paths, feed_stub, capsys):
    """#3328 clause 2: attributable in the scan summary, not only mid-loop.

    The mid-loop `Error fetching RSS … after 4 of 4 attempts` line exists, but the
    summary is what a reader of a run actually sees, and the coverage line cannot
    carry it: 63 of 64 is the healthy-looking number #739 deliberately allows. Two
    facts are pinned — the channel's HANDLE (an id is not what anyone searches
    YouTube with) and the consecutive-scan count, so a second run reads `2` and a
    dead feed is told apart from one bad night.
    """
    monkeypatch.setattr(yt_mod, "RSS_FEED_URL", _stub_rss_url(feed_stub))
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config",
                        lambda: list(_STUB_CHANNELS))
    feed_stub.outcomes = {DEAD_FAUNA_CHANNEL_ID: 404, "UCidle": []}
    monkeypatch.setattr(yt_mod, "sleep", lambda s: None)
    _items, coverage = yt_mod.scan_youtube_channels()
    out = capsys.readouterr().out
    lines = out.splitlines()
    dead = [l for l in lines if "DEAD FEED" in l]
    assert len(dead) == 1, f"expected exactly one dead-feed line, got {dead!r}"
    assert "FaunaRobotics" in dead[0], f"the line omits the handle: {dead[0]!r}"
    assert DEAD_FAUNA_CHANNEL_ID in dead[0], "the line omits the channel_id"
    assert "1 consecutive scan" in dead[0], \
        f"the line carries no consecutive-scan count: {dead[0]!r}"
    # The idle channel is the other half of this node: its feed ANSWERED with an
    # empty list, so it belongs in the coverage numerator, and the pair is the
    # `FeedCoverage` the scanner hands `__main__.py`, which is what renders the
    # `YouTube feed coverage:` line a reader of the run reads. Asserted on the
    # returned object because the scanner function itself does not print that line.
    assert (coverage.fetched, coverage.attempted) == (1, 2), \
        f"the channel that fetched an empty feed is not counted as fetched: {coverage!r}"
    assert "IdleWatch" not in dead[0], \
        f"the idle channel is named on a DEAD FEED line: {dead[0]!r}"
    errs = [i for i, l in enumerate(lines) if "Error fetching RSS" in l]
    assert errs, "the stub never produced the mid-loop error to compare position with"
    assert lines.index(dead[0]) > errs[-1], \
        "the dead-feed line is inside the loop, not in the summary where totals are"
    assert coverage.degraded is False, \
        "#739's half-coverage gate moved: one dead feed of two must not degrade"


def test_the_dead_feed_count_survives_the_run_and_clears_when_the_feed_fetches(
        monkeypatch, redirect_paths, feed_stub):
    """#3328 clause 3: the count is state, so dead stays distinct from idle.

    Across runs, because the alternative is re-deriving it from run logs and
    `ls ~/lloyd-data/_pipeline/intel-runs/` holds one file written by autonomy
    #30's own redirect, never by repo code. Cleared by a FETCH and not by a video:
    a channel that returns bytes and posted nothing is idle, and counting that
    would flag every quiet channel as dying. The stub's outcomes are re-armed
    between scans against the SAME state file, the way a real run reloads state.
    """
    key = yt_mod.FEED_STREAK_STATE_KEY
    monkeypatch.setattr(yt_mod, "RSS_FEED_URL", _stub_rss_url(feed_stub))
    monkeypatch.setattr(yt_mod, "load_youtube_channels_config",
                        lambda: list(_STUB_CHANNELS))
    monkeypatch.setattr(yt_mod, "sleep", lambda s: None)

    def scan(outcomes):
        feed_stub.outcomes = outcomes
        yt_mod.scan_youtube_channels()
        return _state_json()

    st = scan({DEAD_FAUNA_CHANNEL_ID: 404, "UCidle": []})
    assert st[key][DEAD_FAUNA_CHANNEL_ID] == 1, "the first failed scan went uncounted"
    assert "UCidle" not in st[key], \
        "the channel whose feed returned an EMPTY list is counted as dead"
    assert st["youtube_coverage"] == {"fetched": 1, "attempted": 2}, \
        "the aggregate coverage this count is reported beside drifted"
    st = scan({DEAD_FAUNA_CHANNEL_ID: 404, "UCidle": []})
    assert st[key][DEAD_FAUNA_CHANNEL_ID] == 2, \
        "the count did not survive the run, so every run looks like its first"
    st = scan({DEAD_FAUNA_CHANNEL_ID: [], "UCidle": []})
    assert DEAD_FAUNA_CHANNEL_ID not in st[key], \
        "a feed that fetched again still carries its dead-feed count"
    assert st["youtube_coverage"] == {"fetched": 2, "attempted": 2}, \
        "the recovering scan stopped counting its own coverage"


# ══ #3873: the per-scan coverage/delivery series ════════════════════════════════════
#
# #739 made a degraded scan REPORTABLE — one line of stdout, and the one-slot
# `youtube_coverage` in `scanner-state.json` that the next scan overwrites. Nothing made one
# ACCUMULABLE, so the eight-scan YouTube blackout that had run since 2026-10-31 had no start
# date anywhere a human or a later run reads: coverage went to stdout, the task's own
# `objective_checks` regexes re-demanded `N of M feeds` from each run's transcript in wording
# that differed run to run, and the series could not be grepped back. The nodes below drive
# the real `main()` with the two network stages stubbed, and read the appended file from
# disk, because the thing at risk is a file a later scan cannot lose.


def _series_env(tmp_path, monkeypatch, *, fetched, attempted, raw_rows=0, written=0,
                gh_attempted=0, gh_failed=0, gh_raw_rows=0, github_scan=None):
    """Point the state, raw and series seams at `tmp_path`, then run one real `main()`.

    Every seam is patched where the CALLER reads it: `main()` imports
    `scan_youtube_channels` out of its source module inside the function, so the patch goes
    on that module; `state.get_raw_path` and the new `append_scan_series` read their
    module-level path globals at call time, so redirecting those three globals moves the
    whole run off the live vault. `--scan --write` is the invocation: it runs both stages the
    series row reports on and skips scoring, which would otherwise ask for an LLM.

    The GitHub stage is stubbed here too, which it was not before #4187: every node in this
    section reached live `api.github.com`, so the GitHub columns could not be pinned to a
    number. `gh_attempted`/`gh_failed` drive the stub's `RepoCoverage`, and `gh_raw_rows`
    saves that many `source: github` rows into the SAME day file the YouTube stub writes,
    because `github_raw_rows` counts that file rather than a return value. A node that wants
    the real scanner passes `github_scan` — the non-quota failure node does, against a
    `urlopen` it has already broken.
    """
    from intel_pipeline import state as ist
    from intel_pipeline import __main__ as entry
    from intel_pipeline.scanners import youtube_scanner as ys
    from intel_pipeline.scanners import github_scanner as gs

    feeds = tmp_path / "feeds"
    (feeds / "raw").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ist, "STATE_FILE", feeds / "scanner-state.json")
    monkeypatch.setattr(ist, "RAW_DIR", feeds / "raw")
    monkeypatch.setattr(ist, "SCAN_SERIES_FILE", feeds / "scan-series.jsonl")
    monkeypatch.setattr(entry, "load_profile", lambda *a, **k: {})

    def fake_scan(*args, **kwargs):
        items = [{"id": f"yt-{i}", "source": "youtube", "title": f"t{i}"}
                 for i in range(raw_rows)]
        if items:
            ist.save_raw_items(items, _utc_today())
        return items, ys.FeedCoverage(fetched=fetched, attempted=attempted)

    def fake_gh_scan(*args, **kwargs):
        items = [{"id": f"gh-{i}", "source": "github", "title": f"g{i}"}
                 for i in range(gh_raw_rows)]
        if items:
            ist.save_raw_items(items, _utc_today())
        return items, gs.RepoCoverage(attempted=gh_attempted, failed=gh_failed)

    monkeypatch.setattr(ys, "scan_youtube_channels", fake_scan)
    monkeypatch.setattr(gs, "scan_github_repos_with_coverage",
                        github_scan or fake_gh_scan)
    from intel_pipeline import vault_writer as vw
    monkeypatch.setattr(vw, "write_all_to_vault", lambda *a, **k: written)

    argv = ["intel-pipeline", "--scan", "--write"]
    code = _run_main(entry, argv)
    return code, [json.loads(ln) for ln in
                  (feeds / "scan-series.jsonl").read_text().splitlines() if ln.strip()], feeds


def _utc_today() -> str:
    """The day `main()` keys its raw read and its scored write on: `datetime.utcnow()`.

    Named because the stub saves under it and the row's `date` is asserted against it: the
    box runs at UTC-8, so a local-date helper here would save the day file under
    2026-11-06 while the run booked its row under 2026-11-07 and the count came back 0 —
    the very day-key mistake `__main__.py:66-72` documents for `--date`.
    """
    from datetime import datetime
    return datetime.utcnow().strftime("%Y-%m-%d")


def _run_main(entry, argv) -> int:
    """Run `main()` under a stubbed argv and return its SystemExit code, 0 if it returns."""
    import sys as _sys
    # Restored on the way out: `sys.argv` is process state, and an xdist worker runs other
    # files after this one — argparse takes `prog` from `argv[0]`, so a leaked argv moved
    # another file's `--help` wrapping (test_observation_compression_eval.py).
    saved = _sys.argv
    _sys.argv = list(argv)
    try:
        entry.main()
    except SystemExit as exc:
        return int(getattr(exc, "code", 0) or 0)
    finally:
        _sys.argv = saved
    return 0


def test_a_scan_appends_one_row_holding_the_coverage_the_scanner_reported(tmp_path,
                                                                         monkeypatch,
                                                                         capsys):
    """Clause 1: one JSON row per scan, carrying the date and the FeedCoverage numbers.

    Driven through the real `main()` rather than the writer helper, because the clause is
    about the scan: a helper that appends correctly while `main()` never calls it, or calls
    it twice, passes a unit test and fails the item. `fetched=1, attempted=63` is the live
    blackout's reading (2026-11-07), so the assertion is against the numbers the item was
    filed with.
    """
    code, rows, feeds = _series_env(tmp_path, monkeypatch, fetched=1, attempted=63,
                                    raw_rows=0, written=0)
    assert code == 1, "coverage 1 of 63 is degraded, so the run must not exit 0"
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["youtube_feeds_fetched"] == 1 and row["youtube_feeds_attempted"] == 63, row
    assert row["date"] == _utc_today(), row
    assert row["youtube_degraded"] is True, row
    assert (feeds / "scan-series.jsonl").is_file(), "the series is not under the feeds dir"


def test_the_row_carries_the_rows_it_appended_and_the_items_the_writer_wrote(tmp_path,
                                                                            monkeypatch):
    """Clause 2: coverage AND delivery in the same row, counted from the day file.

    `youtube_raw_rows` is 3 because the stub saved three items through the real
    `state.save_raw_items`, and the count is read back off `raw/<date>.jsonl` — the file a
    human reproduces with `wc -l`, which is how #3873 measured its own blackout. The GitHub
    half is not in the number: a row counting every source would show the blackout as a
    partial dip, since GitHub kept delivering 29-37 rows a scan while YouTube delivered 0.
    """
    _code, rows, _feeds = _series_env(tmp_path, monkeypatch, fetched=63, attempted=63,
                                     raw_rows=3, written=6)
    assert len(rows) == 1, rows
    assert rows[0]["youtube_raw_rows"] == 3, rows[0]
    assert rows[0]["items_written"] == 6, rows[0]
    assert rows[0]["youtube_degraded"] is False, rows[0]


def test_a_degraded_scan_books_its_row_before_the_degraded_exit(tmp_path, monkeypatch,
                                                                capsys):
    """Clause 3: the row is on disk even though the run exits 1 saying DEGRADED.

    The order is the clause. Booking the row after the `sys.exit(1)` would record every
    blackout as an ABSENT day, which is the evidence shape the item is filed against — eight
    scans whose contribution existed only as a line in eight transcripts.
    """
    code, rows, _feeds = _series_env(tmp_path, monkeypatch, fetched=1, attempted=63,
                                     raw_rows=1, written=0)
    out = capsys.readouterr().out
    assert code == 1 and "YouTube stage DEGRADED" in out, (code, out[-300:])
    assert len(rows) == 1, "the degraded scan left no row"
    assert rows[0]["youtube_raw_rows"] == 1 and rows[0]["items_written"] == 0, rows[0]


def test_two_scans_leave_two_rows_and_the_state_slot_holds_only_the_latest(tmp_path,
                                                                          monkeypatch):
    """Clause 4: the series accumulates; the single slot stays single.

    The second scan is the RECOVERY (63 of 63), so the pair on disk is the blackout's last
    day beside its first healthy one — which is the curve the item asks for. The earlier
    row must be byte-identical afterwards, not merely still present: `scanner-state.json` is
    rewritten wholesale every scan, and a series appended to the same dict would inherit
    that. The slot itself is asserted to hold the LATEST scan alone, since `--scan` prints
    it and #3328's dead-feed line is reported beside it.
    """
    first, rows, feeds = _series_env(tmp_path, monkeypatch, fetched=1, attempted=63,
                                     raw_rows=0, written=0)
    assert first == 1
    before = (feeds / "scan-series.jsonl").read_text()

    from intel_pipeline import __main__ as entry
    from intel_pipeline.scanners import youtube_scanner as ys
    from intel_pipeline import vault_writer as vw
    monkeypatch.setattr(ys, "scan_youtube_channels",
                        lambda *a, **k: ([], ys.FeedCoverage(fetched=63, attempted=63)))
    monkeypatch.setattr(vw, "write_all_to_vault", lambda *a, **k: 4)
    monkeypatch.setattr(entry, "load_profile", lambda *a, **k: {})
    # The scanner's slot, seeded. #4187 stubbed the GitHub stage in `_series_env`, and this
    # file used to exist only because the REAL `scan_github_repos` created it, so guarding
    # the read below with `if exists()` would have made the assert pass by reading nothing.
    # Creating the slot with a scanner-shaped entry and asserting the sentinel survives is
    # what gives the assert its subject back: the bytes read at the end are the ones the run
    # held. The node's claim is #3873's and is unchanged — `main()` writes no coverage key
    # into the scanner's slot.
    state_file = feeds / "scanner-state.json"
    state_file.write_text(json.dumps(
        {"github_repos": {"openclaw/openclaw": {"last_sha": "seeded-before-this-scan"}}}))
    assert _run_main(entry, ["intel-pipeline", "--scan", "--write"]) == 0

    rows = [json.loads(ln) for ln in
            (feeds / "scan-series.jsonl").read_text().splitlines() if ln.strip()]
    assert len(rows) == 2, rows
    assert rows[0]["youtube_feeds_fetched"] == 1, rows
    assert rows[1]["youtube_feeds_fetched"] == 63, rows
    assert (feeds / "scan-series.jsonl").read_text().startswith(before), "an old row moved"
    # The series is a NEW file, not a field of the state dict: `main()` writes no coverage
    # key of its own, so the slot's home is untouched by this change and stays the
    # scanner's single overwritten slot — `test_the_dead_feed_count_survives_the_run_and_clears_when_the_feed_fetches`
    # is the node that pins that slot holding the latest scan alone, and it is untouched by
    # this diff.
    #
    # The slot was seeded above, so this read is unconditional: a guarded `if exists()`
    # would have let the assert pass by reading nothing, which is the vacuity #4187 must not
    # leave behind. The sentinel is checked too, so the bytes proved below are the ones the
    # run held rather than a file this node happened to leave untouched.
    st = json.loads(state_file.read_text())
    assert st["github_repos"] == {"openclaw/openclaw": {"last_sha": "seeded-before-this-scan"}}, (
        "the scan rewrote or cleared the seeded slot, so the assert below would be about a "
        "file this run built, not the scanner's own state")
    assert "youtube_coverage" not in st, st.keys()


# --- the call budget sized to a measured full-coverage day (#4117) --------------
#
# 2026-11-13 is the first full-coverage YouTube day since 2026-11-05 (`scan-series.jsonl`:
# 62 of 63 feeds fetched, 32 written) and the first day on which the stage-2 call budget
# bit at scale. Stage 1 kept 129 of 223 raw rows — 120 youtube + 9 github — the
# `LLM_MAX_CALLS = 40` budget asked 40, and the settled day file holds
# `{model: 40, call_cap: 89}` with `(github, call_cap) = 9`: the GitHub half of the day
# was never asked, so `knowledge/` gained 32 entries, every one of them a video, and no
# GitHub note carried the date. The two nodes below replay that day and its overflow
# against the sized budget. Neither one touches the allocation rank (#2081) or the topic
# weights (#1380, ruled 2026-09-27): every row on both days scores the same keyword 1.0,
# so the key stays YouTube-first by `SOURCE_ALLOCATION_RANK` and the budget is the only
# variable in the outcome.

def _kw_full_items(n: int, source: str, prefix: str) -> list:
    """`n` survivors that all clear the stage-2 threshold at keyword score 1.0.

    Identical copy on purpose: the rank's discriminating components are the same for
    every row, which is the measured state of a real day's top of the scale (all 40
    asked rows and 57 of the 80 cap-held YouTube rows on 2026-11-13 scored exactly 1.0
    on the stripped copy), so what the day decides is decided by the budget alone.
    """
    return [_item(f"{prefix}{i}", source=source,
                  title="vllm speculative decoding", summary="vllm")
            for i in range(n)]


def test_a_full_coverage_day_of_129_survivors_is_graded_end_to_end(redirect_paths):
    """Clause 1: the measured full-coverage day now fits inside the budget.

    The 2026-11-13 day's 129 stage-1 survivors (120 videos ahead of 9 GitHub rows) go
    through `stage2_score` at its default budget with a stub grader, and all 129 are
    asked: `last_llm_calls == 129`, `last_cap_refused == 0`, no row comes back
    `grade_source: call_cap`, and all 9 GitHub rows carry a `model` grade — the half of
    the day the 40-call budget left ungraded and unwritten.

    The sizing is asserted with the behaviour, because the number is the change: 160
    covers the measured 129 with headroom, ~2 min at the one measured grade call's
    0.76 s against the 1800 s timeout of autonomy task #30 that the cap exists to
    respect. Cost is bounded and local: the 2026-11-13 run spent ~30 s of its 514 s on
    40 calls, and the day's whole expected wall clock at 129 calls is ~98 s of grading.
    """
    profile = _profile(redirect_paths)
    items = _kw_full_items(120, "youtube", "yt") + _kw_full_items(9, "github", "gh")
    assert len(items) == 129, "2026-11-13 kept 129 survivors: 120 youtube + 9 github"
    for it in items:
        assert profile_mod.keyword_score(
            scoring_mod.gate_match_text(it),
            profile) > scoring_mod.LLM_KEYWORD_THRESHOLD, \
            f"{it.id} is not eligible, so a call would never have been spent on it"

    llm = RecordingLLM(relevance=6)
    scored = scoring_mod.stage2_score(items, profile, llm_call=llm)

    assert scoring_mod.stage2_score.last_llm_calls == 129, (
        "the day's 129 eligible survivors must each be asked, not the first 40")
    assert scoring_mod.stage2_score.last_cap_refused == 0, (
        "a full-coverage day must not leave any survivor ungraded")
    assert len(llm.asked) == 129
    ungraded = [s.id for s in scored if s.grade_source == "call_cap"]
    assert ungraded == [], f"cap-refused rows on a day that fits the budget: {ungraded}"
    gh = [s for s in scored if s.source == "github"]
    assert len(gh) == 9 and all(s.grade_source == "model" for s in gh), (
        "the GitHub half of the day is what the 40-call budget never reached: "
        f"{[(s.id, s.grade_source) for s in gh]}")
    assert scoring_mod.LLM_MAX_CALLS >= 160, (
        "clause 1 sizes the budget at the measured day's 129 survivors with headroom "
        f"— 160 is ~2 min at the measured 0.76 s per grade call against the 1800 s "
        f"task timeout; this tree has {scoring_mod.LLM_MAX_CALLS}")


def test_the_budget_still_bounds_a_day_of_three_over_it(redirect_paths):
    """Clause 2: a bigger number is still a limit — which is what it exists to be.

    The cap is what stops a bad day of items turning autonomy task #30 into a 1800 s
    timeout (`LLM_MAX_CALLS`'s own comment above its definition), so raising it must not
    remove the rule. A day of
    `LLM_MAX_CALLS + 3` eligible survivors therefore still spends exactly
    `LLM_MAX_CALLS` calls and no more; the 3 overflow rows carry
    `grade_source: call_cap` and are the 3 rows `stage2_allocation_order` ranks last —
    the GitHub half, behind every video, the same shape the real day had —
    `vault_writer.refused_by_call_cap` still refuses each of them, and the list still
    returns in the caller's order, because the allocation decides who is asked and
    never the shape of the day file the writer reads back.
    """
    profile = _profile(redirect_paths)
    cap = scoring_mod.LLM_MAX_CALLS
    items = _kw_full_items(cap, "youtube", "yt") + _kw_full_items(3, "github", "gh")
    assert len(items) == cap + 3

    llm = RecordingLLM(relevance=6)
    scored = scoring_mod.stage2_score(items, profile, llm_call=llm)

    assert scoring_mod.stage2_score.last_llm_calls == cap, (
        "the budget must be spent exactly, not overrun because it was raised")
    assert scoring_mod.stage2_score.last_cap_refused == 3
    assert len(llm.asked) == cap, "the cap is a cap: no call after the budget is spent"
    refused = [s.id for s in scored if s.grade_source == "call_cap"]
    assert refused == ["gh0", "gh1", "gh2"], (
        f"the overflow must land on the GitHub rows the key ranks last: {refused}")
    order = scoring_mod.stage2_allocation_order(items, profile)
    assert [items[i].id for i in order[-3:]] == refused, (
        "the refused rows are not the ones the allocation ranks last, so the cap is "
        f"deciding by something other than the key: {refused}")
    assert sum(1 for s in scored if vw_mod.refused_by_call_cap(s)) == 3, (
        "refused_by_call_cap no longer refuses what the cap refused")
    assert all(not vw_mod.refused_by_call_cap(s)
               for s in scored if s.grade_source == "model")
    assert [s.id for s in scored] == [i.id for i in items], (
        "stage2_score must return the caller's order whatever the allocation did")

# ══ #4187: the series row grows its GitHub half ═════════════════════════════════════
#
# The row #3873 introduced reported one of the two feeds it writes: seven keys, none of
# them GitHub's, while `raw/<date>.jsonl` carried 30-31 GitHub rows a day and the series
# said nothing about any of them. So the file that answers "when did delivery stop"
# could answer it for YouTube only, and a day that read 4 repos and wrote 0 GitHub rows
# was the same row as a day that read none: the GitHub blackout #570 was filed for is
# still invisible here even after #3981 unfroze the timestamps. The nodes below drive the
# real `main()`, through the same fixture #3873 used, because the thing at risk is a file
# a later scan cannot lose — and they read the appended row off disk rather than a
# function's return value, since the clause is about the row.


def test_the_scan_row_reports_the_github_half_beside_the_youtube_half(tmp_path, monkeypatch):
    """Clause 1: three GitHub columns join the seven, and the seven still mean the same.

    `gh_raw_rows=31` and `raw_rows=2` land in ONE day file, so the two counts are read
    from the same bytes: 31 rows tagged `github`, 2 tagged `youtube`. That pairing is
    what makes this node refuse a writer that counted the whole file into both columns,
    or counted only the half it was written beside — the 2026-11-15 row is the live case,
    30 GitHub rows in the day file and no GitHub key anywhere near it.
    """
    from datetime import datetime

    code, rows, _feeds = _series_env(tmp_path, monkeypatch, fetched=63, attempted=63,
                                    raw_rows=2, written=4, gh_attempted=4, gh_raw_rows=31)
    assert code == 0, (code, "both halves healthy, so the exit-code rule is untouched")
    assert len(rows) == 1, rows
    row = rows[0]

    assert row["github_repos_attempted"] == 4, row
    assert row["github_raw_rows"] == 31, row
    assert row["github_degraded"] is False, row

    assert row["date"] == _utc_today(), row
    assert row["youtube_feeds_fetched"] == 63 and row["youtube_feeds_attempted"] == 63, row
    assert row["youtube_degraded"] is False, row
    assert row["youtube_raw_rows"] == 2, row
    assert row["items_written"] == 4, row
    datetime.strptime(row["scanned_at"], "%Y-%m-%dT%H:%M:%S")
    assert set(row) == {
        "date", "scanned_at",
        "youtube_feeds_fetched", "youtube_feeds_attempted", "youtube_degraded",
        "youtube_raw_rows", "items_written",
        "github_repos_attempted", "github_raw_rows", "github_degraded",
    }, "the row's key set is what a reader greps for; anything else is a rename"


@pytest.mark.parametrize("kind", ["http_500", "lost_egress"])
def test_a_github_failure_that_is_not_a_quota_hit_still_degrades_the_row(tmp_path, monkeypatch,
                                                                        kind):
    """Clause 2: a 500 or a lost connection degrades the row, not only a 403.

    The real `scan_github_repos_with_coverage` runs against a `urlopen` that fails the
    way GitHub fails when it is up but unhappy (`HTTPError` 500) and the way it fails
    when the box has no route (`URLError`) — egress loss, which the item names and which
    no quota ledger can ever see. Both were invisible before #4187 for the same reason
    #570 gave for a quota: `fetch_releases`/`fetch_commits`/`fetch_issues` folded every
    non-quota exception into `[]` and printed a line, so 0 items looked like nothing new.

    Asserted on the appended row, not on a return value, because the row is the witness
    the item is about; and on `github_repos_attempted == 1`, because "degraded, and it
    still read a repo" is a different claim from "the stage never reported".
    """
    import urllib.error
    import urllib.request
    from intel_pipeline.scanners import github_scanner as gs

    cfg = tmp_path / "github-repos.yml"
    cfg.write_text("repos:\n  - owner: openclaw\n    repo: openclaw\n"
                   "    track: [commits, issues]\n")
    monkeypatch.setattr(gs, "CONFIG_PATH", cfg)
    _gh_credential_absent(monkeypatch)

    def fake_urlopen(req, timeout=None):
        if kind == "http_500":
            raise urllib.error.HTTPError(req.full_url, 500, "server error", None, None)
        raise urllib.error.URLError("Network is unreachable")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    _code, rows, _feeds = _series_env(tmp_path, monkeypatch, fetched=63, attempted=63,
                                      github_scan=gs.scan_github_repos_with_coverage)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["github_degraded"] is True, (
        f"{kind}: a repo fetch that failed is reported as a quiet GitHub day again")
    assert row["github_repos_attempted"] == 1, row
    assert row["github_raw_rows"] == 0, row
    assert row["youtube_raw_rows"] == 0, row


@pytest.mark.parametrize("fetched,attempted,expected_code", [
    (63, 63, 0),
    (1, 63, 1),
], ids=["youtube_healthy_exit_0", "youtube_below_the_floor_exit_1"])
def test_a_github_stage_that_never_reports_still_books_its_row_at_todays_exit_code(
        tmp_path, monkeypatch, fetched, attempted, expected_code):
    """Clause 3: a GitHub stage that raises books a degraded row and does not move the exit code.

    The GitHub call sits outside the `try` that catches a raising YouTube stage, so before
    #4187 one unreachable repo or one malformed GitHub response ended the run before the
    series write — the blackout left no row at all, which is worse than a row saying
    "nothing new". Now the stage's own failure is caught where it is waited on, and the row
    says `github_degraded: true` with `github_repos_attempted: 0`: a stage that died, not a
    quiet GitHub day.

    The exit code is asserted against the rule in force today and unchanged by this item:
    1 only when YouTube coverage is below `COVERAGE_FLOOR`. That YouTube stays the only
    floor is a ruling, not an oversight — a GitHub repo list of 4 has no floor to fall
    through, so the row carries the GitHub reading and the exit code stays YouTube's.
    """
    def raising_scan(*args, **kwargs):
        raise RuntimeError("stub: the GitHub stage died before any repo was read")

    code, rows, _feeds = _series_env(tmp_path, monkeypatch, fetched=fetched,
                                     attempted=attempted, github_scan=raising_scan)
    assert code == expected_code, (code, rows, "the exit-code rule is not this item's to change")
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["github_degraded"] is True, row
    assert row["github_repos_attempted"] == 0, row
    assert row["github_raw_rows"] == 0, row
    assert row["youtube_feeds_fetched"] == fetched and \
        row["youtube_feeds_attempted"] == attempted, row
    # The floor is the scanner's own constant, not a ratio this node invents: degraded is
    # `fetched < attempted * COVERAGE_FLOOR` with COVERAGE_FLOOR = 0.5, which is also the
    # only thing that produces exit 1 here.
    from intel_pipeline.scanners.youtube_scanner import COVERAGE_FLOOR
    assert row["youtube_degraded"] is (fetched < attempted * COVERAGE_FLOOR), row


def test_the_github_count_is_the_day_files_github_rows_only(tmp_path, monkeypatch):
    """Clause 4: `github_raw_rows` counts `source == "github"`, the way the YouTube count is source-filtered.

    Both numbers come out of `state.count_raw_rows(date, source)`, so the only way this
    node goes red is a writer that counted the whole day file, or counted a source it was
    not asked for. 31 GitHub rows with 0 YouTube rows is the 2026-11-15 shape exactly —
    `raw/2026-11-15.jsonl` held 30 GitHub rows and no YouTube rows, and the series row for
    that day reported `youtube_raw_rows: 0` and nothing else, which read as a day the
    pipeline delivered nothing on.
    """
    _code, rows, feeds = _series_env(tmp_path, monkeypatch, fetched=63, attempted=63,
                                     raw_rows=0, written=0, gh_attempted=4, gh_raw_rows=31)
    assert len(rows) == 1, rows
    row = rows[0]
    day = sorted((feeds / "raw").glob("*.jsonl"))
    assert len(day) == 1, day
    lines = [ln for ln in day[0].read_text().splitlines() if ln.strip()]
    assert len(lines) == 31, "the day file is the denominator both counts read"
    assert row["github_raw_rows"] == 31, row
    assert row["youtube_raw_rows"] == 0, row
    assert row["github_repos_attempted"] == 4, row
    assert row["github_degraded"] is False, (
        "31 rows delivered is not a degraded GitHub day")


# ── a survivor with no body text is never graded and never published (#5042) ──
#
# The autonomy run of 2026-12-09 (task #30, coverage 63/63, 83 raw, stage 1 kept 33) put
# the day's HIGHEST relevance — 9/10 — on the YouTube Short `Testing if humanoid robots
# can actually clean #tech #innovation` and published it into
# `knowledge/robotics/youtube-digest.md` with this as its entire body:
#
#     None — the feed carried no description of this item
#
# Eight of that day's 43 YouTube rows had an empty stored `summary`, and 4 body-less rows
# cleared `RELEVANCE_FLOOR` across the 14 scored days before it, every one of them
# `grade_source: model` (9, 8, 8 and 6). Two feed shapes produce the empty `summary`: a
# Shorts upload whose feed carries no `media:description` at all, and a description that
# was nothing but a subscribe-link block, which `youtube_scanner.py:437`
# (`clip_body(strip_link_footer(raw_description))`) empties by design — 5 of the 8 were
# that second shape, so neither the source nor a tag can see it. What both have in common
# is the field `_score_prompt` shows the model, so the model was asked to grade a title and
# answered 9. Stage 1 keeping the row on a title token is correct and untouched here; the
# defect is asking a grader to rate nothing.
#
# The three routes a fix has to close are all in this file: stage 2 must not call the model
# for such a row, the grade store must not be able to answer for it, and the writer must
# not publish one that arrived in a day file written before this existed.

NOBODY_ID = "youtube:UCzWnSedVeqUyze_R6M5BqwA:TWYM8mRB4pE"
NOBODY_TITLE = "Testing if humanoid robots can actually clean #tech #innovation"
NOBODY_WHY = ("Directly addresses humanoid robotics, a core interest, and the "
              "cleaning task is a concrete benchmark")
BODY_TEXT = ("A humanoid platform tidies a kitchen floor on a scripted routine; the "
             "clip is the vendor's own footage of the run.")


def _body_less(**kw):
    """The 2026-12-09 row: title carries the topic keyword, stored `summary` is empty.

    `gate_description` is the pre-strip text the scanner keeps for the stage-1 gate
    (#2241), which for this row was a `Subscribe to watch more Core Memory videos` link
    block — so the fixture reproduces both the emptiness and the fact that the feed DID
    serve a description. The item's own claim that "the feed carried no description" is
    false for it, which is why the condition is the stored summary and nothing else.
    """
    kw.setdefault("item_id", NOBODY_ID)
    kw.setdefault("source", "youtube")
    kw.setdefault("title", NOBODY_TITLE)
    kw.setdefault("summary", "")
    kw.setdefault("gate_description", NOBODY_TITLE)
    return _item(**kw)


def _body_full(**kw):
    """A twin of that row which carries a summary, so the drop cannot be a blanket stop."""
    kw.setdefault("item_id", "youtube:UCzWnSedVeqUyze_R6M5BqwA:twin0000000")
    kw.setdefault("source", "youtube")
    kw.setdefault("title", "A humanoid robot sorts parts off a conveyor")
    kw.setdefault("summary", BODY_TEXT)
    kw.setdefault("gate_description", kw["title"])
    return _item(**kw)


def _knowledge_prose(home: Path) -> str:
    """Every byte of prose the knowledge tree holds, joined for a substring assertion."""
    tree = home / "obsidian" / "knowledge"
    return "".join(p.read_text() for p in tree.rglob("*.md")) if tree.is_dir() else ""


def test_a_body_less_survivor_is_never_put_to_the_model_while_its_twin_is(redirect_paths):
    """Clause 1: the callable is never shown a row with nothing in its body.

    `RecordingLLM` records every prompt it was handed, so this proves the absence from
    the CALL rather than from the returned list: the body-less row's title must appear in
    no prompt, and its twin's must appear in exactly one. Both rows match `robotics`
    (weight 0.7, keyword `humanoid`) so both are eligible — eligibility is not what
    separates them, having a body is.
    """
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=9)

    scored = scoring_mod.stage2_score([_body_less(), _body_full()], profile,
                                      llm_call=llm)

    assert [s.id for s in scored] == [_body_full().id], (
        "the body-less row came back, so it is still a candidate for the vault")
    assert len(llm.asked) == 1, (
        f"one call was owed and {len(llm.asked)} were made: the drop must not spend a "
        f"call, since on 2026-11-13 the budget left 89 of 129 survivors ungraded")
    assert NOBODY_TITLE not in llm.asked[0], (
        "the model was handed the body-less row's title, which is the prompt that "
        "answered 9/10 on 2026-12-09")
    assert _body_full().title in llm.asked[0]
    assert BODY_TEXT[:40] in llm.asked[0], "the twin must still be graded on its body"
    assert scoring_mod.stage2_score.last_no_body == 1
    assert scored[0].relevance == 9, "the twin's grade is unaffected by the drop"


def test_a_body_less_item_takes_no_entry_into_the_knowledge_tree(redirect_paths, capsys):
    """Clause 2: no `### <title>` block, so the `None —` body has no route left.

    The whole scoring route is crossed, in the order `__main__.py` runs it — stage 1,
    stage 2 with an injectable model, the day file written from what stage 2 returned, then
    `write_all_to_vault` reading that file — because the day file is the ONLY artifact the
    writer reads: a row absent from it cannot be published, by this run or by a later
    `--write`. That is why the writer itself is not touched. The item rules on its first
    paragraph that the writer's `None —` line is correct behaviour for an empty section, and
    two contracts this file is pinned by depend on that line still being reachable: #1155's
    promise that an empty summary with a real scorer `why` publishes the `why`
    (`test_an_empty_summary_falls_back_to_the_scorers_own_reason`) and
    `test_the_placeholder_survives_only_when_summary_and_why_are_both_empty`, which asks
    for the placeholder to be written. Refusing it in the writer would break both, and
    `test_replaying_the_two_stored_rows_writes_neither_ad_to_the_digest` in
    `tests/test_intel_pipeline_body.py` asserts the placeholder IS written for one of its
    two stored rows. The defect is upstream, in asking a grader to rate nothing.

    The assertion is on the published TEXT, not a return code: 29 entries in the live tree
    carry that `None —` body today, so absence of the ENTRY is what has to be proven.
    """
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=9)

    # The scoring pass over both rows, then the day file written from its output exactly
    # as `__main__.py:163-170` does it. No fixture hand-writes a row into the day file.
    scored = scoring_mod.run_scoring_pipeline([_body_less(), _body_full()], profile,
                                              llm_call=llm)
    day = "2026-09-11"
    feeds = (redirect_paths / "lloyd" / "_pipeline" / "vault-derived" / "memory"
             / "feeds")
    feeds.mkdir(parents=True, exist_ok=True)
    with open(feeds / f"intel-{day}.jsonl", "w") as fh:
        for si in scored:
            fh.write(si.to_json() + "\n")
    capsys.readouterr()

    written = vw_mod.write_all_to_vault(day)
    out = capsys.readouterr().out

    assert written == 1, (
        "exactly the twin with a body may be published; the batch wrote "
        f"{written}")
    assert _knowledge_entries(redirect_paths) == 1, (
        "an entry block appeared for the body-less row")
    text = _knowledge_prose(redirect_paths)
    assert _body_full().title in text, "the twin stopped publishing"
    assert NOBODY_TITLE not in text, "the body-less row's title reached the tree"
    assert f"### {NOBODY_TITLE}" not in text, (
        "an `### <title>` entry block exists for the body-less row")
    assert vw_mod.NO_ITEM_DESCRIPTION not in text, (
        "the `None — the feed carried no description of this item` body was published "
        "from the scoring route")
    assert _body_less().url not in text, "the body-less row's URL reached the tree"
    assert NOBODY_TITLE not in out, (
        "the writer was handed the body-less row at all, which means the day file still "
        "carries it: " + out)


def test_a_cached_grade_cannot_resurrect_a_body_less_item(redirect_paths, capsys):
    """Clause 3 (and the store half of clause 2): the stored 9 never answers, and the
    row takes no entry into the day file even with that grade on disk.

    `grades.jsonl` on this box holds a relevance-9 row for `NOBODY_ID` since 2026-12-09,
    and `load_grade_store` answers an id from the store without asking the model — while
    `stage2_allocation_order` still spends the slot either way (#2139). A guard placed
    below that lookup therefore replays the 9 out of the store and the writer publishes it
    again, which is why `last_grade_cache_hits` must stay 0 here: it is the number that
    says the store was never consulted for this row.

    The route is then driven to its end — day file from what came back, then the writer
    reading that file — because a stored grade that stopped calling the model could still
    put a row in the day file, and the day file is the only thing the writer reads. A twin
    with a body rides along so the writer is demonstrably working in this fixture rather
    than having written nothing at all.
    """
    profile = _profile(redirect_paths)
    store = redirect_paths / "lloyd" / "_pipeline" / "vault-derived" / "memory" / "feeds" / "grades.jsonl"
    store.write_text(json.dumps({"id": NOBODY_ID, "relevance": 9,
                                 "why": NOBODY_WHY, "projects": [],
                                 "category": "robotics"}) + "\n")
    assert scoring_mod.load_grade_store()[NOBODY_ID]["relevance"] == 9, (
        "the fixture store must hold the grade, or this node proves nothing")
    llm = RecordingLLM(relevance=9)

    scored = scoring_mod.stage2_score([_body_less(), _body_full()], profile,
                                      llm_call=llm)

    assert [s.id for s in scored] == [_body_full().id], (
        "the stored grade put the body-less row back into the result")
    assert all(NOBODY_TITLE not in p for p in llm.asked), (
        "the model was asked about a row with no body")
    assert scoring_mod.stage2_score.last_grade_cache_hits == 0, (
        "the store answered for it, which is the resurrection this clause forbids")
    assert scoring_mod.stage2_score.last_no_body == 1

    day = "2026-09-11"
    feeds = (redirect_paths / "lloyd" / "_pipeline" / "vault-derived" / "memory"
             / "feeds")
    feeds.mkdir(parents=True, exist_ok=True)
    with open(feeds / f"intel-{day}.jsonl", "w") as fh:
        for si in scored:
            fh.write(si.to_json() + "\n")
    day_rows = (feeds / f"intel-{day}.jsonl").read_text()
    assert NOBODY_ID not in day_rows, (
        "the cached grade still wrote a row into the day file the writer reads")
    capsys.readouterr()

    written = vw_mod.write_all_to_vault(day)
    assert written == 1, f"the batch wrote {written}; only the twin may be published"
    text = _knowledge_prose(redirect_paths)
    assert f"### {NOBODY_TITLE}" not in text, (
        "an entry block was published for the body-less row out of a cached grade")
    assert vw_mod.NO_ITEM_DESCRIPTION not in text, (
        "the `None — the feed carried no description of this item` body was published "
        "out of a cached grade")


def test_the_drop_is_emptiness_alone_and_leaves_stage_1_and_both_sources_alone(
        redirect_paths):
    """Clause 4: the condition is the stored summary, nothing else.

    Four things that must NOT change, each asserted rather than assumed:
      * a YouTube row with a summary is graded (the drop is not a YouTube stop);
      * a GitHub row whose feed body was EMPTY arrives carrying the literal
        `"No description"` the scanner substitutes (`github_scanner.py:465` and `:536`), so
        no GitHub row in production has an empty summary: it is graded exactly as it is
        today, and the GitHub half of a day keeps writing what it writes today;
      * a GitHub row that genuinely has no summary is dropped on the SAME predicate, not
        on a source test: emptiness is the rule and the source is not;
      * stage 1 still keeps the body-less row on its title token. Replaying the live
        profile against the real row matched `robotics` on `humanoid`, NOT on `#tech` or
        `#innovation` as this item first read it, so no keyword-tightening could fix this
        and the gate text stays the gate's own.
    """
    profile = _profile(redirect_paths)

    llm = RecordingLLM(relevance=7)
    yt = scoring_mod.stage2_score([_body_full()], profile, llm_call=llm)
    assert len(yt) == 1 and len(llm.asked) == 1, "a YouTube row with a body was dropped"

    # The shape the GitHub scanner actually produces for an itemless release: the
    # scanner writes the literal "No description" into `summary` (`github_scanner.py:465`
    # and `:536`), so no GitHub row ever reaches stage 2 with an empty one and none of
    # them is dropped by this guard. The title carries a fixture keyword so the row is
    # stage-2 ELIGIBLE — otherwise it is graded by the keyword fallback and the call
    # count proves nothing about its path being unchanged.
    gh = _item(item_id="github:owner/repo:1", source="github",
               title="A gripper release for the humanoid arm", summary="No description")
    llm2 = RecordingLLM(relevance=7)
    gh_out = scoring_mod.stage2_score([gh], profile, llm_call=llm2)
    assert len(gh_out) == 1 and len(llm2.asked) == 1, (
        "the GitHub shape the scanner actually produces was dropped or stopped being "
        "graded: " + repr(gh_out))

    gh_empty = _item(item_id="github:owner/repo:2", source="github",
                     title="humanoid gripper release", summary="")
    assert scoring_mod.stage2_score([gh_empty], profile,
                                    llm_call=RecordingLLM(relevance=7)) == [], (
        "an empty GitHub summary is judged by a different rule than an empty YouTube one")

    assert models_mod.stores_no_body(_body_less()) is True
    assert models_mod.stores_no_body(_body_full()) is False
    assert models_mod.stores_no_body(_item(summary="   \n ")) is True, (
        "whitespace renders nothing a reader could read")
    src = (INTEL_DIR / "intel_pipeline" / "scoring.py").read_text()
    assert 'source == "youtube"' not in src and "source == 'youtube'" not in src, (
        "the drop grew a source test, which is the scoping this clause forbids")

    kept = scoring_mod.stage1_filter([_body_less()], profile)
    assert [i.id for i in kept] == [NOBODY_ID], (
        "stage 1 stopped keeping a row it can still match; the gate's job is interest, "
        "stage 2's is having something to say")
    assert "humanoid" in scoring_mod.gate_match_text(_body_less())


def test_the_run_names_the_body_less_drop_in_its_summary(redirect_paths, capsys):
    """Clause 5: the count is reported, in the shape the other holds are reported in.

    A drop that only prints inside `stage2_score` would be invisible afterwards: the
    stage-1 line says what the gate KEPT and the day file holds no trace of a row that
    never entered it, so the only surviving record is the run summary. The named counts
    beside it — `Held N item(s) below relevance floor`, printed by
    `vault_writer.write_all_to_vault`, and `NEVER
    ASKED:` here — are the shape copied, and both numbers are asserted: the count and the
    pre-drop denominator, so `1 of 2` cannot silently become `1 of 1`.

    Three survivors and two drops, because the second drop is the class #5189 adds: the
    title-carried row of 2026-12-09 (`_body_less`) and the ad-carried row of 2026-12-14
    (`_ad_carried`), whose keyword survives only in the channel's pre-strip boilerplate. The
    widened guard has to count both in the same line, and the third row — a twin with a body
    — is why the numerator is 2 and not 3.
    """
    profile = _profile(redirect_paths)
    llm = RecordingLLM(relevance=9)

    items = [_body_less(), _ad_carried(), _body_full()]
    scored = scoring_mod.run_scoring_pipeline(items, profile, llm_call=llm)
    out = capsys.readouterr().out

    assert "NO BODY: 2 of 3 survivors" in out, out
    assert "stores_no_body" in out, "the named count must name the predicate it used"
    # The two numbers have to agree, or the line is decoration: the denominator is the
    # survivor count BEFORE the drop and the list the caller holds is the one AFTER it.
    assert scoring_mod.stage2_score.last_no_body == 2
    assert len(scored) == len(items) - scoring_mod.stage2_score.last_no_body, (
        f"the summary reported a drop but the returned list is {len(scored)} of "
        f"{len(items)}; the count and the shrink must be the same event")


def test_a_body_less_survivor_carried_by_the_pre_strip_prose_is_dropped_like_the_title_carry(
        redirect_paths):
    """Retargeted by #5189: this node used to pin the defect, and the shape IS the row.

    Until this round the node here was called
    `test_the_emptiness_alone_is_not_the_condition_a_tag_probing_keep_keeps_its_grade` and it
    asserted the OPPOSITE of what it now asserts: that this same fixture — an empty stored
    `summary`, a title carrying no topic keyword, a keyword sitting in the pre-strip
    description as prose — was handed to the callable (`len(llm.asked) == 1`) and came back
    `grade_source: model`. #5042's guard carried a third term, a second
    `keyword_score(f"{title} {summary}")` above the threshold, whose only effect was to spare
    this row, on the theory that stage 1 had kept it by its `source_tags` and that #2092 needs
    the grade as the instrumentation for switching a noisy tag off.

    That class cannot reach the guard. `stage1_filter` dropped `if matched or
    item.source_tags` on 2026-09-11 and has matched on `gate_match_text(item)` since #2463;
    `keyword_match` is handed a string and never sees an item, so `source_tags` is not
    something a keep can be attributed to — and this fixture has no tags at all, because
    `_item`'s `tags` default is `()` (tests/test_intel_pipeline_scorer.py:189). What the term
    did spare is the 2026-12-14 row below: ad copy that scores above the threshold on the gate
    text and 0.0 on the row's own text, which bought a survivor slot, a grade call, a
    relevance 8, and a published `None — the feed carried no description of this item`. The
    fixture here is the same shape under the fixture profile, so it is now asserted to be
    dropped: no call, no row, and `last_no_body` counts it.
    """
    profile = _profile(redirect_paths)
    item = _item("ad-carried", title=LINK_FARM_TITLE, summary="",
                 gate_description=URL_ONLY_DESCRIPTION)
    llm = RecordingLLM(relevance=2)

    assert stores_no_body(item) is True, (
        "the fixture is no longer empty-bodied, so this node proves nothing about the "
        "emptiness half of the drop")
    assert profile_mod.keyword_score(f"{item.title} {item.summary}", profile) == 0.0, (
        "the row's own text gained a keyword, so it is no longer the ad-carried shape")
    assert profile_mod.keyword_score(scoring_mod.gate_match_text(item), profile) == 0.9, (
        "the pre-strip prose stopped carrying the only match, so nothing is under test here")

    scored = scoring_mod.stage2_score([item], profile, llm_call=llm)

    assert llm.asked == [], (
        "the callable was handed a row whose body is empty and whose only keyword is the "
        "channel's ad copy — the row #5189 closes")
    assert scored == [], f"the ad-carried row was returned: {scored}"
    assert scoring_mod.stage2_score.last_no_body == 1, (
        "the drop happened without being counted, so the run summary cannot report it")


# ── the keep an ad block bought (#5189) ────────────────────────────────────────────
#
# The autonomy run of 2026-12-14 (task #30, coverage 63/63 feeds, stage 1 kept 21, 21/21
# model-graded, 14 written) put `### Anthropic’s Model 7 Just Crossed a TERRIFYING Line`
# into `knowledge/ai-llms/youtube-digest.md` at Relevance 8/10 with this as its entire body:
#
#     None — the feed carried no description of this item
#
# Its stored `summary` is empty, its title matches no topic of any profile, and its
# `source_tags` (`['TheAiGrid']`) match nothing — so the only thing that carried the keep was
# the channel's own subscribe/newsletter/chapters block, which the scanner had already
# stripped out of `summary` and which #2463's URL ablation leaves standing as prose: the bare
# `ai` of `🎓 Learn AI With Me For Free -` and of `19:42 AI is starting to build AI`, against
# the live profile's `ai-llms` keyword list. `clip_body(strip_link_footer(gate_description))`
# returns the empty string for the block, so every character that bought the keep, the call
# and the publish is a character the strip exists to remove before anything is graded.
#
# This is #5042's class arriving by a route #5042's guard did not contemplate: the guard's
# spare term read the row's own text, and only the gate text carried the keyword. The grade is
# now cached in `grades.jsonl` at relevance 8, which is why the guard has to sit above the
# lookup — the test below writes that row into a redirected store rather than trusting it.

AD_ID = "youtube:UCbY9xX3_jW5c2fjlZVBI4cg:KTdwmDSdLws"
# The recorded bytes, U+2019 and all: a straight apostrophe would be a different title.
AD_TITLE = "Anthropic’s Model 7 Just Crossed a TERRIFYING Line"
AD_WHY = ("Directly addresses AI/LLM developments, a core interest, despite the "
          "sensationalist title.")
# The 610 characters of `gate_description` the raw row carries, copied verbatim from
# `raw/2026-12-14.jsonl`; the length is asserted below so an edit here cannot silently drift
# away from the record.
AD_DESCRIPTION = "\n".join([
    '🌐Subscribe To My Newsletter - https://aigrid.beehiiv.com/subscribe',
    '🎧 Listen on Spotify: https://creators.spotify.com/pod/profile/TheAIGRID/',
    '🎓 Learn AI With Me For Free - https://www.skool.com/the-aigrid-community-1726',
    'Get your Free AGI Preparedness Guide - https://theaigrid.kit.com/agi',
    '',
    '🐤 Follow Me on Twitter https://twitter.com/TheAiGrid',
    '',
    '⏱️ Chapters',
    '0:00 Intro',
    '1:37 What Anthropic actually announced',
    '5:12 What Model 7 actually did',
    '10:23 The rogue copy problem',
    '14:07 Model 7 can think without showing its work',
    '19:42 AI is starting to build AI',
    '25:03 Why Anthropic hit the brakes',
    '28:08 What this means for you',
])
# One substitution, named: the fixture profile's `ai-llms` list (`PROFILE_MD`) carries
# `agent, llm, mcp, vllm` and no bare `ai`, so the recorded carry — that bare token, a
# keyword of the live list — is reproduced with the fixture list's own keyword in an ad line
# of the same shape: one prose keyword, one address, inside the block the strip removes.
# Nothing else here is authored; the rest is the raw row.
AD_CARRY = ("\n\n\U0001F393 Learn to build vLLM agents with me for free - "
            "https://www.skool.com/the-aigrid-community-1726")


def _ad_carried(**kw):
    """The 2026-12-14 row: empty stored `summary`, keyword only in the pre-strip ad block."""
    kw.setdefault("item_id", AD_ID)
    kw.setdefault("source", "youtube")
    kw.setdefault("title", AD_TITLE)
    kw.setdefault("summary", "")
    kw.setdefault("tags", ["TheAiGrid"])
    kw.setdefault("gate_description", AD_DESCRIPTION + AD_CARRY)
    return _item(**kw)


def test_the_recorded_ad_carried_row_makes_no_call_and_takes_no_row_from_a_cached_grade(
        redirect_paths, capsys):
    """Clause 2 (#5189): the recorded row, replayed, reaches nothing downstream.

    Three routes, driven in one pass, because each was independently enough to publish it: the
    CALLABLE (a prompt built from a title and an empty body, which the model answered 8), the
    GRADE STORE — `grades.jsonl` holds relevance 8 for this id since that run, written here
    into the redirected store rather than assumed, and a guard below the lookup would replay
    it — and the DAY FILE the writer reads, which is the only artifact that can put a
    `None — the feed carried no description of this item` into `knowledge/`. The twin with a
    body rides along so a zero from the writer reads as the guard working and not as a batch
    that wrote nothing.

    The two fixture asserts at the top are the premise: the ad block is still the 610
    characters the raw row carries, and `strip_link_footer` still removes all of it, which is
    what makes this row's whole carry boilerplate rather than some of it.
    """
    profile = _profile(redirect_paths)
    feeds = (redirect_paths / "lloyd" / "_pipeline" / "vault-derived" / "memory"
             / "feeds")
    feeds.mkdir(parents=True, exist_ok=True)
    (feeds / "grades.jsonl").write_text(json.dumps({
        "id": AD_ID, "relevance": 8, "why": AD_WHY, "projects": [],
        "category": "ai-llms"}) + "\n")
    assert scoring_mod.load_grade_store()[AD_ID]["relevance"] == 8, (
        "the fixture store must hold the recorded grade, or this node proves nothing")
    assert len(AD_DESCRIPTION) == 610, (
        "the fixture is no longer the raw row's 610 gate characters: "
        f"{len(AD_DESCRIPTION)}")
    assert body_mod.clip_body(body_mod.strip_link_footer(AD_DESCRIPTION)) == "", (
        "part of the ad block now survives the strip, so this is no longer a row whose "
        "entire carry is the text the strip removes")

    llm = RecordingLLM(relevance=8)
    scored = scoring_mod.stage2_score([_ad_carried(), _body_full()], profile,
                                      llm_call=llm)

    assert all(AD_TITLE not in p for p in llm.asked), (
        "the callable was shown the ad-carried row: " + repr(llm.asked)[:300])
    assert [s.id for s in scored] == [_body_full().id], (
        "the ad-carried row was returned by stage2_score")
    assert scoring_mod.stage2_score.last_no_body == 1
    assert scoring_mod.stage2_score.last_grade_cache_hits == 0, (
        "the store answered for a row the guard should have dropped before the lookup")

    day = "2026-09-11"
    with open(feeds / f"intel-{day}.jsonl", "w") as fh:
        for si in scored:
            fh.write(si.to_json() + "\n")
    assert AD_ID not in (feeds / f"intel-{day}.jsonl").read_text(), (
        "the dropped row is in the day file, which is the only thing the writer reads")
    capsys.readouterr()

    written = vw_mod.write_all_to_vault(day)
    assert written == 1, f"the batch wrote {written}; only the twin may be published"
    text = _knowledge_prose(redirect_paths)
    assert f"### {AD_TITLE}" not in text, (
        "an entry block was published for the ad-carried row")
    assert vw_mod.NO_ITEM_DESCRIPTION not in text, (
        "the `None — the feed carried no description of this item` body was published for it")


def test_the_gate_still_keeps_the_ad_carried_row_and_its_text_still_only_loses_addresses(
        redirect_paths):
    """Clause 4 (#5189): the fix is in stage 2, and the gate keeps both of its halves.

    The rejected alternative was to ablate the `strip_link_footer` spans out of the gate input
    too, so an ad could not even buy the keep; it also retracts the #2241 keeps for rows that
    DO have bodies, which is a ruling about who is interested rather than about who has
    something to read. So two properties have to survive this round unchanged, and both are
    asserted: stage 1 still keeps this row on its pre-strip prose — the interest decision is
    still made on the widest copy the scanner carries — and `gate_match_text` still performs
    exactly one transformation, the URL-run substitution, checked against the reference
    pattern this file re-declares as `GATE_URL_RUN` rather than against the module's own copy,
    so a second substitution added inside the function fails here even if its author updates
    the pattern beside it.
    """
    profile = _profile(redirect_paths)
    item = _ad_carried()

    assert stores_no_body(item) is True
    assert profile_mod.keyword_score(f"{item.title} {item.summary}", profile) == 0.0, (
        "the row's own text gained a keyword, so the keep below is not the ad-carried shape")

    kept = scoring_mod.stage1_filter([item], profile)
    assert [i.id for i in kept] == [AD_ID], (
        "stage 1 stopped keeping a row it can still match on the copy #2241 gave it; the "
        "gate's job is interest, stage 2's is having something to read")

    gate = scoring_mod.gate_match_text(item)
    assert gate == GATE_URL_RUN.sub(" ", item.stage1_text()), (
        "gate_match_text now does something other than substituting URL runs — the gate grew "
        "the strip_link_footer span removal this item weighed and rejected")
    for phrase in ("Subscribe To My Newsletter", "Learn AI With Me For Free",
                   "Learn to build vLLM agents", "What this means for you"):
        assert phrase in gate, (
            f"{phrase!r} left the gate input, so the gate is now reading stripped prose")
    assert "https://" not in gate, "the ablation stopped removing addresses"
    assert body_mod.strip_link_footer(AD_DESCRIPTION + AD_CARRY) == "", (
        "the boilerplate the gate must keep is no longer the boilerplate the strip removes, "
        "so the two halves of this clause are about different text")
