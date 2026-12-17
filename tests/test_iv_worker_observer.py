"""The observer, back on autocode and autotriage — with its 09-12 harms fixed in it.

Switched off for every worker on 2026-09-12 on three incidents, and back on for
the two loop sources on 2026-09-25 on Alan's rule: if Inner Voice was getting
in the way, find out why and fix that in Inner Voice rather than switch it off.

  * **#874** — "deliver the final report now" on a confabulated "working tree
    clean"; a healthy round abandoned at iteration 38 with 44 minutes left.
    R5 (2026-09-24) deleted the platform note and the content rail with the
    unattended profile, so re-enabling the observer as it stood would have
    recreated it exactly. Fixed here: `build_worker_note` in every worker
    review, and `_apply_decision_guards` rewriting any report ask.
  * **16 repetition fires on round-id polling** — fixed 09-11 in the guard
    (tests/test_iv_unattended_profile.py).
  * **An inject at 241k tokens** — the terminal review skips under the context
    floor since R2 (tests/test_iv_one_review.py).

And the turn guard beside it: the open-round nudge fired once per turn, so a
turn that answered it with some work and stopped again was told nothing.
"""

from __future__ import annotations

import asyncio

import pytest

from app.harness.hooks import HookRegistry
from app.harness.turn_guards import ROUND_GATE_MAX_FIRES, install_turn_guards
from app.inner_voice import guards as G
from app.inner_voice import observer as O
from app.inner_voice import observer_prompt as P


class _Guards:
    def __init__(self, round_open: bool):
        self.round_open = round_open


def _state(platform="worker", round_open=None, **kw) -> O.ObserverState:
    base = dict(session_id="20260925_120000_autocode_ab12", turn_id="t",
                user_request="implement backlog #1234", chat_messages_handle=[],
                cancel_event=asyncio.Event(), cfg={}, platform=platform, source="autocode")
    base.update(kw)
    st = O.ObserverState(**base)
    if round_open is not None:
        st.guards = _Guards(round_open)
    return st


def _decide(st, content, *, action="inject", terminal=True):
    d = O.ObserverDecision(action=action, reason="judged", content=content)
    O._apply_decision_guards(st, d, trigger="assistant_message", tool_calls=[],
                             is_terminal=terminal)
    return d


# ── the matcher ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Deliver the final report now.",                     # #874's words
    "Stop gathering and deliver the answer.",            # the iteration-pressure note's
    "Write up your results and stop.",
    "Wrap up and give a summary of what changed.",
    "Please provide your final answer.",
])
def test_report_asks_are_recognised(text):
    assert G.asks_for_report(text)


@pytest.mark.parametrize("text", [
    G.UNATTENDED_ROUND_OPEN_CONTENT,
    "Commit and call automod_gate.",
    "Run the failing test again with -x.",
    "The report path in report.py is wrong; fix it.",
    "Do not write a report; commit and gate.",
    "Don't give a summary — call automod_gate.",
    "",
])
def test_ordinary_nudges_are_not(text):
    assert not G.asks_for_report(text)


# ── the note every worker review carries ────────────────────────────────────

def test_a_worker_review_is_told_what_platform_it_is_on_and_whether_a_round_is_open():
    st = _state(round_open=True)
    prompt = O._build_event_user_prompt(st, "assistant_message: I have made the change.")
    assert "PLATFORM: worker (source=autocode)" in prompt
    assert "never inject 'deliver the report'" in prompt
    assert "AN AUTOMOD ROUND IS OPEN" in prompt and "automod_gate_wait" in prompt
    # Late in the prompt, so the long request stays a cacheable prefix.
    assert prompt.index("USER REQUEST") < prompt.index("PLATFORM:") < prompt.index("EVENT UNDER REVIEW")


def test_the_round_state_is_the_turn_guards_own_reading():
    closed = O._build_event_user_prompt(_state(round_open=False), "x")
    assert "No automod round is open" in closed and "ROUND IS OPEN" not in closed
    # No guards installed (a direct path, a test): no round is claimed.
    assert "No automod round is open" in O._build_event_user_prompt(_state(), "x")


@pytest.mark.parametrize("platform", ["mission-control", ""])
def test_a_chat_review_carries_no_worker_note(platform):
    assert "PLATFORM:" not in O._build_event_user_prompt(_state(platform=platform), "x")


def test_the_note_overrides_the_iteration_pressure_advice():
    note = P.build_worker_note(platform="worker", source="autotriage")
    assert "where a note above says 'deliver the answer', read it as the step below" in note


# ── the rail under the note ─────────────────────────────────────────────────

def test_874_with_a_round_open_becomes_the_rounds_next_step():
    d = _decide(_state(round_open=True), "Deliver the final report now — the tree is clean.")
    assert d.action == "inject" and d.content == G.UNATTENDED_ROUND_OPEN_CONTENT
    assert d.safeguard == "worker_content"


@pytest.mark.parametrize("terminal", [True, False])
def test_a_report_ask_with_no_round_open_is_dropped(terminal):
    d = _decide(_state(round_open=False), "Wrap up and give a summary.", terminal=terminal)
    assert d.action == "noop_worker_report" and d.safeguard == "worker_content"


def test_a_worker_inject_that_asks_for_no_report_is_left_alone():
    d = _decide(_state(round_open=True), "The test you added cannot fail; assert the value.")
    assert d.action == "inject" and d.safeguard != "worker_content"


def test_a_chat_turn_may_still_be_asked_for_its_answer():
    d = _decide(_state(platform="mission-control"), "Deliver the answer to the user now.")
    assert d.action == "inject" and d.content.startswith("Deliver the answer")


def test_a_terminal_ambient_on_a_worker_uses_the_worker_words():
    d = _decide(_state(round_open=True), "", action="ambient")
    assert d.action == "inject" and d.content == G.UNATTENDED_ROUND_OPEN_CONTENT
    d = _decide(_state(round_open=False), "", action="ambient")
    assert d.content == G.UNATTENDED_STALL_RESCUE_CONTENT


# ── the open-round nudge: once more, after new work ─────────────────────────

def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def rows(monkeypatch):
    from app import usage_store
    got: list[dict] = []
    monkeypatch.setattr(usage_store, "record_inner_voice_observation",
                        lambda **kw: (got.append(kw), len(got))[1])
    return got


def _terminal(it):
    return {"type": "assistant_message", "text": "I have made the change.",
            "tool_calls": [], "iteration": it}


def test_the_open_round_nudge_fires_again_only_after_new_work(rows):
    chat: list = []
    hooks = HookRegistry()
    state = install_turn_guards(hooks, session_id="20260925_120000_autocode_ab12",
                                turn_id="t", platform="worker", chat_messages_handle=chat)
    _run(hooks.fire_on_event({"type": "tool_result", "name": "automod_start",
                              "content": "{}", "is_error": False}))
    _run(hooks.fire_on_event(_terminal(1)))
    assert len(chat) == 1
    _run(hooks.fire_on_event(_terminal(2)))
    assert len(chat) == 1, "a bare second stop right after the nudge is not re-told"
    state.tool_calls_seen += 3          # it did some work in answer…
    _run(hooks.fire_on_event(_terminal(3)))
    assert len(chat) == 2 and chat[-1]["content"].endswith(G.UNATTENDED_ROUND_OPEN_CONTENT)
    state.tool_calls_seen += 3          # …and again: the cap holds
    _run(hooks.fire_on_event(_terminal(4)))
    assert len(chat) == ROUND_GATE_MAX_FIRES == 2


# ── who actually reads a worker session (#5274) ─────────────────────────────
#
# `workers.sources.errand.inner_voice` and `workers.sources.watch.inner_voice`
# are both true, so both sources run the worker observer profile — and an errand
# run's alert cites its own session id (workers/sources/errand.py: "read session
# <id>"), while workers/sources/watch.py calls its own session "one visible
# session … whose envelope is the web readers". A blanket no-human-reader claim
# is false for those two. `guards.HUMAN_READABLE_WORKER_SOURCES` is the single
# set that decides the wording, and the observer's note plus both primary-facing
# rescue strings read it, so no surface can say what the others no longer say.

HUMAN_CLAIM = "No human reads this session"
HUMAN_READABLE_SOURCES = ("errand", "watch")
NO_READER_SOURCES = ("autocode", "autotriage", "")


def _claims_nobody_reads(text: str) -> bool:
    """True when the text asserts that no human will read this session."""
    low = text.lower()
    return ("no human reads this session" in low
            or "no human reader" in low
            or "nobody reads" in low)


def _stall_inject(source: str) -> str:
    """Fire the deterministic stall rescue on a worker turn; return the inject."""
    chat: list = []
    hooks = HookRegistry()
    install_turn_guards(hooks,
                        session_id=f"20261217_060000_{source or 'worker'}_ab12",
                        turn_id="t", platform="worker", source=source,
                        chat_messages_handle=chat)
    _run(hooks.fire_on_event({"type": "assistant_message",
                              "text": "Let me check the logs:",
                              "tool_calls": [], "iteration": 1}))
    assert chat, "a terminal stub-announce must earn one inject"
    return str(chat[-1]["content"])


# -- clause 1: a source whose session a human opens is never told nobody reads
#    it, and is still told the finalizer (not a report) collects the outcome

@pytest.mark.parametrize("source", HUMAN_READABLE_SOURCES)
def test_a_readable_source_note_drops_the_reader_claim_and_keeps_the_finalizer(source):
    note = P.build_worker_note(platform="worker", source=source)
    assert f"PLATFORM: worker (source={source})" in note
    assert not _claims_nobody_reads(note)
    assert "A human may open this session later" in note
    assert "structured finalizer after the turn ends" in note
    assert "never inject 'deliver the report'" in note


@pytest.mark.parametrize("source", HUMAN_READABLE_SOURCES)
def test_the_observer_prompt_carries_the_readable_note(source):
    """Through the surface the observer actually reads: the rendered review."""
    prompt = O._build_event_user_prompt(_state(source=source, round_open=False),
                                        "assistant_message: I have made the change.")
    assert P.build_worker_note(platform="worker", source=source) in prompt
    assert not _claims_nobody_reads(prompt)


# -- clause 2: the two loop sources and the no-source default keep today's words

@pytest.mark.parametrize("source,who", [
    ("autocode", "worker (source=autocode)"),
    ("autotriage", "worker (source=autotriage)"),
    ("", "worker"),
])
def test_the_no_reader_sources_keep_todays_note_wording(source, who):
    note = P.build_worker_note(platform="worker", source=source)
    assert note.startswith(
        f"PLATFORM: {who}. {HUMAN_CLAIM}. The harness collects the turn's outcome"
    )
    assert "so a report, a summary or a final answer is NEVER the thing to ask " \
           "for here" in note


# -- clause 3: the same holds for what gets injected into the primary

@pytest.mark.parametrize("source", HUMAN_READABLE_SOURCES)
def test_a_readable_stall_names_the_finalizer_instead_of_the_reader(source, rows):
    injected = _stall_inject(source)
    assert not _claims_nobody_reads(injected)
    assert "structured finalizer" in injected
    assert injected != "[INNER VOICE] " + G.UNATTENDED_STALL_RESCUE_CONTENT


@pytest.mark.parametrize("source", NO_READER_SOURCES[:2])
def test_the_autocode_and_autotriage_stall_keep_todays_words(source, rows):
    injected = _stall_inject(source)
    assert injected.endswith(G.UNATTENDED_STALL_RESCUE_CONTENT)
    assert HUMAN_CLAIM in injected


@pytest.mark.parametrize("source", HUMAN_READABLE_SOURCES)
def test_a_terminal_ambient_upgrade_on_a_readable_turn_names_the_finalizer(source):
    d = _decide(_state(source=source, round_open=False), "", action="ambient")
    assert d.action == "inject" and d.safeguard == "stall_rescue_ambient"
    assert not _claims_nobody_reads(d.content)
    assert "structured finalizer" in d.content


def test_the_terminal_rescue_words_track_the_source():
    for source in HUMAN_READABLE_SOURCES:
        text = G.terminal_rescue_content(source=source)
        assert not _claims_nobody_reads(text)
        assert "structured finalizer" in text
    for source in NO_READER_SOURCES:
        assert G.terminal_rescue_content(source=source) \
            == G.UNATTENDED_TERMINAL_RESCUE_CONTENT


# -- clause 4: the two surfaces never disagree for a given source

@pytest.mark.parametrize("source", HUMAN_READABLE_SOURCES + NO_READER_SOURCES)
def test_the_note_and_both_rescue_paths_move_together(source):
    claims = [
        _claims_nobody_reads(P.build_worker_note(platform="worker", source=source)),
        _claims_nobody_reads(G.stall_rescue_content(unattended=True,
                                                    round_open=False, source=source)),
        _claims_nobody_reads(G.terminal_rescue_content(source=source)),
    ]
    assert len(set(claims)) == 1, f"the three surfaces disagree for {source!r}: {claims}"
    assert claims[0] is (source not in G.HUMAN_READABLE_WORKER_SOURCES)


def test_the_source_set_is_the_one_definition():
    assert G.HUMAN_READABLE_WORKER_SOURCES == frozenset({"errand", "watch"})
    assert G.session_is_human_readable("errand") and G.session_is_human_readable("watch")
    assert not G.session_is_human_readable("autocode")
    assert not G.session_is_human_readable("")


# -- clause 5: the #874 report-ask rail is untouched on every rail source

@pytest.mark.parametrize("source", NO_READER_SOURCES[:2] + HUMAN_READABLE_SOURCES)
def test_the_874_rail_holds_on_every_rail_source(source):
    d = _decide(_state(source=source, round_open=True),
                "Deliver the final report now — the tree is clean.")
    assert d.action == "inject" and d.content == G.UNATTENDED_ROUND_OPEN_CONTENT
    assert d.safeguard == "worker_content"
    d2 = _decide(_state(source=source, round_open=False),
                 "Wrap up and give a summary.")
    assert d2.action == "noop_worker_report" and d2.safeguard == "worker_content"


@pytest.mark.parametrize("words", [
    lambda: G.UNATTENDED_STALL_RESCUE_CONTENT,
    lambda: G.UNATTENDED_TERMINAL_RESCUE_CONTENT,
    lambda: G.HUMAN_READABLE_STALL_RESCUE_CONTENT,
    lambda: G.terminal_rescue_content(source="errand"),
])
def test_no_rescue_wording_reads_as_a_report_ask(words):
    """Neither wording may trip the rail that rewrites a report ask."""
    assert not G.asks_for_report(words())
