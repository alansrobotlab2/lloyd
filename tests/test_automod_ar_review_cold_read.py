"""The review grader's read stays cold (2026-12-24, finding 10).

All 128 grader turns of the week to 2026-12-23 were handed a vault-context block of
unrelated backlog items, and 90 got repetition-guard injects ("Stop: you have issued
5 near-identical queries for … run_tests") aimed at the very test runs their prompt
prescribes. The prefetch is skipped for an `automod-review` session, and that
session's `run_tests.sh` calls are exempt from the repetition guard alone.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app import usage_store
from app.background_sources import AUTOMOD_REVIEW
from app.harness.hooks import HookRegistry
from app.harness.turn_guards import _prescribed_test_run, install_turn_guards

ROOT = Path(__file__).resolve().parents[1]
RUN = "/home/x/lloyd-work/SM_1/gate-state/run_tests.sh"
NODES = ["tests/test_architecture_coverage_doc_claims.py::test_a",
         "tests/test_architecture_coverage_doc_claims.py::test_b",
         "tests/test_architecture_coverage_doc_claims.py::test_c",
         "tests/test_architecture_coverage_doc_claims.py::test_d",
         "tests/test_architecture_coverage_doc_claims.py::test_e"]


@pytest.fixture(autouse=True)
def _rows(monkeypatch):
    monkeypatch.setattr(usage_store, "record_inner_voice_observation", lambda **kw: 1)


def _fire_runs(source: str, cmd_for) -> list:
    chat: list = []
    hooks = HookRegistry()
    install_turn_guards(hooks, session_id="20261222_070448_review_2adf", turn_id="t",
                        platform="worker", source=source, chat_messages_handle=chat)
    loop = asyncio.new_event_loop()
    try:
        for node in NODES:
            loop.run_until_complete(hooks.fire_pre_tool_use(
                session_id="s", tool_name="Bash", tool_input={"command": cmd_for(node)}))
    finally:
        loop.close()
    return chat


def test_the_graders_prescribed_runs_are_not_told_to_stop():
    assert _fire_runs(AUTOMOD_REVIEW, lambda n: f"{RUN} {n}") == []


def test_the_same_runs_in_another_session_still_fire():
    """The control: the exemption is the source's, not the command's."""
    assert _fire_runs("autocode", lambda n: f"{RUN} {n}") != []


def test_the_graders_other_commands_are_still_guarded():
    hunt = iter(["grep -rn iv_inject_queue app/inner_voice",
                 "grep -rn iv_inject_queue app/routers --include=*.py | head -40",
                 'grep -rn "iv_inject_queue" workers/; echo EXIT=$?',
                 "grep -rn iv_inject_queue scripts/",
                 "grep -rn iv_inject_queue tests/ | head"])
    chat = _fire_runs(AUTOMOD_REVIEW, lambda n: next(hunt))
    assert chat != [], "only run_tests.sh is exempt"


@pytest.mark.parametrize("source,tool,cmd,exempt", [
    (AUTOMOD_REVIEW, "Bash", f"{RUN} tests/x.py::t", True),
    (AUTOMOD_REVIEW, "mcp__lloyd-mcp__Bash", f"{RUN} tests/x.py::t", True),
    (AUTOMOD_REVIEW, "Bash", "pytest tests/x.py::t", False),
    (AUTOMOD_REVIEW, "Grep", "run_tests.sh", False),
    ("autocode", "Bash", f"{RUN} tests/x.py::t", False),
])
def test_what_counts_as_a_prescribed_run(source, tool, cmd, exempt):
    assert _prescribed_test_run(source, tool, {"command": cmd}) is exempt


def test_a_review_session_skips_the_context_prefetch():
    """Read from the router's source: the turn builder must branch on the session's
    source before it calls the prefetch, and only for the review source."""
    src = (ROOT / "app" / "routers" / "messages.py").read_text(encoding="utf-8")
    body = src[src.index("async def build_user_turn"):]
    body = body[:body.index("\nasync def ", 1) if "\nasync def " in body[1:] else len(body)]
    guard = body.index("if snapshot.source == AUTOMOD_REVIEW:")
    assert guard < body.index("await prefetch_context_async(")
    assert "prefetched_text = text" in body[guard:body.index("await prefetch_context_async(")]
